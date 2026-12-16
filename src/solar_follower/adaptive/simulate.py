#!/usr/bin/env python3
"""
Battery backtester — replay logged load & solar under a control strategy.

load_w and solar_w in `samples` are EXOGENOUS (house consumption and PV production,
independent of what the battery did), so we can re-dispatch the battery under a
different strategy and compute the counterfactual grid import/export -> a bill. This
is how we score "who wins": self-consumption vs the TOU rule vs the planner, each
measured against the ACTUAL logged bill rather than against one another.

Battery model: SoC in kWh, charge/discharge power limits, a charge efficiency
(round-trip losses), and floor/ceiling in %. Strategies are pluggable functions
deciding the battery's role each step given (when, peak, net_w, ctx).
"""
from __future__ import annotations
import datetime as _dt
from dataclasses import dataclass

from solar_follower.common.rateplan import Tariff
from solar_follower.adaptive.policy import Policy
from solar_follower.adaptive.cost import Buckets


@dataclass
class SimResult:
    buckets: Buckets
    end_soc_pct: float
    min_soc_pct: float
    hit_floor: bool
    last_ts: int | None = None      # timestamp of the last priced sample; see run(prev_ts=)
    end_soc_kwh: float = 0.0        # unrounded end state, for chaining runs without drift


def _step(strategy, when, peak, net_w, soc_kwh, cap_kwh, pol):
    """Return (batt_discharge_w, batt_charge_w) the strategy wants this step,
    already clamped to power limits and SoC room. net_w = load - solar (>0 deficit)."""
    dis_lim = pol.max_dsg_w
    chg_lim = pol.charge_power_kw * 1000.0
    floor_kwh = pol.reserve_floor_pct / 100.0 * cap_kwh
    peak_floor_kwh = pol.peak_target_floor_pct / 100.0 * cap_kwh
    safety_kwh = pol.safety_soc_pct / 100.0 * cap_kwh
    max_kwh = pol.full_target_pct / 100.0 * cap_kwh
    want_dis, want_chg = strategy(when, peak, net_w, soc_kwh, cap_kwh, pol)
    # clamp discharge to power + available energy above the relevant floor
    fl = peak_floor_kwh if peak else floor_kwh
    fl = max(fl, safety_kwh)
    avail_w = max(0.0, (soc_kwh - fl)) * 3600.0    # 1h worth; step scales later
    dis = min(want_dis, dis_lim)
    # clamp charge to power + room to ceiling
    room_w = max(0.0, (max_kwh - soc_kwh)) * 3600.0
    chg = min(want_chg, chg_lim)
    return dis, chg, avail_w, room_w


def _self_consumption(when, peak, net_w, soc_kwh, cap_kwh, pol):
    """Plain self-consumption: cover any deficit from battery, soak any surplus.

    NOT a baseline. This is a PROPOSED policy like the others -- a hypothetical,
    invented here, that no hardware has ever run. It was once called "baseline", which quietly misled every comparison built on it: on
    one logged block the real unit never dropped below 74% SoC while this policy pinned
    the pack to its floor from the first afternoon. The
    true baseline is the ACTUAL measured bill, priced from the logged grid meter
    with no simulation at all -- see planner.compare_span's `actual`."""
    if net_w > 0:
        return net_w, 0.0
    return 0.0, -net_w


def _rule_tou(when, peak, net_w, soc_kwh, cap_kwh, pol):
    """Store solar; HOLD the battery off-peak (let cheap grid serve load); discharge
    at peak to cover load. The net-billing win: midday solar -> peak instead of cheap export."""
    if net_w < 0:               # surplus -> always store solar (charge)
        return 0.0, -net_w
    if peak:                    # deficit at peak -> discharge to cover
        return net_w, 0.0
    return 0.0, 0.0             # deficit off-peak -> hold battery, grid covers


def _planner(when, peak, net_w, soc_kwh, cap_kwh, pol):
    """Like rule, but also tops up from the grid in the early-afternoon off-peak window
    (before the peak window) when PV hasn't filled the pack -- valid under net billing because
    the peak/off-peak import spread exceeds round-trip losses. Heuristic phase-1 planner;
    a forecast MPC replaces the fixed 12-16h window later."""
    if net_w < 0:                       # surplus -> store solar
        return 0.0, -net_w
    if peak:                            # deficit at peak -> discharge to cover
        return net_w, 0.0
    if 13 <= when.hour < 17 and soc_kwh < pol.full_target_pct / 100.0 * cap_kwh:
        # pre-peak grid top-up: charge at full power (on top of serving load from grid)
        return 0.0, pol.charge_power_kw * 1000.0
    return 0.0, 0.0                     # otherwise hold off-peak


def schedule_strategy(schedule: dict, bucket_s: int = 900, load_following: bool = True):
    """Wrap a precomputed {ts: (charge_w, discharge_w)} plan as a strategy function.

    The LP dispatcher (solar_follower.adaptive.dispatch) optimises over a whole horizon at once,
    so it cannot be expressed as the per-step callable the other strategies use. Replaying
    its schedule through this wrapper means it is scored by the SAME accounting, floor
    clamps and bill estimator as the other strategies — the tournament stays a fair
    comparison instead of pitting one strategy's cost model against another's.

    `load_following` (default on) is not a detail — without it the LP loses to the rule
    engine. The plan is an open-loop power trajectory sized to each bucket's MEAN load,
    but real load moves within the bucket. Whenever it dips below the planned discharge,
    the surplus leaves as export earning the low export price instead of serving load worth
    up to the peak price, and that asymmetry makes tracking error strictly expensive:
    replaying one logged day open-loop dumped 4.45 kWh and turned a plan that beat the
    rule engine by 20% into a result that lost to it. Load-following clamps discharge to the instantaneous deficit
    (never push stored energy to the grid) and lets charge absorb any PV surplus the plan
    did not foresee. This also matches the hardware: the inverter load-follows on its own
    against SoC thresholds — it does not take a raw power trajectory.
    """
    def _sched(when, peak, net_w, soc_kwh, cap_kwh, pol, _s=schedule, _b=bucket_s):
        ts = int(when.timestamp())
        hit = _s.get(ts - (ts % _b))        # floor onto the planning grid
        if hit is None:
            return (0.0, max(0.0, -net_w)) if load_following else (0.0, 0.0)
        chg, dis = hit[0], hit[1]
        if load_following:
            dis = min(dis, max(0.0, net_w))          # never export stored energy
            chg = max(chg, max(0.0, -net_w))         # soak PV rather than export it
        return dis, chg
    return _sched


def intent_strategy(schedule: dict, bucket_s: int = 900):
    """Execute a plan's INTENT rather than its power trajectory.

    schedule_strategy above replays the LP's per-bucket kW numbers and clamps them to the
    instantaneous load. That is faithful to the numbers and unfaithful to the plan: a
    bucket's discharge is sized to the MEAN deficit, so every minute the house draws
    less than the mean wastes planned discharge that is never made up, and every minute
    it draws more is imported at peak price. Measured on one logged block, the
    LP's own optimum was about 14% cheaper than what that replay scored, which ended on an
    80% pack the plan had meant to run down to 15% -- and so the LP "lost" to a heuristic that
    simply covers the whole deficit at peak.

    What the LP decided in a bucket is one of four things, and executing that decision
    closed-loop is what the hardware does anyway (the inverter load-follows against
    thresholds; it does not take a power trajectory):
      * DISCHARGE  (dis > 0)                 -> cover the instantaneous deficit
      * GRID-CHARGE (chg beyond the PV mean) -> charge at the planned rate; grid serves load
      * PV-CHARGE  (0 < chg <= PV mean)      -> self-consume: soak surplus, cover any deficit
                                                (a deficit minute inside a surplus bucket is
                                                just a little less charging, not an import)
      * HOLD       (nothing)                 -> soak PV surplus only; the grid serves the load
    Schedule values are (charge_w, discharge_w[, pv_surplus_mean_w]); without the third
    element any charging counts as PV-charge. The SoC floor/ceiling clamps in _step/run
    still bound everything. Never exports stored energy.
    """
    def _s(when, peak, net_w, soc_kwh, cap_kwh, pol, _sc=schedule, _b=bucket_s):
        ts = int(when.timestamp())
        pv_surplus = max(0.0, -net_w)
        deficit = max(0.0, net_w)
        hit = _sc.get(ts - (ts % _b))
        if hit is None:
            return 0.0, pv_surplus
        chg, dis = hit[0], hit[1]
        pv_mean = hit[2] if len(hit) > 2 else float("inf")
        if dis > 1.0:
            return deficit, pv_surplus if deficit == 0.0 else 0.0
        if chg > 1.0:
            if chg > pv_mean + 50.0:                     # grid charging
                return 0.0, max(chg, pv_surplus)
            return deficit, pv_surplus                   # PV charging == self-consume
        return 0.0, pv_surplus                           # hold
    return _s


STRATEGIES = {"self_consumption": _self_consumption, "rule": _rule_tou,
              "planner": _planner}


def run(samples, tariff: Tariff, pol: Policy, strategy_name: str,
        start_soc_pct: float = 50.0, trace: list | None = None,
        prev_ts: int | None = None) -> SimResult:
    """samples: rows with ts, load_w, solar_w (sqlite3.Row or dicts). Returns SimResult.

    Pass `trace` to collect the per-interval path (ts, peak, load/solar W, SoC %, and
    the signed grid kWh for that step) as the run proceeds. Charting the strategies
    against each other needs exactly this, and taking it from the real loop keeps the
    picture honest -- a separate replay for plotting could drift from what is scored.

    `prev_ts` seeds the interval width of the FIRST sample, and exists so a caller that
    splits one continuous history into consecutive chunks still prices every second of
    it. Each sample's energy is (this ts - previous ts); with no seed the first sample
    of a chunk falls back to one minute. That default is right for a fresh run and
    silently wrong for a chained one: `planner._lp_span` re-solves once per 15-minute
    bucket and called this once per bucket, so every logger gap that straddled a bucket
    boundary was billed as 60 s. Over one logged block that hid 20.8 hours
    and 22.6 kWh -- 6.5% of the net load -- from the LP alone, while the three
    per-step strategies (run end to end in one call) paid for all of it. That accounted
    for nearly all of the LP's apparent win over the planner. Chained callers MUST pass the
    previous chunk's `SimResult.last_ts`; tests/test_continuity.py pins the equivalence.
    """
    strat = STRATEGIES[strategy_name] if isinstance(strategy_name, str) else strategy_name
    cap = pol.battery_capacity_kwh
    soc = start_soc_pct / 100.0 * cap
    chg_eff = pol.charge_derate
    b = Buckets()
    min_soc = soc
    safety_kwh = pol.safety_soc_pct / 100.0 * cap
    for r in samples:
        ts = r["ts"]; load = r["load_w"]; solar = r["solar_w"]
        if load is None or solar is None:
            prev_ts = ts; continue
        dt_h = (ts - prev_ts) / 3600.0 if prev_ts is not None else 1 / 60.0
        dt_h = min(dt_h, 0.5)
        when = _dt.datetime.fromtimestamp(ts)
        peak = tariff.is_peak(when)
        net = load - solar
        dis, chg, avail_w, room_w = _step(strat, when, peak, net, soc, cap, pol)
        # energy accounting for this interval (clamp discharge to the active floor)
        fl = (pol.peak_target_floor_pct if peak else pol.reserve_floor_pct) / 100.0 * cap
        fl = max(fl, safety_kwh)
        dis_kwh = min(dis * dt_h / 1000.0, max(0.0, soc - fl))
        max_kwh = pol.full_target_pct / 100.0 * cap
        chg_kwh_in = min(chg * dt_h / 1000.0, max(0.0, (max_kwh - soc)) / chg_eff)
        soc = soc - dis_kwh + chg_kwh_in * chg_eff
        min_soc = min(min_soc, soc)
        # resulting grid flow (kWh this interval)
        net_kwh = net * dt_h / 1000.0
        grid_kwh = net_kwh - dis_kwh + chg_kwh_in       # + = import, - = export
        if grid_kwh >= 0:
            b.add(tariff, when, grid_kwh, 0.0)
        else:
            b.add(tariff, when, 0.0, -grid_kwh)
        if trace is not None:
            w = tariff.window_at(when)
            trace.append({
                "ts": ts, "peak": bool(peak), "label": w.label if w else "off-peak",
                "price": round(w.price, 5) if w else None,
                "load_w": load, "solar_w": solar,
                "soc_pct": round(soc / cap * 100.0, 2),
                "grid_kwh": round(grid_kwh, 6),
                "batt_kwh": round(chg_kwh_in * chg_eff - dis_kwh, 6),  # + charge / - discharge
                "dt_h": round(dt_h, 6),
            })
        prev_ts = ts
    if samples:
        first = samples[0]["ts"]; last = samples[-1]["ts"]
        b.days = (last - first) / 86400.0
    return SimResult(buckets=b, end_soc_pct=round(soc / cap * 100, 1),
                     min_soc_pct=round(min_soc / cap * 100, 1),
                     hit_floor=min_soc <= safety_kwh + 0.05, last_ts=prev_ts,
                     end_soc_kwh=soc)
