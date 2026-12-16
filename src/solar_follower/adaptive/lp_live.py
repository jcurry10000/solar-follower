#!/usr/bin/env python3
"""
Turn one live LP receding-horizon solve into the SAME setDeviceConfig vocabulary
engine.decide() already writes, so the controller's guardrails (clamp_cfg), transport,
and apply/log plumbing stay identical no matter which strategy is driving.

The device has no "charge at X kW" command -- only SOC-threshold fields (force grid
charge on/off with a start/stop SOC, a discharge floor). The LP's raw output is a kW
charge/discharge target for the next bucket, which doesn't fit that vocabulary
directly. The bridge is the tournament's own INTENT classification
(solar_follower.adaptive.simulate.intent_strategy): DISCHARGE / GRID-CHARGE / PV-CHARGE /
HOLD are exactly the four things the hardware itself supports (it load-follows against
thresholds; it does not take a power trajectory), so classifying the LP's bucket into
one of those four and mapping EACH to the corresponding rule-engine config block keeps
live execution and the backtest governed by one rule, not two invented separately.

Re-solved every tick (closed-loop, receding-horizon/MPC): a bad forecast in one bucket
only steers one bucket. The next tick re-solves from the pack's real measured SoC.
"""
from __future__ import annotations
import datetime as _dt

from solar_follower.adaptive import dispatch, forecast
from solar_follower.adaptive.engine import grid_charge_settings, DEFAULT_CODEC
from solar_follower.drivers.base import Setting as S
from solar_follower.adaptive.policy import Policy

# Same margin simulate.intent_strategy uses (50 W) to call a bucket "grid charging"
# rather than "PV charging", just expressed in this module's kW units.
GRID_CHARGE_MARGIN_KW = 0.05


def classify_intent(chg_kw: float, dis_kw: float, pv_surplus_kw: float) -> str:
    """The same four-way split simulate.intent_strategy applies in the backtest,
    factored out so live and backtested decisions are governed by one rule.

    `pv_surplus_kw` is the PV left over AFTER the house -- max(0, solar - load) -- which
    is the only PV that can reach the pack, and is what the backtest passes as the third
    schedule element (planner._lp_span). A charge larger than that is coming from the
    grid."""
    if dis_kw > 0.001:
        return "DISCHARGE"
    if chg_kw > 0.001:
        return ("GRID-CHARGE" if chg_kw > pv_surplus_kw + GRID_CHARGE_MARGIN_KW
                else "PV-CHARGE")
    return "HOLD"


def intent_to_settings(intent: str, soc_pct: float, plan_soc_kwh: float | None,
                       pol: Policy) -> tuple[dict, str]:
    """Map one bucket's intent to neutral settings. Mirrors engine.decide()'s PEAK /
    OFFPEAK_SOLAR blocks field-for-field so clamp_cfg's guardrails (reserve floor,
    safety floor, charge ceiling) apply completely unchanged.

    `plan_soc_kwh` is the LP's own end-of-bucket target SoC (from this solve, not a
    day-ahead promise) -- used as THIS bucket's discharge floor when discharging, so a
    bucket that plans to run the pack down further than the static reserve is honored,
    but never below it (clamp_cfg still enforces reserve/safety as a hard floor).
    """
    reserve = max(pol.reserve_floor_pct, pol.safety_soc_pct)
    cap = pol.battery_capacity_kwh
    bucket_floor_pct = (max(reserve, min(100.0, (plan_soc_kwh / cap) * 100.0))
                        if plan_soc_kwh is not None and cap > 0 else reserve)

    if intent == "GRID-CHARGE":
        target = min(pol.full_target_pct, max(soc_pct, bucket_floor_pct))
        cfg = grid_charge_settings(target, manual=False)
        reason = f"LP GRID-CHARGE toward {target:.0f}% this bucket"
    elif intent == "DISCHARGE":
        cfg = {
            S.GRID_CHARGE_ENABLED: False,
            S.AC_CHARGE_STOP_PCT: bucket_floor_pct,
            S.LOAD_DISCHARGE_START_PCT: 100,
            S.DISCHARGE_FLOOR_PCT: bucket_floor_pct,
        }
        reason = f"LP DISCHARGE to cover load, floor {bucket_floor_pct:.0f}% this bucket"
    elif intent == "PV-CHARGE":
        cfg = {
            S.GRID_CHARGE_ENABLED: False,
            S.AC_CHARGE_STOP_PCT: reserve,
            S.LOAD_DISCHARGE_START_PCT: 100,
            S.DISCHARGE_FLOOR_PCT: reserve,
        }
        reason = "LP PV-CHARGE (self-consume, soak PV surplus)"
    else:  # HOLD -- nothing to do; soak any PV surplus, let the grid serve the load
        hold = max(reserve, min(soc_pct, pol.full_target_pct))
        cfg = {
            S.GRID_CHARGE_ENABLED: False,
            S.AC_CHARGE_STOP_PCT: reserve,
            S.LOAD_DISCHARGE_START_PCT: 100,
            S.DISCHARGE_FLOOR_PCT: hold,
        }
        reason = f"LP HOLD at {hold:.0f}% (grid serves load; PV still soaks in)"
    cfg[S.LOW_ALARM_PCT] = pol.low_alarm_pct
    return cfg, reason


def intent_to_cfg(intent: str, soc_pct: float, plan_soc_kwh: float | None,
                  pol: Policy, codec=None) -> tuple[dict, str]:
    """intent_to_settings() in the device's own fields, made with `codec`."""
    st, reason = intent_to_settings(intent, soc_pct, plan_soc_kwh, pol)
    return (codec or DEFAULT_CODEC).encode(st), reason


def lp_decide(con, tariff, pol: Policy, now: _dt.datetime, soc_pct: float,
             horizon_days: float = 1.0, bucket_s: int = dispatch.DEFAULT_BUCKET_S,
             codec=None):
    """One receding-horizon LP solve for `now`. Returns (cfg, reason, intent) -- cfg is
    None (with a reason explaining why) when the solver is unavailable, there isn't
    enough logged history yet for a forecast, or the solve itself fails, so the caller
    can fall back to the rule engine rather than running with no decision at all.
    """
    if not dispatch.HAVE_SOLVER:
        return None, "LP unavailable (scipy not installed)", None
    steps = forecast.forecast_steps(con, now, horizon_days, bucket_s,
                                    uplift_z=getattr(pol, "load_forecast_uplift_z", 0.0))
    if not steps:
        return None, "LP unavailable (not enough logged history for a forecast yet)", None
    soc0_kwh = soc_pct / 100.0 * pol.battery_capacity_kwh
    try:
        plan = dispatch.solve(steps, tariff, pol, soc0_kwh=soc0_kwh)
    except Exception as e:
        return None, f"LP solve error: {type(e).__name__}: {e}", None
    if plan.status != "optimal" or not plan.charge_kw:
        return None, f"LP solve failed (status={plan.status})", None

    chg_kw, dis_kw, pv_kw = plan.charge_kw[0], plan.discharge_kw[0], steps[0].solar_kw
    # Compare the charge against PV SURPLUS, as the backtest does, not against total PV.
    # Against total PV, a 2 kW charge under 3 kW of sun and a 2.5 kW house read as
    # PV-CHARGE (no force-charge written) when 1.5 kW of it had to come from the grid --
    # the same solve the tournament executes, and scores, as a GRID-CHARGE.
    pv_surplus_kw = max(0.0, pv_kw - steps[0].load_kw)
    intent = classify_intent(chg_kw, dis_kw, pv_surplus_kw)
    plan_soc_kwh = plan.soc_kwh[0] if plan.soc_kwh else None
    cfg, reason = intent_to_cfg(intent, soc_pct, plan_soc_kwh, pol, codec)
    reason += (f" [solve: chg={chg_kw:.2f}kW dis={dis_kw:.2f}kW pv_fc={pv_kw:.2f}kW "
               f"pv_surplus={pv_surplus_kw:.2f}kW]")
    return cfg, reason, intent
