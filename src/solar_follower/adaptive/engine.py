#!/usr/bin/env python3
"""
Pomcube TOU rule engine — the decision state machine + control loops.

Pure/offline-testable decide()/resolve_mode()/peak_floors() over a RatePlan + Policy,
plus run() (full autonomous) and run_fill_only() (manual-FILL-only writer). Transports
come from the device driver; the rate model from solar_follower.common; guardrails from
solar_follower.adaptive.policy.
"""
from __future__ import annotations
import argparse, datetime as _dt, json, time
from dataclasses import dataclass, field, replace

from solar_follower.common.rateplan import RateWindow, RatePlan
from solar_follower.adaptive.policy import (
    Policy, BridgeState, load_policy, load_state, save_state, DEFAULT_STATE,
)
from solar_follower.common.readings import Telemetry
from solar_follower.drivers.base import Setting as S
from solar_follower.drivers.pomcube.codec import PomcubeCodec

PCT = 10  # 1% == 10 raw units on a Pomcube unit (SOC fields are 0.1%)
# The strategies decide in neutral settings (drivers.base.Setting, in percent of the pack).
# A caller turns them into device fields with its driver's codec, which it passes in
# explicitly. A caller that passes none gets the Pomcube codec: it is the system the policy
# defaults were tuned on, and nothing here looks at the environment to choose.
DEFAULT_CODEC = PomcubeCodec()
# A top-up ends this long BEFORE the peak, so the write that stops it has two 300 s ticks
# to land (one lost ack on a lossy wireless link still leaves a second) instead of running a
# 6 kW grid charge into the first minutes of the most expensive window.
TOPUP_STOP_LEAD_S = 600
# A top-up is not worth starting for a sliver: each start and stop is a config write (a
# 10-20 s output dropout). It needs a real deficit and at least two ticks of runway.
TOPUP_MIN_DEFICIT_PCT = 3.0
TOPUP_MIN_RUNWAY_S = 600
# An override's charge is given this long past its ready-by time, then ends whether or not
# the SoC reading got there: the experiment that asked for it starts by stopping this
# controller, and a charge threshold must not be left on the unit when it does.
TOPUP_READY_GRACE_S = 900


@dataclass
class ExternalSignals:
    hvac_running: bool = False
    hvac_expected_soon: bool = False
    solar_forecast_kwh_today: float | None = None
    ev_charging_w: float = 0.0          # EV charger draw right now (solar_follower.ev ev_samples)
    tmax_f_today: float | None = None   # today's forecast high (weather.today_tmax_f)
    # kWh the next peak window is forecast to need from the pack (load less solar, margin
    # included). None = no usable forecast, which is "do not grid-charge", not zero.
    peak_need_kwh: float | None = None
    # A dated one-day manual override (controller.load_topup_override): charge to this
    # SoC, and be there by this time instead of just before the peak.
    topup_override_pct: float | None = None
    topup_ready_by: _dt.datetime | None = None


# ---------------------------------------------------------------- charge model
def estimated_charge_hours(pol: Policy, soc_pct: float, target_pct: float) -> float:
    """Rough hours to grid-charge from soc_pct up to target_pct."""
    deficit = max(0.0, target_pct - soc_pct) / 100.0
    kwh = deficit * pol.battery_capacity_kwh
    kw = max(0.1, pol.charge_power_kw * pol.charge_derate)
    return kwh / kw


def topup_configured(pol: Policy, ext: "ExternalSignals | None" = None) -> bool:
    """Is any pre-peak top-up switched on at all (as opposed to: is one needed now)?"""
    return bool(pol.prepeak_topup_enabled or pol.topup_to_peak_need
                or (ext is not None and ext.topup_override_pct is not None))


def override_late(ext: "ExternalSignals | None", now: "_dt.datetime | None") -> bool:
    """An override with a ready-by time is spent TOPUP_READY_GRACE_S after that time."""
    return bool(ext is not None and now is not None and ext.topup_ready_by is not None
                and now >= ext.topup_ready_by + _dt.timedelta(seconds=TOPUP_READY_GRACE_S))


def topup_target_pct(pol: Policy, ext: "ExternalSignals | None",
                     now: "_dt.datetime | None" = None) -> tuple[float | None, str]:
    """The SoC the pack should hold when the peak starts, and why. None = no grid charge.

    PV always goes first: this only sets how full the pack must be, and prepeak_topup_due
    starts the grid as late as that target still allows. Three sources, in order:
      * a dated manual override (an experiment day), which may exceed full_target_pct;
      * prepeak_topup_enabled, the autotuned all-or-nothing toggle: full_target_pct;
      * topup_to_peak_need: the peak floor plus what the coming peak window is FORECAST
        to need (load less solar, from the load/temperature/solar forecast, margin
        included by the caller), capped at full_target_pct. A mild day lands well under
        where PV already leaves the pack and buys nothing; a hot one hits the cap.
    No forecast means no target, never a guess.
    """
    # Targets are WHOLE percent: the unit is written whole percent and reports whole
    # percent, so a 38.3% target was a charge that stopped at 38 and never "arrived".
    if ext is not None and ext.topup_override_pct is not None and not override_late(ext, now):
        return float(round(max(0.0, min(100.0, float(ext.topup_override_pct))))), \
            "manual override for today"
    # Forecast sizing outranks the autotuned all-or-nothing toggle: with both on, the
    # toggle would otherwise fill to the ceiling every day whatever the peak needs.
    if pol.topup_to_peak_need:
        if ext is None or ext.peak_need_kwh is None:
            return None, ""
        floor = max(pol.peak_target_floor_pct, pol.reserve_floor_pct, pol.safety_soc_pct)
        need = max(0.0, float(ext.peak_need_kwh))
        want = floor + 100.0 * need / max(1e-6, pol.battery_capacity_kwh)
        return float(round(min(float(pol.full_target_pct), want))), (
            f"the peak is forecast to need {need:.1f} kWh over a {floor:.0f}% floor")
    if pol.prepeak_topup_enabled:
        return float(round(pol.full_target_pct)), "PV insufficient"
    return None, ""


def prepeak_topup_due(now: _dt.datetime, plan: RatePlan, pol: Policy, soc_pct: float,
                      ext: "ExternalSignals | None" = None) -> tuple[bool, _dt.datetime | None]:
    """True if we've reached the just-in-time moment to start grid-charging so the pack
    reaches its target (topup_target_pct) in time. Also returns that latest-start time.
    "In time" is TOPUP_STOP_LEAD_S before the peak, or an override's earlier ready-by."""
    target, _ = topup_target_pct(pol, ext, now)
    if target is None or soc_pct >= target:
        return False, None
    ps = plan.next_peak_start(now)
    if ps is None or now >= ps:                 # no upcoming peak, or already in peak
        return False, None
    ready = ps - _dt.timedelta(seconds=TOPUP_STOP_LEAD_S)
    if ext is not None and ext.topup_ready_by is not None and not override_late(ext, now):
        ready = min(ready, ext.topup_ready_by)
    hrs = estimated_charge_hours(pol, soc_pct, target) * (1.0 + pol.prepeak_margin_frac)
    latest_start = ready - _dt.timedelta(hours=hrs)
    return (now >= latest_start), latest_start


@dataclass
class Decision:
    """The settings the strategy wants the device to hold. `settings` is neutral
    (drivers.base.Setting -> value, in the order they are decided); `config` is the same
    thing in the device's own fields, made with the codec the caller passed to decide()."""
    reason: str
    settings: dict = field(default_factory=dict)
    mode: str = ""                               # resolved operating mode
    state: "BridgeState | None" = None           # next persistent state (run() saves it)
    codec: object = None

    @property
    def config(self) -> dict:
        return (self.codec or DEFAULT_CODEC).encode(self.settings)

    def raw(self) -> dict:
        return self.config


def grid_charge_settings(target_pct: float, manual: bool) -> dict:
    """Neutral settings for "grid-charge up to <target> then stop". Centralized so a
    single fix propagates to FILL and pre-peak top-up."""
    target = int(round(target_pct))
    st = {
        S.GRID_CHARGE_ENABLED: True,                # allow grid (AC->DC) charging
        S.GRID_CHARGE_START_BELOW_PCT: target,      # force grid charge while below target
        S.GRID_CHARGE_STOP_AT_PCT: target,          # ...stop at target
    }
    if manual:
        st[S.MANUAL_FILL_FLAG] = True               # mirror the app's Fill Up toggle
    return st


def _grid_charge_to(target_pct: float, manual: bool, codec=None) -> dict:
    """grid_charge_settings() in the device's own fields."""
    return (codec or DEFAULT_CODEC).encode(grid_charge_settings(target_pct, manual))


def resolve_mode(now: _dt.datetime, t: Telemetry, plan: RatePlan, pol: Policy,
                 ext: ExternalSignals, state: BridgeState) -> tuple[str, BridgeState]:
    """Pick the operating mode and return (mode, next_state). Pure/testable."""
    soc = t.soc_pct
    ns = replace(state)
    peak = plan.is_peak(now)
    # FILL is one-and-done: clear as soon as it reaches target.
    if ns.fill_active and soc >= ns.fill_target_pct - 0.5:
        ns.fill_active = False
    if ns.fill_active:
        if ns.fill_mode == "now":
            return "FILL_NOW", ns                   # charge immediately, even at peak
        if peak:
            return "PEAK", ns                       # offpeak-fill: hold through peak, stay armed
        return "FILL_OFFPEAK", ns
    if peak:
        ns.topup_peak = ns.topup_target_pct = ns.topup_done_peak = None
        return "PEAK", ns
    # The top-up is LATCHED. "Due" is recomputed from live SoC, and a pack charging
    # faster than the model's rate pushes its own latest-start later than the clock --
    # so an unlatched top-up drops out and re-arms tick after tick (in simulation:
    # 16-20 config writes in one afternoon, each a 10-20 s output dropout).
    # Once started for a given peak it runs until the pack is full or the stop lead is
    # reached, then is DONE for that peak and does not start again.
    ps = plan.next_peak_start(now)
    key = ps.isoformat() if ps is not None else None
    if ns.topup_peak != key:
        ns.topup_peak = ns.topup_target_pct = None
    if ns.topup_done_peak != key:
        ns.topup_done_peak = None
    if key is None or not topup_configured(pol, ext):
        ns.topup_peak = ns.topup_target_pct = None
        return "OFFPEAK_SOLAR", ns
    cutoff = now >= ps - _dt.timedelta(seconds=TOPUP_STOP_LEAD_S)
    if ns.topup_peak is not None:
        # The target is the one the charge STARTED for: a forecast that moves, or drops
        # out for a tick, must not stop a charge half way or stretch it.
        late = override_late(ext, now)
        try:
            reached = soc >= float(ns.topup_target_pct)
        except (TypeError, ValueError):         # no target, or a hand-edited state file
            reached = True
        if reached or cutoff or late:
            ns.topup_peak, ns.topup_target_pct, ns.topup_done_peak = None, None, key
        else:
            return "PREPEAK_TOPUP", ns
    runway = now <= ps - _dt.timedelta(seconds=TOPUP_STOP_LEAD_S + TOPUP_MIN_RUNWAY_S)
    if ns.topup_done_peak is None and runway:
        due, _ = prepeak_topup_due(now, plan, pol, soc, ext)
        target = topup_target_pct(pol, ext, now)[0]
        if due and target is not None and target - soc >= TOPUP_MIN_DEFICIT_PCT:
            ns.topup_peak, ns.topup_target_pct = key, target
            return "PREPEAK_TOPUP", ns
    return "OFFPEAK_SOLAR", ns


def peak_floors(pol: Policy, ext: ExternalSignals) -> tuple[float, float]:
    """Compute (discharge_floor_pct, emergency_grid_pct) for the peak window,
    adjusted for external signals. Returned floors always satisfy
    safety_soc <= discharge_floor and safety_soc <= emergency_grid < discharge_floor."""
    floor = pol.peak_target_floor_pct
    if ext.solar_forecast_kwh_today is not None and ext.solar_forecast_kwh_today < pol.solar_low_kwh:
        floor = min(95.0, floor + pol.solar_low_floor_bump_pct)
    floor = max(floor, pol.reserve_floor_pct, pol.safety_soc_pct)
    emerg = pol.peak_grid_charge_threshold()
    if ext.hvac_running or ext.hvac_expected_soon:
        emerg = emerg + pol.hvac_grid_assist_pct
    ceil = floor - 0.1
    lo = min(pol.safety_soc_pct, ceil)          # guard against safety >= floor misconfig
    emerg = max(lo, min(emerg, ceil))
    emerg = max(0.0, emerg)
    return floor, emerg


def rescue_settings(pol: Policy) -> dict:
    """The force-charge window at rest: the peak rescue threshold with no HVAC assist,
    held at or above the safety floor and below the off-peak reserve."""
    reserve = max(pol.reserve_floor_pct, pol.safety_soc_pct)
    emerg = max(pol.safety_soc_pct, min(pol.peak_grid_charge_threshold(), reserve - 0.1), 0.0)
    return {S.GRID_CHARGE_START_BELOW_PCT: emerg, S.GRID_CHARGE_STOP_AT_PCT: emerg + 3}


def _rescue_window(pol: Policy, codec=None) -> dict:
    return (codec or DEFAULT_CODEC).encode(rescue_settings(pol))


def decide(now: _dt.datetime, t: Telemetry, plan: RatePlan, pol: Policy,
           ext: ExternalSignals, state: BridgeState | None = None,
           codec=None) -> Decision:
    """Core TOU state machine. Returns the settings we want the device to hold, the
    resolved mode, and the next persistent state. `state` is optional so a stateless
    preview still works (a fresh BridgeState is used). `codec` turns the settings into
    the device's fields for Decision.config."""
    state = state or BridgeState()
    mode, ns = resolve_mode(now, t, plan, pol, ext, state)
    cfg: dict = {}

    if mode in ("FILL_NOW", "FILL_OFFPEAK", "PREPEAK_TOPUP"):
        if mode == "PREPEAK_TOPUP":
            target = ns.topup_target_pct
            why = topup_target_pct(pol, ext, now)[1] or "target set when the charge started"
            reason = (f"PRE-PEAK TOP-UP: grid-charge to {target:.0f}% before peak "
                      f"({why}; latched until reached or {TOPUP_STOP_LEAD_S // 60} min before peak)")
        else:
            target = ns.fill_target_pct
            when = "now" if mode == "FILL_NOW" else "off-peak"
            reason = f"FILL ({when}): grid-charge to {target:.0f}% then auto-stop"
        cfg.update(grid_charge_settings(target, manual=mode.startswith("FILL")))

    elif mode == "PEAK":
        peak_pol = pol
        if ns.peak_floor_override_pct is not None:
            peak_pol = replace(pol, peak_target_floor_pct=float(ns.peak_floor_override_pct))
        floor, emerg = peak_floors(peak_pol, ext)
        cfg[S.GRID_CHARGE_ENABLED] = False                          # no grid charging
        cfg[S.AC_CHARGE_STOP_PCT] = floor                           # discharge to floor
        cfg[S.GRID_CHARGE_START_BELOW_PCT] = emerg
        cfg[S.GRID_CHARGE_STOP_AT_PCT] = emerg + 3
        cfg[S.LOAD_DISCHARGE_START_PCT] = 100        # allow load-from-battery from full
        cfg[S.DISCHARGE_FLOOR_PCT] = floor
        notes = []
        if ext.hvac_running or ext.hvac_expected_soon:
            notes.append(f"HVAC grid-backstop@{emerg:.0f}%")
        if ext.solar_forecast_kwh_today is not None and ext.solar_forecast_kwh_today < pol.solar_low_kwh:
            notes.append(f"low-solar reserve@{floor:.0f}%")
        reason = f"PEAK ({plan.name}): battery-first to {floor:.0f}%, no grid charge"
        if notes:
            reason += " [" + "; ".join(notes) + "]"

    else:  # OFFPEAK_SOLAR — the main mode: self-consumption, wait for PV, no grid charge
        reserve = max(pol.reserve_floor_pct, pol.safety_soc_pct)  # never below BMS floor
        cfg[S.GRID_CHARGE_ENABLED] = False           # PV-only recharge; grid charging OFF
        # Put the force-charge window back to its rescue values EVERY off-peak tick. A
        # top-up or FILL sets both to its target, and this mode used to leave them there:
        # the unit has been seen grid-charging below ForceGridCHG_SOC with ACDCForceCHGEN=0,
        # so a leftover 95% threshold is a grid charge that nothing here asked for.
        cfg.update(rescue_settings(pol))
        cfg[S.AC_CHARGE_STOP_PCT] = reserve
        cfg[S.LOAD_DISCHARGE_START_PCT] = 100
        cfg[S.DISCHARGE_FLOOR_PCT] = reserve
        reason = "OFF-PEAK: self-consumption, wait for PV (no grid charge)"
        if pol.ev_hold_battery_offpeak and ext.ev_charging_w >= pol.ev_charging_threshold_w:
            # EV is filling from cheap grid: hold the pack where it is (PV may still add)
            hold = max(reserve, min(t.soc_pct, pol.full_target_pct))
            cfg[S.AC_CHARGE_STOP_PCT] = hold
            cfg[S.DISCHARGE_FLOOR_PCT] = hold
            reason = (f"OFF-PEAK: EV charging {ext.ev_charging_w:.0f} W from grid; "
                      f"battery held at {hold:.0f}% (no grid charge)")

    cfg[S.LOW_ALARM_PCT] = pol.low_alarm_pct
    return Decision(reason=reason, settings=cfg, mode=mode, state=ns, codec=codec)


# ---------------------------------------------------------------- loop
def _client_codec(client):
    """The codec of the device behind `client`, or DEFAULT_CODEC when it has none."""
    from solar_follower.drivers.base import SettingsCodec
    c = getattr(client, "codec", None)
    return c if isinstance(c, SettingsCodec) else DEFAULT_CODEC


def run(client, plan: RatePlan, pol: Policy, interval_s=60, once=False, state_path=None):
    last: dict = {}
    state = load_state(state_path)
    while True:
        now = _dt.datetime.now()
        t = client.read_status()
        ext = ExternalSignals()  # TODO: pull ecobee + solar forecast here (solar_follower.adaptive.signals)
        d = decide(now, t, plan, pol, ext, state, codec=_client_codec(client))
        state = d.state
        if state_path:
            save_state(state_path, state)
        changed = {k: v for k, v in d.config.items() if last.get(k) != v}
        print(f"{now:%H:%M} SoC={t.soc_pct:.0f}% [{d.mode}] | {d.reason}")
        if changed:
            client.apply_config(changed)
            last.update(changed)
        if once:
            return d
        time.sleep(interval_s)


# ---------------------------------------------------------------- FILL-only control
FILL_WRITE_MODES = ("FILL_NOW", "FILL_OFFPEAK")


def grid_off_settings(pol: Policy) -> dict:
    """Stop grid-charging AND restore the device's emergency grid-charge window."""
    return {S.GRID_CHARGE_ENABLED: False, S.MANUAL_FILL_FLAG: False,
            S.GRID_CHARGE_START_BELOW_PCT: pol.grid_charge_emergency_pct,
            S.GRID_CHARGE_STOP_AT_PCT: pol.grid_charge_emergency_pct + 3}


def _grid_off(pol: Policy, codec=None) -> dict:
    return (codec or DEFAULT_CODEC).encode(grid_off_settings(pol))


def fill_step(soc_pct: float, peak: bool, state: BridgeState, pol: Policy, codec=None):
    """Pure: decide the FILL-only device action for one tick.
    Returns (cfg_or_None, next_state, note). cfg is what to write (None = no write), in
    the device's own fields as `codec` writes them."""
    ns = replace(state)
    if not ns.fill_active:
        return None, ns, "idle (no FILL armed)"
    if ns.fill_mode == "offpeak" and peak:
        return None, ns, "FILL off-peak armed: holding until peak ends"
    if soc_pct >= ns.fill_target_pct - 0.5:
        ns.fill_active = False
        return (_grid_off(pol, codec), ns,
                f"FILL complete at {soc_pct:.0f}% -> grid-charge OFF (window restored)")
    return (_grid_charge_to(ns.fill_target_pct, manual=True, codec=codec), ns,
            f"FILL ({ns.fill_mode}): grid-charge to {ns.fill_target_pct:.0f}%")


def run_fill_only(client, plan: RatePlan, pol: Policy, interval_s=60, once=False, state_path=None):
    """Real-write loop scoped to manual FILL. Auto-stops at target; writes grid-OFF if a
    FILL is cancelled mid-charge. Logs (never writes) what the autonomous controller would do."""
    last_cfg: dict = {}
    codec = _client_codec(client)
    prev_fill = load_state(state_path).fill_active
    while True:
        now = _dt.datetime.now()
        t = client.read_status()
        peak = plan.is_peak(now)
        state = load_state(state_path)
        cfg, state, note = fill_step(t.soc_pct, peak, state, pol, codec)
        if (cfg is None and prev_fill and not state.fill_active
                and codec.decode(last_cfg).get(S.GRID_CHARGE_ENABLED) is True):
            cfg, note = _grid_off(pol, codec), "FILL cancelled -> grid-charge OFF (window restored)"
        if state_path:
            save_state(state_path, state)
        prev_fill = state.fill_active
        print(f"{now:%H:%M} SoC={t.soc_pct:.0f}% FILL[{note}]")
        if cfg and cfg != last_cfg:
            client.apply_config(cfg)
            last_cfg = cfg
        prev = decide(now, t, plan, pol, ExternalSignals(), state, codec=codec)
        if prev.mode not in FILL_WRITE_MODES:
            print(f"        [preview only] autonomous would set {prev.mode}: {prev.reason}")
        if once:
            return cfg, state, note
        time.sleep(interval_s)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulate", action="store_true", help="run one policy pass against a simulator (default)")
    ap.add_argument("--loop", action="store_true", help="run the continuous dispatch loop against the simulator")
    ap.add_argument("--interval", type=int, default=60, help="loop interval seconds (with --loop)")
    ap.add_argument("--hour", type=int, help="simulate a specific hour (0-23) once")
    ap.add_argument("--minute", type=int, default=0, help="(with --hour) minute for the preview")
    ap.add_argument("--soc", type=float, default=None, help="(with --hour) simulated SoC %%")
    ap.add_argument("--hvac", action="store_true", help="(with --hour) mark HVAC active/expected")
    ap.add_argument("--solar", type=float, default=None, help="(with --hour) solar forecast kWh today")
    ap.add_argument("--config", default=None, help="path to a policy JSON (see config/policy.example.json)")
    ap.add_argument("--state", default=DEFAULT_STATE, help="path to the persistent state JSON")
    ap.add_argument("--fill", action="store_true", help="arm the one-shot FILL override")
    ap.add_argument("--fill-when", choices=["now", "offpeak"], default="now",
                    help="'now' = grid-charge immediately (even at peak); 'offpeak' = hold until off-peak")
    ap.add_argument("--fill-target", type=float, default=None, help="FILL target %% (default: full_target_pct)")
    ap.add_argument("--clear-fill", action="store_true", help="disarm the FILL override")
    ap.add_argument("--fill-loop", action="store_true",
                    help="REAL-WRITE loop scoped to manual FILL. Grid-charges to the "
                         "FILL target and auto-stops; peak rules are preview-only.")
    ap.add_argument("--driver", default=None,
                    help="(with --fill-loop) the device driver (default: "
                         "SOLAR_FOLLOWER_DRIVER, else pomcube)")
    ap.add_argument("--allow-simulated", action="store_true",
                    help="(with --fill-loop) allow a simulated driver such as 'fake'")
    args = ap.parse_args()
    plan, pol = RatePlan(), load_policy(args.config)

    if args.fill or args.clear_fill:
        st = load_state(args.state)
        if args.clear_fill:
            st.fill_active = False
            print("FILL override cleared.")
        if args.fill:
            st.fill_active = True
            st.fill_mode = args.fill_when
            st.fill_target_pct = args.fill_target if args.fill_target is not None else pol.full_target_pct
            print(f"FILL armed: when={st.fill_mode} target={st.fill_target_pct:.0f}% "
                  f"(one-and-done; auto-clears at target).")
        save_state(args.state, st)
    elif args.hour is not None:
        now = _dt.datetime.now().replace(hour=args.hour, minute=args.minute, second=0, microsecond=0)
        from solar_follower.safety import open_simulator
        t = (open_simulator(args.soc) if args.soc is not None else open_simulator()).read_status()
        ext = ExternalSignals(hvac_running=args.hvac, hvac_expected_soon=args.hvac,
                              solar_forecast_kwh_today=args.solar)
        d = decide(now, t, plan, pol, ext, load_state(args.state))
        print(f"{now:%H:%M} SoC={t.soc_pct:.0f}% [{d.mode}] -> {d.reason}\n"
              f"   config: {json.dumps(d.config, indent=2)}")
    elif args.fill_loop:
        from solar_follower import drivers as _drivers
        from solar_follower.common.env import load_env as _load_env
        from solar_follower.safety import open_device
        name = _drivers.selected_name(_load_env(), args.driver)
        _drivers.check_simulated(name, args.allow_simulated, "the FILL loop")
        client = open_device(name, allow_writes=True, policy=pol)
        print(f"FILL-only control loop via {type(client).__name__} "
              f"(REAL writes for manual FILL; peak rules preview-only).")
        run_fill_only(client, plan, pol, interval_s=args.interval, state_path=args.state)
    elif args.loop:
        from solar_follower.safety import open_simulator
        run(open_simulator(), plan, pol, interval_s=args.interval, once=False,
            state_path=args.state)
    else:
        from solar_follower.safety import open_simulator
        run(open_simulator(), plan, pol, once=True)


if __name__ == "__main__":
    main()
