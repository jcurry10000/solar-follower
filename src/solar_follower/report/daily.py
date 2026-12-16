#!/usr/bin/env python3
"""
Daily digest -- runs both auto-tune steps (bounded to timing/comfort, NEVER battery
safety floors -- see solar_follower.climate.autotune / solar_follower.adaptive.autotune), then
builds a short human-readable report: battery strategy_eval "who wins" evidence, any
auto-tune change made (with its full evidence), climate decision-vs-actual stats, and
an empirical HVAC $ cost breakdown -- then sends it via ntfy.sh (solar_follower.common.notify),
a no-account, no-signup channel appropriate for a temporary/experimental deployment.

Meant to run once daily via a systemd timer (deploy/systemd/pomcube-daily-report.*).
"""
from __future__ import annotations
import argparse, datetime as _dt, os, time

from solar_follower.common import db as _db
from solar_follower.adaptive import planner, cost
from solar_follower.adaptive.policy import load_policy
from solar_follower.common.env import repo_root
from solar_follower.common.rateplan import load_tariff
from solar_follower.common.notify import send_ntfy, load_notify_config
from solar_follower.adaptive.autotune import apply_battery_autotune, assess_topup_toggle
from solar_follower.climate.autotune import apply_climate_autotune, learn_occupied_targets
from solar_follower.climate import hvac_cost
from solar_follower.adaptive import prepos, follow, slotcost
from solar_follower.report import watchdog


# table -> (label, expected poll interval seconds, staleness multiplier before WARN,
#           has an `ok` column so freshness counts only SUCCESSFUL rows)
# has_ok matters: a collector that keeps running but only writes failure rows (ok=0 --
# e.g. an expired ecobee token) would otherwise report "fresh" while logging nothing
# usable. Requiring ok=1 makes the health check track real data, not just liveness.
_HEALTH_TABLES = {
    "samples": ("battery logger", 60, 5, True),
    "hvac": ("ecobee collector", 300, 5, True),
    "sensors": ("ecobee sensors", 300, 5, False),
    "weather": ("weather collector", 300, 10, True),
    "climate_eval": ("climate controller", 300, 5, False),
    "ev_samples": ("EV charger poller", 30, 10, True),
}


# The span table scores the newest contiguous block, no longer than the controller's
# own rolling window (controller.MAX_EVAL_DAYS; not imported, because pulling in the
# controller pulls in the device client).
SPAN_MAX_DAYS = 21
AUTOTUNE_HISTORY_S = 48 * 3600


def _health_section(con) -> list:
    """Every service SHOULD be ticking on its own schedule; if one goes dark, the
    right response is a human checking the controller machine and falling back to the
    vendor apps (thermostat app, battery app) with confidence, not silently assuming automation is
    still running. This is the daily check for exactly that."""
    lines = ["== System health =="]
    now = int(time.time())
    any_stale = False
    for table, (label, interval_s, mult, has_ok) in _HEALTH_TABLES.items():
        if not _db.has_table(con, table):
            lines.append(f"  {label}: table missing entirely"); any_stale = True
            continue
        # For a table with an `ok` column, freshness is the last SUCCESSFUL row, not the
        # last row of any kind -- otherwise a crash-looping collector writing ok=0 rows
        # (or an auth failure that logs misses) reads as healthy while producing no data.
        # Confirm the column really exists (an older DB predating it, or a bare fixture,
        # shouldn't crash the whole digest) before filtering on it.
        has_ok_col = has_ok and any(
            r[1] == "ok" for r in con.execute(f"PRAGMA table_info({table})"))
        where = " WHERE ok = 1" if has_ok_col else ""
        row = con.execute(f"SELECT max(ts) AS mx FROM {table}{where}").fetchone()
        if not row or row["mx"] is None:
            lines.append(f"  {label}: no successful data logged yet"); any_stale = True
            continue
        age_min = (now - row["mx"]) / 60.0
        if age_min > (interval_s * mult) / 60.0:
            lines.append(f"  {label}: STALE -- last update {age_min:.0f} min ago")
            any_stale = True
        else:
            lines.append(f"  {label}: OK ({age_min:.0f} min ago)")
    if any_stale:
        lines.append("  -> at least one service is stale; the device(s) are still safe "
                     "to control directly via the ecobee/Pomcube apps regardless")
    return lines


def _battery_section(con) -> list:
    """Per-day cost, attributed from the continuous run rather than simulated per day.

    These rows are written by controller.evaluate_days, which runs each strategy once
    end-to-end across a contiguous block and splits the result by day. The pack is never
    reset at midnight, so a day showing a high cost genuinely spent that money -- it is
    not an artefact of the harness discarding yesterday's charge."""
    lines = ["== Battery, cost attributed per day (from the CONTINUOUS run -- "
             "the pack carries over; see the span table below for the ranking) =="]
    if not _db.has_table(con, "strategy_eval"):
        return lines + ["  no strategy_eval evidence yet"]
    rows = con.execute("SELECT day, strategy, cost, adjusted_cost, peak_cov_pct, "
                       "high_fidelity FROM strategy_eval "
                       "WHERE day >= date('now','-7 day') ORDER BY day, strategy").fetchall()
    if not rows:
        return lines + ["  no strategy_eval evidence yet"]
    by_day: dict = {}
    meta: dict = {}
    for r in rows:
        # Rank on adjusted_cost -- the day's energy less the charge it left in the pack.
        # Ranking on raw cost charges a strategy for banking cheap energy and refunds it
        # nothing when it spends that charge the next evening.
        c = r["adjusted_cost"] if r["adjusted_cost"] is not None else r["cost"]
        by_day.setdefault(r["day"], {})[r["strategy"]] = c
        meta[r["day"]] = (r["peak_cov_pct"], r["high_fidelity"])
    for day, costs in sorted(by_day.items()):
        winner = min(costs, key=costs.get)
        ranked = sorted(costs.values())
        margin = (ranked[1] - ranked[0]) if len(ranked) > 1 else 0.0
        parts = ", ".join(f"{k}=${v:.2f}" for k, v in costs.items())
        pcov, hifi = meta[day]
        flag = ""
        if hifi is not None and not hifi:
            flag = f"  [LOW FIDELITY: {pcov:.0f}% of the peak window logged]"
        # A winner decided by pennies is a tie, and saying so stops a day-to-day shuffle
        # between near-identical strategies from reading as a real change of regime.
        verdict = (f"(winner: {winner}, by ${margin:.2f})" if margin >= 0.25
                   else f"(tie, spread ${margin:.2f})")
        lines.append(f"  {day}: {parts}  {verdict}{flag}")
    return lines


def _span_section(con, tariff) -> list:
    """The carry-over-correct comparison: one continuous run, battery never reset.

    Reported alongside the per-day table because the two disagree, and this one is right.
    Charge is never given back or zeroed at midnight -- what a strategy does not spend on
    Friday is still in the pack on Saturday -- so restarting each day at a fixed SoC
    penalises precisely the strategies that bank cheap energy. It also lets the LP plan
    through the weekday/weekend seam, where the peak-window price can differ between
    weekdays and weekends."""
    lines = ["", "== Strategy tournament, CONTINUOUS (battery carries over; the "
                 "authoritative ranking) =="]
    if tariff is None or not _db.has_table(con, "samples"):
        return lines + ["  need a tariff and logged samples"]
    days = planner.distinct_days(con)
    if len(days) < 2:
        return lines + ["  need at least two complete logged days"]
    # The MOST RECENT contiguous run of scoreable days, capped at SPAN_MAX_DAYS. It used
    # to be the LONGEST run in all history, uncapped: after an outage the digest went on
    # ranking the strategies on the older block until the new one outgrew it, and the
    # span (two LP solves per 15 minutes of it) grew without limit.
    # A day is scoreable when at least half its MINUTES were logged (planner.
    # is_complete_day). That used to be "720 rows", which at 15 s logging is three hours.
    best: list = []
    for d in reversed(days):
        if not planner.is_complete_day(con, d):
            if best:
                break               # a hole ends the block
            continue                # incomplete days after the newest block: skip
        if best and (_dt.datetime.strptime(best[0], "%Y-%m-%d")
                     - _dt.datetime.strptime(d, "%Y-%m-%d")).days != 1:
            break
        best.insert(0, d)
        if len(best) >= SPAN_MAX_DAYS:
            break
    if not best:
        return lines + ["  not enough full days yet"]
    if len(best) < 2:
        return lines + [f"  the newest complete day ({best[0]}) stands alone -- no "
                        f"contiguous multi-day block ends there yet"]
    pol_path = os.path.join(repo_root(), "config", "policy.json")
    pol = load_policy(pol_path if os.path.exists(pol_path) else None)   # built-in defaults
    r = planner.compare_span(con, tariff, pol, best[0], best[-1], calib=cost.load_calib())
    if not r.get("strategies"):
        return lines + ["  span produced no result"]
    span_days = len(best)
    lines.append(f"  {best[0]} -> {best[-1]} ({span_days} contiguous days, "
                 f"{r['n_samples']} samples); residual charge credited at "
                 f"${r['residual_value_per_kwh']:.3f}/kWh")
    if r.get("actual"):
        a = r["actual"]
        lines.append(f"    {'ACTUAL':<17} ${a['cost']:>7.2f}  <- measured from the grid meter; "
                     f"what the unit really did ({a['import_kwh']:.0f} kWh imported)")
        if a.get("residual_credit"):
            lines.append(f"    {'':<17} (meter ${a['energy_cost']:.2f} less "
                         f"${a['residual_credit']:.2f} for the pack going "
                         f"{a['measured_start_soc_pct']:.0f}% -> "
                         f"{a['measured_end_soc_pct']:.0f}%, credited as for the strategies)")
    NOTE = {"rule": "PV-only; nothing runs this",
            "planner": "= what the LIVE rule engine does",
            "lp_fc": "LP on a real forecast -- what would ship",
            "lp": "LP replaying the real future -- an UPPER BOUND, not an offer"}
    for n in ("self_consumption", "rule", "planner", "lp_fc", "lp"):
        v = r["strategies"].get(n)
        if not v:
            continue
        vs_act = (f"  vs ACTUAL {r['saves_pct'][n]:>+5.1f}%"
                  if r.get("saves_pct") else "")
        note = f"  <- {NOTE[n]}" if n in NOTE else ""
        lines.append(f"    {n:<17} ${v['adjusted_cost']:>7.2f}  end SoC {v['end_soc_pct']:>5.1f}%"
                     f"  (${v['adjusted_cost'] / span_days:.2f}/day){vs_act}{note}")
    if r.get("fixed_charges") is not None:
        lines.append(f"    (every line above is ENERGY only; the fixed daily charge less "
                     f"the monthly credit adds ${r['fixed_charges']:.2f} over this span "
                     f"whatever the battery does)")
    ranked = sorted((v["adjusted_cost"], n) for n, v in r["strategies"].items())
    if len(ranked) > 1 and ranked[1][0] - ranked[0][0] < 0.02 * span_days:
        lines.append(f"  winner: {r['winner']} -- but only by ${ranked[1][0]-ranked[0][0]:.2f} "
                     f"over {span_days} days; treat {ranked[0][1]} and {ranked[1][1]} as tied.")
    else:
        lines.append(f"  winner: {r['winner']}")
    # `lp` winning is not an actionable result: it is the only row that gets to see the
    # future. Say so on the same line, or the digest quietly recommends a controller that
    # cannot be built.
    if r.get("winner") == "lp" and "lp_fc" in r["strategies"]:
        best_real = min((v["adjusted_cost"], n) for n, v in r["strategies"].items()
                        if n != "lp")
        lines.append(f"  ...but `lp` sees the real future. Among strategies that could "
                     f"actually run, {best_real[1]} is cheapest at ${best_real[0]:.2f} "
                     f"(lp_fc ${r['strategies']['lp_fc']['adjusted_cost']:.2f}, "
                     f"planner ${r['strategies']['planner']['adjusted_cost']:.2f}).")
    lowfi = [d for d, f in (r.get("fidelity") or {}).items() if not f["high_fidelity"]]
    if lowfi:
        lines.append(f"  low-fidelity days in this span (peak window under "
                     f"{planner.MIN_PEAK_COV_PCT:.0f}% logged): {', '.join(sorted(lowfi))}")
    return lines


def _climate_section(con) -> list:
    lines = ["", "== Climate (solar_follower.climate) =="]
    if not _db.has_table(con, "climate_eval"):
        return lines + ["  climate_eval table doesn't exist yet"]
    since = int(time.time()) - 86400
    rows = con.execute("SELECT * FROM climate_eval WHERE ts >= ?", (since,)).fetchall()
    if not rows:
        return lines + ["  no climate_eval rows in the last 24h"]
    real = [r for r in rows if r["reason"] != "no change"]
    lines.append(f"  {len(rows)} ticks in last 24h, {len(real)} with a proposed decision")
    diffs = [r["cool_f"] - r["actual_cool_f"] for r in real
            if r["cool_f"] is not None and r["actual_cool_f"] is not None]
    if diffs:
        lines.append(f"  avg proposed-vs-actual cool setpoint diff: "
                     f"{sum(diffs) / len(diffs):+.1f}F")
    on_peak_occ = sum(1 for r in rows if r["on_peak"] and r["occupied_count"])
    lines.append(f"  ticks with someone home during on-peak hours: {on_peak_occ}/{len(rows)}")
    return lines


def _prepos_section(con, days: int = 3) -> list:
    """HVAC pre-positioning: how many slot writes each peak window actually bought.

    This is the number the shadow period exists to produce. The first draft of this
    feature proposed a fresh slot on EVERY controller tick through a compressor cycle,
    so the question before it goes live is not "is the idea sound" but "what does a real
    day cost in writes" -- and that has to be readable here rather than grepped out of a
    log that rotates.

    Read it against the budget: about 5.5 compressor starts per peak window were measured on one
    installation, and the intended shape is one create, at most a resize, one delete per
    cycle. Materially more than that means the deadband or the pacing is too loose.
    """
    return _slot_writes_section(con, "prepos_log", "HVAC pre-positioning", days,
                                f"  budget: {prepos.MAX_WRITES_PER_DAY} writes/day; the "
                                f"intended shape is ~2 per compressor cycle, ~5-6 cycles "
                                f"a window")


def _follow_section(con, days: int = 3) -> list:
    """Off-peak load following: writes per night, and whether it is actually running.

    The shape to read: one create at dusk, a renewal every ~13 minutes, resizes when the
    house load really moves, one delete when PV takes over. A replay on one installation
    predicted about 45 writes a day; materially more means the deadband or the pacing is too loose, and
    materially FEWER probably means the energy gate is holding the pack back -- check the
    reserve in the [FOLLOW:hb] line before assuming the house load was just low.
    """
    return _slot_writes_section(con, "follow_log", "Off-peak load following", days,
                                f"  budget: {follow.MAX_WRITES_PER_DAY} writes/day; "
                                f"a replay on one installation predicted ~45/day")


def _slot_writes_section(con, table: str, title: str, days: int, budget_line: str) -> list:
    lines = ["", f"== {title} =="]
    if not _db.has_table(con, table):
        return lines + ["  no decisions logged yet (nothing has run since deploy?)"]
    since = int(time.time()) - days * 86400
    rows = con.execute(f"SELECT ts, kind, watts, live, ok FROM {table} WHERE ts >= ? "
                       "ORDER BY ts", (since,)).fetchall()
    if not rows:
        return lines + [f"  nothing in the last {days} days"]
    by_day: dict = {}
    for r in rows:
        d = _dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d")
        rec = by_day.setdefault(d, {"create": 0, "modify": 0, "delete": 0, "live": 0,
                                    "failed": 0, "watts": []})
        rec[r["kind"]] = rec.get(r["kind"], 0) + 1
        rec["live"] += int(r["live"] or 0)
        if r["live"] and r["ok"] == 0:
            rec["failed"] += 1
        if r["watts"]:
            rec["watts"].append(r["watts"])
    for d in sorted(by_day):
        v = by_day[d]
        total = v["create"] + v["modify"] + v["delete"]
        mode = "LIVE" if v["live"] else "shadow"
        w = (f", {min(v['watts'])}-{max(v['watts'])} W" if v["watts"] else "")
        lines.append(f"  {d}  {total:2d} writes ({mode}): {v['create']} create, "
                     f"{v['modify']} resize, {v['delete']} delete"
                     f"{w}" + (f"  [{v['failed']} FAILED]" if v["failed"] else ""))
    lines.append(budget_line)
    return lines


def _slot_write_cost_section(con, days: int = 3) -> list:
    """Is the timer lever still free? Asked of every write the controller actually made.

    The case for using slots as a CONTINUOUS lever rests on Cmd 0x87/0x88 not costing the
    10-20 s of output that setDeviceConfig does, and the original evidence for that was a
    single short measurement session. The load follower makes about 45 writes a
    night, so this turns production into the soak test. If a dropout count ever stops
    being zero, that is the signal to pull the follower back to shadow.
    """
    lines = ["", "== Slot-write cost (is the timer lever still free?) =="]
    try:
        judged, drops, renewals, rdrops, skipped, _rows = slotcost.summarise(con, days)
    except Exception as e:
        return lines + [f"  could not score: {type(e).__name__}: {e}"]
    if not judged:
        return lines + [f"  no judgeable live writes in the last {days} days "
                        f"({skipped} skipped)"]
    lines.append(f"  {judged} live writes judged over {days} days ({skipped} skipped): "
                 f"{drops} dropouts, {rdrops}/{renewals} among renewals")
    # The verdict is the cost or the rate, not the bare count: a dip seen in one 15 s
    # sample now and then is real but costs cents, and an alarm on any non-zero count once
    # told the user to take a working follower out of service.
    raise_alarm, why = slotcost.alarm(judged, drops, _rows)
    if raise_alarm:
        verdict = (f"A TIMER WRITE IS COSTING OUTPUT: {why}. Pull --follow back to "
                   f"shadow and re-measure.")
    elif drops:
        verdict = f"the dips cost {why}, under every limit; no action needed"
    else:
        verdict = "no measurable output cost; the lever is still free"
    lines.append("  -> " + verdict)
    if judged < 20:
        lines.append(f"  (n={judged} is still small -- treat as settled above ~20)")
    return lines


def _hvac_cost_section(con, tariff) -> list:
    lines = ["", "== HVAC cost (empirical, last 24h) =="]
    if not (_db.has_table(con, "hvac") and _db.has_table(con, "samples")):
        return lines + ["  hvac/samples tables not both present yet"]
    since = int(time.time()) - 86400
    deltas = hvac_cost.load_deltas(con, since)
    cost = hvac_cost.estimate_cost(con, tariff, since)
    lines.append(f"  {cost['total_kwh']} kWh -> ${cost['total_cost']}")
    for label, kwh in cost["kwh_by_label"].items():
        lines.append(f"    {label}: {kwh} kWh -> ${cost['cost_by_label'].get(label, 0.0)}")
    if deltas["off"]["n"] < 20:
        lines.append("  (still low sample count -- rough estimate)")
    return lines


def ev_energy_by_label(con, tariff, since_ts: int, max_gap_s: int = 120,
                       fresh_s: int = 300, now_ts: int | None = None) -> dict:
    """Integrate the charger's logged power over ev_samples since `since_ts` and price it
    at the tariff's import rate at each sample's time. A gap longer than max_gap_s (the
    poller down) contributes nothing rather than bridging the hole. Returns
    {'kwh': total, 'cost': total $, 'by_label': {label: (kwh, cost)}, 'sessions': n,
    'charging_now': bool, 'plugged_now': bool, 'held_ticks': n, 'held_peak_ticks': n,
    'last_ok_ts': ts or None, 'state_age_s': seconds or None, 'fresh': bool}.

    `charging_now`/`plugged_now` are the LAST KNOWN state, which is only "now" when
    `fresh` is true; with no successful row in the window `last_ok_ts` is None and the
    two flags are meaningless -- callers must check before printing a state, or they
    report "unplugged" for a charger that is simply unreachable.

    Continuity is decided by the clock, not by the ok flag. A failed poll is absence of
    evidence, not evidence of a gap: it is skipped, so one dropped poll on a flaky link
    neither zeroes out that minute's energy nor splits one charge into two sessions. A
    real hole (> max_gap_s between SUCCESSFUL rows) still breaks both.
    """
    out = {"kwh": 0.0, "cost": 0.0, "by_label": {}, "sessions": 0, "charging_now": False,
           "plugged_now": False, "held_ticks": 0, "held_peak_ticks": 0,
           "last_ok_ts": None, "state_age_s": None, "fresh": False}
    if not _db.has_table(con, "ev_samples"):
        return out
    rows = con.execute("SELECT ts, ok, charging, plugged, power_w, allow, mode FROM ev_samples "
                       "WHERE ts >= ? ORDER BY ts", (since_ts,)).fetchall()
    prev = None                     # last SUCCESSFUL row, however long ago
    for r in rows:
        if not r["ok"]:
            continue                # a failed poll is not data -- and not a gap either
        contiguous = prev is not None and (r["ts"] - prev["ts"]) <= max_gap_s
        if contiguous and prev["charging"]:
            dt_h = (r["ts"] - prev["ts"]) / 3600.0
            kwh = float(prev["power_w"] or 0.0) * dt_h / 1000.0
            when = _dt.datetime.fromtimestamp(prev["ts"])
            price = tariff.import_price(when) if tariff else 0.0
            w = tariff.window_at(when) if tariff else None
            label = (w.label if w and w.label else ("on-peak" if tariff and tariff.is_peak(when) else "off-peak"))
            k, c = out["by_label"].get(label, (0.0, 0.0))
            out["by_label"][label] = (k + kwh, c + kwh * price)
            out["kwh"] += kwh; out["cost"] += kwh * price
        # A new session is a charging row that either follows a non-charging one, or
        # follows a hole we cannot see across.
        if r["charging"] and not (contiguous and prev["charging"]):
            out["sessions"] += 1
        if r["plugged"] and r["allow"] == 0:
            out["held_ticks"] += 1
            if (r["mode"] or "").startswith("PEAK"):
                out["held_peak_ticks"] += 1
        prev = r
    if prev is not None:
        now = int(time.time()) if now_ts is None else now_ts
        out["charging_now"] = bool(prev["charging"]); out["plugged_now"] = bool(prev["plugged"])
        out["last_ok_ts"] = prev["ts"]
        out["state_age_s"] = max(0, now - prev["ts"])
        out["fresh"] = out["state_age_s"] <= fresh_s
    return out


def _age_str(seconds: float) -> str:
    """Compact age for the digest: minutes up to an hour, then hours, then days."""
    m = seconds / 60.0
    if m < 60:
        return f"{m:.0f} min"
    if m < 60 * 48:
        return f"{m / 60.0:.1f} h"
    return f"{m / 1440.0:.1f} days"


def _ev_section(con, tariff) -> list:
    """What the car took in the last 24h, priced at the real TOU rate, plus what the
    (shadow) EV controller would have held. EV energy is ALSO inside the battery logger's
    load_w, so the strategy tournament above already pays for it -- as a fixed load; this
    section is the evidence for making it a shiftable one."""
    lines = ["", "== EV charger (solar_follower.ev, last 24h) =="]
    if not _db.has_table(con, "ev_samples"):
        return lines + ["  no ev_samples yet (pomcube-ev not running?)"]
    now = int(time.time())
    e = ev_energy_by_label(con, tariff, now - 86400, now_ts=now)

    # No successful poll in the window: say so. Reporting "unplugged" here would be a
    # state we never measured -- and it reads as reassurance exactly when the charger is
    # unreachable (its wifi, its power, or the poller). Fall back to the whole table so
    # the line carries how long it has been dark.
    if e["last_ok_ts"] is None:
        row = con.execute("SELECT max(ts) AS mx FROM ev_samples WHERE ok = 1").fetchone()
        if not row or row["mx"] is None:
            lines.append("  NO DATA -- no successful poll ever logged (charger unreachable?)")
        else:
            lines.append(f"  NO DATA in the last 24h -- last successful poll "
                         f"{_age_str(now - row['mx'])} ago (charger offline or poller down)")
        lines.append("  -> charging during this window is UNKNOWN, not zero")
        return lines

    state = "charging" if e["charging_now"] else ("plugged, not charging" if e["plugged_now"] else "unplugged")
    if e["fresh"]:
        lines.append(f"  now: {state}")
    else:
        lines.append(f"  last known: {state} ({_age_str(e['state_age_s'])} ago -- "
                     f"no successful poll since)")
    if e["kwh"] <= 0.0:
        lines.append("  no charging logged in the last 24h")
    else:
        lines.append(f"  {e['kwh']:.2f} kWh in {e['sessions']} session(s) -> ${e['cost']:.2f}")
        for label, (kwh, cost) in sorted(e["by_label"].items(), key=lambda kv: -kv[1][0]):
            lines.append(f"    {label}: {kwh:.2f} kWh -> ${cost:.2f}")
    if e["held_ticks"]:
        lines.append(f"  shadow controller would have held the car {e['held_ticks']} ticks "
                     f"({e['held_peak_ticks']} of them during peak)")
    return lines


def _autotune_section(climate_result: dict, battery_result: dict, con=None,
                      applied: bool = True) -> list:
    lines = ["", "== Auto-tune (climate comfort bands + battery grid-charge timing "
            "only -- SoC floors/ceilings always stay human-gated) =="]
    if not applied:
        lines.append("  --print-only: auto-tune was NOT applied; nothing was written. "
                     "The lines below are what it currently sees.")
    for name, res in (("climate", climate_result), ("battery", battery_result)):
        if res.get("error"):
            lines.append(f"  {name}: AUTO-TUNE FAILED -- {res['error']}")
    if climate_result.get("error"):
        pass
    elif climate_result["changed"]:
        for field, (old, new) in climate_result["changed"].items():
            lines.append(f"  climate.{field}: {old} -> {new} "
                         f"(n={climate_result['learned']['n']} occupied samples)")
    else:
        lines.append("  climate: no change" + ("" if climate_result["learned"]
                     else " (not enough occupied samples yet)"))
    if battery_result.get("error"):
        pass
    elif battery_result["changed"]:
        for field, (old, new) in battery_result["changed"].items():
            ev = battery_result["evidence"]
            lines.append(f"  battery.{field}: {old} -> {new} "
                         f"(planner ${ev['planner_cost']} vs rule ${ev['rule_cost']}, "
                         f"{ev['improvement_frac'] * 100:.1f}% better)")
    elif not applied and battery_result["evidence"]:
        ev = battery_result["evidence"]
        lines.append(f"  battery: {ev['winner']} leads by {ev['improvement_frac'] * 100:.1f}% "
                     f"(planner ${ev['planner_cost']} vs rule ${ev['rule_cost']}); a real "
                     f"run would leave prepeak_topup_enabled at "
                     f"{ev['winner'] == 'planner'}, flipping it if it is not already")
    else:
        lines.append("  battery: no change" + ("" if battery_result["evidence"]
                     else f" ({battery_result.get('reason', 'no evidence yet')})"))
    # Every change in the audit log for the last 48 h, not just this run's diff. A flip
    # made by a run whose digest never arrived (a section raised, the send failed, it was
    # run by hand) was otherwise never reported at all: the next run sees the file
    # already changed and prints "no change".
    if con is not None:
        try:
            recent = _db.recent_autotune(con, int(time.time()) - AUTOTUNE_HISTORY_S)
        except Exception as e:
            recent = None
            lines.append(f"  could not read autotune_log: {type(e).__name__}: {e}")
        if recent is not None:
            hours = AUTOTUNE_HISTORY_S // 3600
            if not recent:
                lines.append(f"  changes in the last {hours} h: none")
            else:
                lines.append(f"  changes in the last {hours} h ({len(recent)}):")
                for r in recent:
                    lines.append(f"    {_dt.datetime.fromtimestamp(r['ts']):%m-%d %H:%M}  "
                                 f"{r['domain']}.{r['field']}: {r['old_value']} -> "
                                 f"{r['new_value']}  ({r['reason']})")
    return lines


def _section(title: str, fn, *args) -> list:
    """Build one section; if it raises, say so IN the digest and carry on.

    One section failing used to take the whole report down with it -- after the
    auto-tunes had already run -- so a policy flip went out with no digest at all."""
    try:
        return fn(*args)
    except Exception as e:
        return ["", f"== {title} ==", f"  SECTION FAILED: {type(e).__name__}: {e}"]


def _run_autotunes(con, climate_policy_path: str, battery_policy_path: str,
                   apply: bool) -> tuple:
    """(climate_result, battery_result). With apply=False nothing is written: the results
    carry what each auto-tune currently sees, with `changed` empty. A failure becomes an
    `error` entry rather than an exception, so the rest of the digest still goes out."""
    try:
        climate = (apply_climate_autotune(con, climate_policy_path) if apply
                   else {"changed": {}, "learned": learn_occupied_targets(con)})
    except Exception as e:
        climate = {"changed": {}, "learned": None, "error": f"{type(e).__name__}: {e}"}
    try:
        battery = (apply_battery_autotune(con, battery_policy_path) if apply
                   else {"changed": {}, **assess_topup_toggle(con)})
    except Exception as e:
        battery = {"changed": {}, "evidence": None, "error": f"{type(e).__name__}: {e}"}
    return climate, battery


def build_report(con, tariff, climate_policy_path: str, battery_policy_path: str,
                 apply_autotune: bool = True) -> str:
    """Run the auto-tunes (unless `apply_autotune` is False), then build the digest.

    `apply_autotune=False` is what --print-only passes: looking at the report must not
    edit policy.json or climate_policy.json."""
    climate_result, battery_result = _run_autotunes(
        con, climate_policy_path, battery_policy_path, apply_autotune)

    lines = [f"Pomcube daily report -- {_dt.datetime.now():%Y-%m-%d %H:%M}", ""]
    lines += _section("System health", _health_section, con)
    lines += watchdog.digest_section(con)            # guards itself
    lines += [""] + _section("Battery, cost attributed per day", _battery_section, con)
    lines += _section("Strategy tournament, CONTINUOUS", _span_section, con, tariff)
    lines += _section("Climate (solar_follower.climate)", _climate_section, con)
    lines += _section("HVAC cost", _hvac_cost_section, con, tariff)
    lines += _section("HVAC pre-positioning", _prepos_section, con)
    lines += _section("Off-peak load following", _follow_section, con)
    lines += _section("Slot-write cost", _slot_write_cost_section, con)
    lines += _section("EV charger", _ev_section, con, tariff)
    lines += _section("Auto-tune", _autotune_section, climate_result, battery_result,
                      con, apply_autotune)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Build + send the daily Pomcube digest")
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--climate-policy", default=os.path.join(repo_root(), "config", "climate_policy.json"))
    ap.add_argument("--battery-policy", default=os.path.join(repo_root(), "config", "policy.json"))
    ap.add_argument("--notify-config", default=os.path.join(repo_root(), "config", "notify.json"))
    ap.add_argument("--print-only", action="store_true",
                    help="don't send, don't apply the auto-tunes; just print")
    args = ap.parse_args()

    con = _db.connect(args.db)
    tariff = load_tariff(args.rate) if os.path.exists(args.rate) else None
    report = build_report(con, tariff, args.climate_policy, args.battery_policy,
                          apply_autotune=not args.print_only)
    print(report)

    if args.print_only:
        return
    cfg = load_notify_config(args.notify_config)
    if not cfg or not cfg.get("ntfy_topic"):
        print("\n[daily] no config/notify.json / ntfy_topic set -- not sending")
        return
    ok = send_ntfy(cfg["ntfy_topic"], report, title="Pomcube daily report",
                   server=cfg.get("ntfy_server", "https://ntfy.sh"))
    print(f"\n[daily] ntfy send {'OK' if ok else 'FAILED'}")


if __name__ == "__main__":
    main()
