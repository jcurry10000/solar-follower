#!/usr/bin/env python3
"""
Battery grid-charge TIMING auto-tune -- explicitly scoped: changing when the
battery charges from grid or PV is fine to automate, while the minimum and maximum
charge SoC percentages (safety_soc_pct, reserve_floor_pct, peak_target_floor_pct,
full_target_pct, grid_charge_emergency_pct, and the related fields) always require
explicit approval from the user. This module can ONLY ever touch TUNABLE_FIELDS below --
by construction, not by filtering a blacklist, so a future edit can't accidentally widen
its reach.

Mechanism: reuses the EXISTING strategy_eval evidence (solar_follower.adaptive.controller's
daily backtest tournament, already comparing baseline/rule/planner cost on real logged
days) rather than inventing a new backtest. "planner" differs from "rule" by exactly
one behavior: proactively grid-charging midday ahead of peak. That's precisely what
Policy.prepeak_topup_enabled toggles in the LIVE engine. So: if planner has been
beating rule by a clear, sustained margin over real recent days, turn the toggle on;
if rule has been beating planner, turn it off. Every change is logged to
autotune_log with the exact $ comparison that justified it (see solar_follower.common.db).

Requires several days of BOTH strategies' evidence before acting (MIN_DAYS) and a
real margin, not noise (MARGIN_FRAC) -- avoids flip-flopping the toggle daily.
"""
from __future__ import annotations
import datetime as _dt, json, os, time
from solar_follower.common import db as _db
from solar_follower.adaptive.cost import write_json_atomic

LOOKBACK_DAYS = 7
MIN_DAYS = 3          # each strategy needs at least this many evaluated days
MARGIN_FRAC = 0.05    # require >=5% cost improvement over the current setting to switch
TUNABLE_FIELDS = ("prepeak_topup_enabled",)   # the ONLY field this module may ever write


def _recent_strategy_totals(con, lookback_days: int) -> dict:
    """Per-strategy cost over the recent days that are evidence.

    Ranked on adjusted_cost -- the day's energy less the charge it left in the pack --
    as the strategy_eval schema says to (db.ensure_strategy_eval). Raw `cost` bills a
    strategy for banking cheap energy and refunds nothing when it spends it next evening,
    and `planner` is exactly the strategy that banks, so the toggle this drives was
    being decided on a number biased against one side. Only high-fidelity days count: a
    day the logger half-missed says more about the logger than about either strategy.

    A database from before those columns existed has neither; it is summed on `cost`
    over every row, as before, since there is nothing better in it.
    """
    since_day = (_dt.datetime.now() - _dt.timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    cols = {r[1] for r in con.execute("PRAGMA table_info(strategy_eval)")}
    if not cols:                    # no table yet: no evidence, not an error
        return {"totals": {}, "days": {}}
    value = "COALESCE(adjusted_cost, cost)" if "adjusted_cost" in cols else "cost"
    where = " AND high_fidelity = 1" if "high_fidelity" in cols else ""
    rows = con.execute(f"SELECT day, strategy, {value} AS c FROM strategy_eval "
                       f"WHERE day >= ?{where}", (since_day,)).fetchall()
    totals: dict = {}
    days_seen: dict = {}
    for r in rows:
        if r["c"] is None:
            continue
        totals[r["strategy"]] = totals.get(r["strategy"], 0.0) + r["c"]
        days_seen.setdefault(r["strategy"], set()).add(r["day"])
    return {"totals": totals, "days": {k: len(v) for k, v in days_seen.items()}}


def assess_topup_toggle(con, lookback_days: int = LOOKBACK_DAYS, min_days: int = MIN_DAYS,
                        margin_frac: float = MARGIN_FRAC) -> dict:
    """Always returns {'evidence': dict|None, 'reason': str}.

    Three quite different situations produce no change -- no days yet, not enough days,
    and enough days but the two strategies are within noise of each other. The daily
    digest used to print all three as "not enough strategy_eval days yet", which is
    actively misleading once the day count is met: with 6 days of both strategies the
    real blocker could be the rule engine leading the planner by only 3.9%, under the 5%
    margin. `reason` says which of the three it actually is.
    """
    data = _recent_strategy_totals(con, lookback_days)
    totals, days = data["totals"], data["days"]
    if "rule" not in totals or "planner" not in totals:
        return {"evidence": None,
                "reason": f"no backtested days for both strategies in the last {lookback_days}d"}
    n_rule, n_plan = days.get("rule", 0), days.get("planner", 0)
    if n_rule < min_days or n_plan < min_days:
        return {"evidence": None,
                "reason": f"only {min(n_rule, n_plan)}/{min_days} evaluated days so far"}
    cheaper, other = ("planner", "rule") if totals["planner"] < totals["rule"] else ("rule", "planner")
    if totals[other] <= 0:
        return {"evidence": None, "reason": "degenerate totals (zero-cost days)"}
    improvement = (totals[other] - totals[cheaper]) / totals[other]
    ev = {"winner": cheaper, "rule_cost": round(totals["rule"], 2),
          "planner_cost": round(totals["planner"], 2), "days_rule": n_rule,
          "days_planner": n_plan, "improvement_frac": round(improvement, 4)}
    if improvement < margin_frac:
        return {"evidence": None,
                "reason": (f"{min(n_rule, n_plan)} days evaluated, but {cheaper} leads "
                           f"{other} by only {improvement * 100:.1f}% "
                           f"(need {margin_frac * 100:.0f}%) -- still within noise")}
    return {"evidence": ev, "reason": f"{cheaper} clears the {margin_frac * 100:.0f}% margin"}


def evaluate_topup_toggle(con, lookback_days: int = LOOKBACK_DAYS, min_days: int = MIN_DAYS,
                          margin_frac: float = MARGIN_FRAC) -> dict | None:
    """None if there isn't enough evidence yet or no clear winner; otherwise the
    comparison dict (winner, both totals, both day-counts, improvement fraction)."""
    return assess_topup_toggle(con, lookback_days, min_days, margin_frac)["evidence"]


def apply_battery_autotune(con, policy_path: str, **kw) -> dict:
    """Flip prepeak_topup_enabled to match whichever strategy is currently winning,
    ONLY if the evidence clears the bar in evaluate_topup_toggle(). Preserves every
    other key in the raw policy JSON (including _comment/_note documentation) --
    never round-trips through the Policy dataclass, which would drop them."""
    assessment = assess_topup_toggle(con, **kw)
    evidence, reason = assessment["evidence"], assessment["reason"]
    if evidence is None:
        return {"changed": {}, "evidence": None, "reason": reason}

    raw = {}
    if os.path.exists(policy_path):
        with open(policy_path) as f:
            raw = json.load(f)
    target_enabled = (evidence["winner"] == "planner")
    cur = bool(raw.get("prepeak_topup_enabled", True))
    changed = {}
    if cur != target_enabled:
        raw["prepeak_topup_enabled"] = target_enabled
        changed["prepeak_topup_enabled"] = (cur, target_enabled)
        loser = "rule" if evidence["winner"] == "planner" else "planner"
        # File first, audit row second. The row used to be committed before the write,
        # so a failed write would leave autotune_log recording a change that never
        # happened; and the write truncated policy.json in place, so a crash mid-write
        # would leave the controller's policy file empty. The write is now atomic (temp
        # + fsync + rename): either the old policy or the new one, and the audit row
        # only once the new one is really on disk.
        write_json_atomic(policy_path, raw)
        _db.record_autotune(
            con, int(time.time()), "battery", "prepeak_topup_enabled", cur, target_enabled,
            reason=(f"strategy_eval: {evidence['winner']} beat {loser} by "
                   f"{evidence['improvement_frac'] * 100:.1f}% over the last "
                   f"{min(evidence['days_rule'], evidence['days_planner'])}+ days"),
            evidence_json=json.dumps(evidence))
    return {"changed": changed, "evidence": evidence, "reason": reason}
