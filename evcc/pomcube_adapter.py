#!/usr/bin/env python3
"""
evcc <-> Pomcube adapter.

evcc drives external devices through its `script` plugin: it runs a command and
reads a single value from stdout (for reads), or passes a value in (for writes).
This adapter is that command. It bridges evcc's custom battery-meter interface to
the local (LAN) transport in src/solar_follower/drivers/pomcube and the TOU policy engine.

    # reads (print one number to stdout, which is what evcc consumes):
    pomcube_adapter.py get soc          -> battery state of charge, %
    pomcube_adapter.py get power        -> battery power, W  (+ = discharging, - = charging)
    pomcube_adapter.py get soc --sim    -> same, but from the offline simulator (no unit needed)

    # write (evcc battery mode: 1=normal/self-use, 2=hold, 3=charge):
    pomcube_adapter.py set mode 2

Writes are GATED: nothing is pushed to the battery unless SOLAR_FOLLOWER_ALLOW_WRITES=1
is set in the environment. Without it, the adapter prints the intended config and
exits 0.

evcc battery power sign convention matches Telemetry here: positive = discharging.
"""
import os, sys, argparse

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

from solar_follower.common.readings import Telemetry  # noqa: E402
from solar_follower.safety import open_device, open_simulator  # noqa: E402

# evcc batterymode -> intent. evcc sends: 1 normal, 2 hold, 3 charge.
MODE_NORMAL, MODE_HOLD, MODE_CHARGE = 1, 2, 3
PCT = 10  # SOC fields are 0.1% units on the device


def _local_status() -> Telemetry:
    """Read the unit over the LAN. The unit's DevCode and address come from the
    environment (see .env.example); the address is discovered when it is not set."""
    return open_device("pomcube").read_status()


def _status(sim: bool) -> Telemetry:
    return open_simulator().read_status() if sim else _local_status()


def _mode_config(mode: int) -> dict:
    """Translate an evcc battery mode into device config fields.

    NORMAL  -> allow self-consumption discharge; no forced grid charge.
    HOLD    -> neither grid-charge nor discharge to grid/load (idle the pack).
    CHARGE  -> force grid charge toward full.
    Floors are conservative defaults; the TOU policy engine remains the primary
    controller — this path exists so evcc's manual/vehicle logic can override.
    """
    if mode == MODE_CHARGE:
        return {"ACDCForceCHGEN": 1, "ACDCStopCHGSOC": int(100 * PCT)}
    if mode == MODE_HOLD:
        # Idle: don't grid-charge, and stop load-from-battery immediately (hold SoC).
        return {"ACDCForceCHGEN": 0, "OnGridLoadStopDSGSOC": int(100 * PCT)}
    # NORMAL / self-consumption
    return {"ACDCForceCHGEN": 0, "OnGridLoadDSGSOC": int(100 * PCT),
            "OnGridLoadStopDSGSOC": int(30 * PCT)}


def cmd_get(args) -> int:
    t = _status(args.sim)
    if args.field == "soc":
        print(f"{t.soc_pct:.0f}")
    elif args.field == "power":
        print(f"{t.battery_w:.0f}")
    else:
        print(f"unknown field {args.field!r}", file=sys.stderr)
        return 2
    return 0


def cmd_set(args) -> int:
    if args.what != "mode":
        print(f"unknown set target {args.what!r}", file=sys.stderr)
        return 2
    # CHARGE maps to the bridge's one-shot FILL override (arm FILL_NOW); NORMAL clears it.
    # This keeps evcc and the policy loop on one model instead of two write paths.
    if args.value in (MODE_CHARGE, MODE_NORMAL):
        from solar_follower.adaptive.policy import load_state, save_state, DEFAULT_STATE, Policy
        st = load_state(DEFAULT_STATE)
        if args.value == MODE_CHARGE:
            st.fill_active, st.fill_mode = True, "now"
            st.fill_target_pct = Policy().full_target_pct
            save_state(DEFAULT_STATE, st)
            print(f"[fill armed] evcc charge -> FILL_NOW to {st.fill_target_pct:.0f}% "
                  f"(policy loop applies it)", file=sys.stderr)
        else:
            st.fill_active = False
            save_state(DEFAULT_STATE, st)
            print("[fill cleared] evcc normal -> FILL disarmed", file=sys.stderr)
        return 0
    # HOLD still writes config directly (no dedicated bridge mode).
    cfg = _mode_config(args.value)
    allow = os.environ.get("SOLAR_FOLLOWER_ALLOW_WRITES") == "1"
    if not allow:
        print(f"[WRITE GATED] mode={args.value} -> would updateconfig {cfg} "
              f"(set SOLAR_FOLLOWER_ALLOW_WRITES=1 to apply)", file=sys.stderr)
        return 0
    open_device("pomcube", allow_writes=True).apply_config(cfg)
    print(f"[applied] mode={args.value} -> {cfg}", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="evcc <-> Pomcube adapter")
    sub = ap.add_subparsers(dest="action", required=True)

    g = sub.add_parser("get", help="read a value (prints one number)")
    g.add_argument("field", choices=["soc", "power"])
    g.add_argument("--sim", action="store_true", help="use the offline simulator (no unit needed)")
    g.set_defaults(func=cmd_get)

    s = sub.add_parser("set", help="write battery mode")
    s.add_argument("what", choices=["mode"])
    s.add_argument("value", type=int, choices=[MODE_NORMAL, MODE_HOLD, MODE_CHARGE])
    s.set_defaults(func=cmd_set)

    args = ap.parse_args()
    from solar_follower.drivers import require_pomcube
    require_pomcube("The evcc adapter")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
