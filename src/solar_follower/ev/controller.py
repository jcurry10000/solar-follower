#!/usr/bin/env python3
"""
EV charger controller -- runs on the same machine as the battery logger (for example a Raspberry Pi).

Every tick (default 30 s) it reads the charger over Tuya-local, appends one row to
`ev_samples` (the monitoring record: plugged/charging/A/V/W/session kWh), reads the
battery's newest logged sample, asks solar_follower.ev.engine.decide() what the charger should
be doing, and logs that too.

SHADOW (default): decisions are printed and stored, NOTHING is written to the charger.
LIVE (--live):    the minimal DP writes (current limit, then enable/disable) are applied,
                  rate-limited to one write burst per minute and only when the charger
                  differs from the decision. The Smart Life app keeps working alongside.

    --dump          print the raw DP table once and exit (the DP-map confirmation step)
    --once          one tick
    --sim           drive an in-memory charger (no unit, no key needed)
    --override X    set the manual override (now | hold | auto) in the state file and exit
"""
from __future__ import annotations
import argparse, datetime as _dt, json, os, sys, time
from dataclasses import asdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.common.rateplan import load_tariff
from solar_follower.common.ratelimit import check_and_record, RateLimitExceeded
from solar_follower.common import readings as _client
from solar_follower.ev.charger import (ChargerConfig, ChargerStatus, TuyaCharger, SimCharger,
                                ChargerError, load_ev_config)
from solar_follower.ev.engine import EvPolicy, EvState, EvDecision, decide, plan_writes
from solar_follower.common.env import data_path

MAX_BATTERY_AGE_S = 300      # logger runs at 60 s; older than this = don't trust it
WRITE_MIN_INTERVAL_S = 60    # one write burst per minute at most
DEFAULT_STATE = data_path("ev_state.json")
BACKOFF_MAX_S = 600          # a charger that stays unreachable is retried at most this far apart


class Backoff:
    """Exponential backoff on CONSECUTIVE failed charger reads: the wait doubles with each one
    (2x the interval after the first, then 4x, 8x, ...), is capped at BACKOFF_MAX_S, and returns to the plain interval on
    the first read that succeeds. Reads only: it changes how often the charger is polled,
    nothing else. Each attempt still stores its own ok=0 row."""

    def __init__(self, interval_s: float, max_s: float = BACKOFF_MAX_S):
        self.interval_s, self.max_s, self.failures = float(interval_s), float(max_s), 0

    def note(self, online: bool) -> None:
        self.failures = 0 if online else self.failures + 1

    def delay(self) -> float:
        if self.failures == 0:
            return self.interval_s
        cap = max(self.max_s, self.interval_s)          # never poll FASTER than the configured interval
        return min(cap, self.interval_s * 2.0 ** min(self.failures, 32))

EV_COLS = ["online", "plugged", "charging", "state", "switch_on", "set_current_a",
           "current_a", "voltage_v", "power_w", "session_kwh", "total_kwh", "temp_c",
           "fault", "pilot", "mode", "allow", "want_current_a", "reason", "error", "raw"]
_TYPES = {"state": "TEXT", "fault": "TEXT", "pilot": "TEXT", "mode": "TEXT", "reason": "TEXT",
          "error": "TEXT", "raw": "TEXT"}


def ensure_table(con) -> None:
    cols = ", ".join(f"{c} {_TYPES.get(c, 'REAL')}" for c in EV_COLS)
    con.execute(f"CREATE TABLE IF NOT EXISTS ev_samples (ts INTEGER PRIMARY KEY, ok INTEGER, {cols})")
    have = {r[1] for r in con.execute("PRAGMA table_info(ev_samples)")}
    for c in EV_COLS:                      # additive migration for columns added later
        if c not in have:
            con.execute(f"ALTER TABLE ev_samples ADD COLUMN {c} {_TYPES.get(c, 'REAL')}")
    con.commit()


def _b(v):
    return None if v is None else int(bool(v))


def record(con, st: ChargerStatus, d: EvDecision | None) -> None:
    row = {"online": _b(st.online), "plugged": _b(st.plugged), "charging": _b(st.charging),
           "state": st.state, "switch_on": _b(st.switch_on), "set_current_a": st.set_current_a,
           "current_a": st.current_a, "voltage_v": st.voltage_v, "power_w": st.power_w,
           "session_kwh": st.session_kwh, "total_kwh": st.total_kwh, "temp_c": st.temp_c,
           "fault": st.fault, "pilot": st.pilot,
           "mode": d.mode if d else None, "allow": _b(d.allow) if d else None,
           "want_current_a": d.current_a if d else None, "reason": d.reason if d else None,
           "error": st.error, "raw": json.dumps(st.raw, sort_keys=True)}
    ph = ", ".join("?" for _ in EV_COLS)
    con.execute(f"INSERT OR REPLACE INTO ev_samples (ts, ok, {', '.join(EV_COLS)}) VALUES (?,?,{ph})",
                [int(st.ts), 1 if st.online else 0] + [row[c] for c in EV_COLS])
    con.commit()


def battery_telemetry(con, max_age_s: int = MAX_BATTERY_AGE_S):
    """Newest logged battery sample as Telemetry, or None if the logger is stale."""
    row = _db.latest(con, "samples")
    if row is None:
        return None, "no samples"
    age = time.time() - row["ts"]
    if age > max_age_s:
        return None, f"stale({int(age)}s)"
    return _client.sample_to_telemetry(row), f"db({int(age)}s)"


def load_state(path: str | None) -> EvState:
    st = EvState()
    if path and os.path.exists(path):
        try:
            with open(path) as f:
                d = json.load(f)
            for k in EvState.__dataclass_fields__:
                if k in d:
                    setattr(st, k, d[k])
        except (OSError, ValueError):
            pass
    return st


def save_state(path: str, st: EvState) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(asdict(st), f, indent=2)
    os.replace(tmp, path)


def apply(charger, writes: list, ratelimit_path: str) -> list[str]:
    """LIVE: push the planned writes (already ordered by plan_writes). One rate-limit
    gate per burst, immediately before the first write."""
    notes = []
    if not writes:
        return notes
    try:
        check_and_record("ev_charger", WRITE_MIN_INTERVAL_S, ratelimit_path)
    except RateLimitExceeded as e:
        return [f"rate-limit: skipped {writes} ({e})"]
    for name, val in writes:
        try:
            if name == "set_current":
                charger.set_current(int(val))
            elif name == "switch":
                charger.set_switch(bool(val))
            notes.append(f"wrote {name}={val!r}")
        except ChargerError as e:
            notes.append(f"FAILED {name}={val!r}: {e}")
            break                       # don't enable after a failed current write
    return notes


def tick(con, tariff, pol: EvPolicy, state: EvState, charger, live: bool,
         ratelimit_path: str, now: _dt.datetime | None = None, backoff: Backoff | None = None):
    now = now or _dt.datetime.now()
    st = charger.read()
    if backoff is not None:
        backoff.note(bool(st.online))
    batt, bsrc = battery_telemetry(con)
    peak = tariff.to_rateplan(now).is_peak(now)
    d = decide(now, st, peak, batt, pol, state)
    record(con, st, d)
    if not st.online:
        nxt = f" | next try in {backoff.delay():.0f} s" if backoff is not None else ""
        print(f"{now:%m-%d %H:%M:%S} charger OFFLINE: {st.error} | [{d.mode}] {d.reason}{nxt}", flush=True)
        return d.state
    car = ("charging" if st.charging else "plugged" if st.plugged else "unplugged")
    print(f"{now:%m-%d %H:%M:%S} EV {car} {st.power_w or 0:.0f} W "
          f"(set {st.set_current_a} A, sw={st.switch_on}) batt={bsrc} "
          f"SoC={batt.soc_pct:.0f}% " if batt else
          f"{now:%m-%d %H:%M:%S} EV {car} {st.power_w or 0:.0f} W "
          f"(set {st.set_current_a} A, sw={st.switch_on}) batt={bsrc} ", end="", flush=True)
    print(f"[{d.mode}] {d.reason}", flush=True)
    writes = plan_writes(st, d, pol)
    if not writes:
        return d.state
    if live:
        for n in apply(charger, writes, ratelimit_path):
            print(f"   [LIVE] {n}", flush=True)
    else:
        print(f"   [SHADOW] would write: {writes}", flush=True)
    return d.state


def main():
    ap = argparse.ArgumentParser(description="Pomcube EV charger controller (shadow/live)")
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--config", default=None, help="config/ev.json (default; falls back to ev.example.json)")
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--interval", type=int, default=30)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dump", action="store_true", help="print raw DPs and exit")
    ap.add_argument("--sim", action="store_true", help="in-memory charger, no unit")
    ap.add_argument("--live", action="store_true", help="apply decisions to the charger (default: shadow)")
    ap.add_argument("--override", choices=["now", "hold", "auto"],
                    help="set the manual override in the state file and exit")
    args = ap.parse_args()

    if args.override:
        st = load_state(args.state)
        st.override = None if args.override == "auto" else args.override
        save_state(args.state, st)
        print(f"override -> {st.override}  ({args.state})")
        return

    cfg = load_ev_config(args.config)
    ccfg = ChargerConfig.from_dict(cfg.get("charger"))
    pol = EvPolicy.from_dict(cfg.get("policy"))
    charger = SimCharger() if args.sim else TuyaCharger(ccfg, allow_writes=args.live)

    if args.dump:
        dps = charger.raw_dps()
        print("raw dps:", json.dumps(dps, indent=1, sort_keys=True))
        from solar_follower.ev.charger import status_from_dps
        print("mapped :", json.dumps(status_from_dps(dps, ccfg).as_row(), indent=1, default=str))
        return

    tariff = load_tariff(args.rate)
    con = _db.connect(args.db)
    ensure_table(con)
    rl = os.path.join(os.path.dirname(os.path.abspath(args.state)), "ev_ratelimit.json")
    mode = "LIVE (writes to charger)" if args.live else "SHADOW (no writes)"
    print(f"EV controller up: {mode} charger={'sim' if args.sim else ccfg.ip} "
          f"max={pol.max_current_a}A peak_from_battery={pol.peak_from_battery} "
          f"offpeak={pol.offpeak_mode}", flush=True)
    state = load_state(args.state)
    backoff = Backoff(args.interval)
    while True:
        try:
            state = load_state(args.state) if os.path.exists(args.state) else state
            state = tick(con, tariff, pol, state, charger, args.live, rl, backoff=backoff)
            save_state(args.state, state)
        except Exception as e:      # a bad tick must never take the loop down
            print(f"   [tick error] {type(e).__name__}: {e}", flush=True)
        if args.once:
            break
        time.sleep(backoff.delay())


if __name__ == "__main__":
    main()
