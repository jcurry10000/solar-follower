#!/usr/bin/env python3
"""
Strategy tournament — score every PROPOSED policy against the ACTUAL logged bill.

For a day (or range) of logged load/solar, backtest each strategy, price the
resulting import/export against the Tariff, and report who produces the cheapest
bill. This is the shadow-mode "who wins" evidence gathered before trusting any
strategy with live writes.
"""
from __future__ import annotations
import argparse, datetime as _dt, os
from solar_follower.common.rateplan import load_tariff, Tariff
from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.adaptive.policy import Policy, load_policy
from solar_follower.adaptive import simulate, cost, dispatch, forecast

STRATS = ("self_consumption", "rule", "planner")
# `lp` = the LP dispatcher run as a receding-horizon controller (see _lp_span). Scored
# alongside them when scipy is present; kept out of STRATS so a small machine without the solver
# still produces the other three rather than failing.
LP_STRAT = "lp"
# `lp_fc` = the same receding-horizon controller driven by solar_follower.adaptive.forecast
# instead of by a replay of what actually happened. `lp` is an UPPER BOUND (it sees the
# next 24 h exactly); `lp_fc` is what would really run live. Quoting `lp` alone
# advertises a controller nobody can build, so both are scored and the gap between them
# is the price of forecasting.
LP_FC_STRAT = "lp_fc"
LP_HORIZON_DAYS = 1.0        # MPC look-ahead; 1 day already sees the next peak


def _day_bounds(day: str) -> tuple[int, int]:
    d = _dt.datetime.strptime(day, "%Y-%m-%d")
    return int(d.timestamp()), int((d + _dt.timedelta(days=1)).timestamp())


def span_samples(con, lo: int, hi: int) -> list:
    """Logged samples in the half-open span [lo, hi).

    db.samples is INCLUSIVE at both ends, so a midnight-to-midnight span also returned
    the sample stamped exactly on the closing midnight. That sample belongs to the next
    day: it opened a `by_day` entry there, and the controller recorded it as a
    near-zero-cost strategy_eval row for a day nobody had scored."""
    return [r for r in _db.samples(con, lo, hi) if r["ts"] < hi]


# A day counts as logged when at least this share of its minutes carry a sample. It
# replaces "720 rows", which was half a day at the 60 s cadence it was written for and is
# three hours at the 15 s the logger can now run at.
MIN_DAY_COV_PCT = 50.0


def day_coverage_pct(con, day: str) -> float:
    """Percent of `day`'s minutes that hold at least one successful sample.

    Distinct MINUTES, not rows, so the answer does not depend on the logging cadence
    (15-60 s) or on a burst of retries inside one minute -- the same measure
    day_fidelity uses."""
    lo, hi = _day_bounds(day)
    n = con.execute("SELECT COUNT(DISTINCT CAST(ts AS INTEGER) / 60) FROM samples "
                    "WHERE ok=1 AND ts>=? AND ts<?", (lo, hi)).fetchone()[0]
    return 100.0 * (n or 0) / max(1.0, (hi - lo) / 60.0)


def is_complete_day(con, day: str, min_cov_pct: float = MIN_DAY_COV_PCT) -> bool:
    return day_coverage_pct(con, day) >= min_cov_pct


def last_logged_soc(con, ts_from: int, ts_to: int) -> float | None:
    """The battery's measured SoC at the END of a span -- see first_logged_soc."""
    r = con.execute("SELECT soc_pct FROM samples WHERE ok=1 AND soc_pct IS NOT NULL "
                    "AND ts>=? AND ts<? ORDER BY ts DESC LIMIT 1", (ts_from, ts_to)).fetchone()
    return None if r is None else float(r["soc_pct"])


def _lp_result(rows, tariff, pol, start_soc_pct, calib):
    """Score the LP over a single day -- same receding-horizon execution as _lp_span.
    Returns None when scipy is absent or the solve fails, so the tournament degrades to
    the three heuristics rather than losing the day entirely."""
    r = _lp_span(rows, tariff, pol, start_soc_pct)
    return None if r is None else r[0]


def compare_day(con, tariff: Tariff, pol: Policy, day: str,
                start_soc_pct: float = 50.0, calib: dict | None = None) -> dict:
    """Backtest every strategy on one day; return {strategy: {cost, import, export, ...}}.

    NOTE ON COMPARABILITY: each strategy is scored from the same starting SoC but is free
    to END anywhere, and estimate_bill does not credit charge left in the pack. A strategy
    that carries energy past midnight therefore looks worse than it is -- which is exactly
    what happens to the grid-charging strategies. `end_soc_pct` is recorded for every
    strategy so the consumer can credit the residual (see solar_follower.report.daily); do not
    rank strategies on `cost` alone across a day boundary."""
    lo, hi = _day_bounds(day)
    rows = span_samples(con, lo, hi)
    out = {"day": day, "n_samples": len(rows), "strategies": {}}
    if not rows:
        return out
    runs = {name: simulate.run(rows, tariff, pol, name, start_soc_pct=start_soc_pct)
            for name in STRATS}
    lp = _lp_result(rows, tariff, pol, start_soc_pct, calib)
    if lp is not None:
        runs[LP_STRAT] = lp
    for name, res in runs.items():
        bill = cost.estimate_bill(tariff, res.buckets, calib)
        out["strategies"][name] = {
            "cost": bill["total"], "import_kwh": bill["import_kwh"],
            "export_kwh": bill["export_kwh"], "end_soc_pct": res.end_soc_pct,
            "min_soc_pct": res.min_soc_pct, "hit_floor": res.hit_floor,
        }
    ranked = sorted(out["strategies"].items(), key=lambda kv: kv[1]["cost"])
    out["winner"] = ranked[0][0]
    base = out["strategies"].get("self_consumption", {}).get("cost")
    if base is not None:
        out["savings_vs_self_consumption"] = {
            n: round(base - v["cost"], 2) for n, v in out["strategies"].items()}
    return out


def distinct_days(con, exclude_today=True) -> list[str]:
    if not _db.has_table(con, "samples"):
        return []
    rows = con.execute("SELECT ts FROM samples WHERE ok=1 ORDER BY ts").fetchall()
    days = sorted({_dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d") for r in rows})
    if exclude_today:
        today = _dt.datetime.now().strftime("%Y-%m-%d")
        days = [d for d in days if d < today]
    return days


def first_logged_soc(con, ts_from: int, ts_to: int) -> float | None:
    """The battery's REAL measured SoC at the start of a span.

    The simulation has to begin somewhere, and the only defensible somewhere is what the
    pack actually held -- not an invented number. Everything after this point moves only
    by simulated charge or discharge against logged load and solar."""
    r = con.execute("SELECT soc_pct FROM samples WHERE ok=1 AND soc_pct IS NOT NULL "
                    "AND ts>=? AND ts<? ORDER BY ts LIMIT 1", (ts_from, ts_to)).fetchone()
    return None if r is None else float(r["soc_pct"])


# A day below this much of its peak window logged is not evidence about a
# strategy, it is evidence about the logger. Peak coverage (not whole-day coverage) is
# the gate because the peak window is where every strategy's decisions actually differ.
MIN_PEAK_COV_PCT = 85.0


def day_fidelity(rows) -> dict:
    """{day: {cov_pct, peak_cov_pct, high_fidelity}} — how much of each day was logged.

    Coverage is counted in DISTINCT LOGGED MINUTES, not sample count, so a burst of
    retries inside one minute cannot inflate it. A half-covered day understates every
    strategy's energy and understates them unequally: gaps preferentially eat the hot
    late-afternoon hours where the peak deficit lives, which is precisely the quantity
    the strategies are competing over. On one logged block, coverage ran 57-98% and the
    low-coverage days carried the largest apparent spreads.
    """
    by_day: dict = {}
    for r in rows:
        when = _dt.datetime.fromtimestamp(r["ts"])
        d = when.strftime("%Y-%m-%d")
        e = by_day.setdefault(d, [set(), set()])
        e[0].add(r["ts"] // 60)
        if 17 <= when.hour < 20:
            e[1].add(r["ts"] // 60)
    out = {}
    for d, (mins, pk) in by_day.items():
        cov = 100.0 * len(mins) / 1440.0
        pcov = 100.0 * len(pk) / 180.0
        out[d] = {"cov_pct": round(cov, 1), "peak_cov_pct": round(pcov, 1),
                  "high_fidelity": pcov >= MIN_PEAK_COV_PCT}
    return out


def compare_span(con, tariff: Tariff, pol: Policy, day_from: str, day_to: str,
                 start_soc_pct: float | None = None, calib: dict | None = None,
                 lp_horizon_days: float | None = LP_HORIZON_DAYS,
                 with_forecast_lp: bool = True) -> dict:
    """Score every strategy over a CONTINUOUS span, with the battery carrying over.

    This is the physically correct comparison and `compare_day` is not. Charge in the
    pack is never given back, zeroed or settled at midnight: whatever a strategy does not
    spend on Friday is still there on Saturday. Scoring day-by-day from a fixed starting
    SoC destroys exactly that, and it is not a small effect -- it inverted the
    rule-vs-planner verdict on the logged days, because the grid-charging strategies are
    the ones that end a day holding cheap energy and were charged for the privilege.

    The seams matter as much as the carry-over. Under a tariff whose peak window is priced
    higher on a weekday than at the weekend, Friday evening and Saturday
    evening are different problems, and the right Sunday-night state of charge depends on
    Monday being expensive again. A one-day horizon cannot see any of that. The LP is
    therefore solved across the WHOLE span by default, so it plans through every seam.

    Each strategy runs once, start to finish, and per-day costs are attributed by summing
    the priced trace -- so day-level numbers survive without the state ever resetting.
    """
    lo, _ = _day_bounds(day_from)
    _, hi = _day_bounds(day_to)
    rows = span_samples(con, lo, hi)
    out = {"from": day_from, "to": day_to, "n_samples": len(rows), "strategies": {}}
    if not rows:
        return out
    if start_soc_pct is None:
        start_soc_pct = first_logged_soc(con, lo, hi)
        if start_soc_pct is None:
            return out
    out["start_soc_pct"] = start_soc_pct

    runs = {}
    for name in STRATS:
        tr = []
        runs[name] = (simulate.run(rows, tariff, pol, name,
                                   start_soc_pct=start_soc_pct, trace=tr), tr)
    lp_run = _lp_span(rows, tariff, pol, start_soc_pct, lp_horizon_days or LP_HORIZON_DAYS)
    if lp_run is not None:
        runs[LP_STRAT] = lp_run
    if with_forecast_lp:
        fc_run = _lp_span_forecast(con, rows, tariff, pol, start_soc_pct,
                                   lp_horizon_days or LP_HORIZON_DAYS)
        if fc_run is not None:
            runs[LP_FC_STRAT] = fc_run

    for name, (res, tr) in runs.items():
        cost.price_trace(tr, tariff, calib)
        by_day: dict = {}
        soc_edges: dict = {}          # day -> [SoC entering the day, SoC leaving it]
        # A day's OPENING state is where the previous day left the pack, and the first
        # day's is the measured start -- not the SoC after that day's first interval has
        # already been simulated. Taking the first trace row as the opening edge loses one
        # interval of movement and the per-day credits then fail to sum to the span's.
        prev_soc = float(start_soc_pct)
        for r in tr:
            d = _dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d")
            by_day[d] = by_day.get(d, 0.0) + r["cost"]
            e = soc_edges.get(d)
            if e is None:
                soc_edges[d] = [prev_soc, r["soc_pct"]]
            else:
                e[1] = r["soc_pct"]
            prev_soc = r["soc_pct"]
        out["strategies"][name] = {
            "energy_cost": round(sum(by_day.values()), 3),
            "by_day": {k: round(v, 3) for k, v in sorted(by_day.items())},
            "_soc_edges": soc_edges,
            "_end_soc_pct_exact": prev_soc,
            "end_soc_pct": res.end_soc_pct, "min_soc_pct": res.min_soc_pct,
            "start_soc_pct": start_soc_pct,
        }

    # ---- what a kWh left in the pack is worth ----------------------------------------
    # It is worth what it will SAVE, not what it cost: the charge already sits in the
    # battery, so it comes back out as a kWh that displaces an import. The floor on that
    # is the cheapest import price in the span (it might displace a peak kWh and be worth
    # far more; it can never be worth less than the cheapest thing it could displace).
    #
    # An earlier version divided by charge_derate, i.e. it also refunded the round-trip
    # losses paid to put the energy there. That is not a small distinction: it made the
    # credit exactly equal to the cost of buying a stored kWh at the cheapest off-peak
    # price, so hoarding was FREE and the tournament was structurally blind to
    # over-buying. Dropping the derate divisor prices exactly the round-trip loss and no
    # more.
    lows = [tariff.import_price(_dt.datetime.fromtimestamp(r["ts"])) for r in rows[::60]]
    v_res = (min(lows) if lows else 0.0) * (1 + tariff.tax_frac)
    out["residual_value_per_kwh"] = round(v_res, 4)
    cap = pol.battery_capacity_kwh
    for name, v in out["strategies"].items():
        # from the trace's own end state, so the per-day credits below partition this
        # exactly rather than differing by SimResult's 0.1-point rounding
        d_kwh = (v.pop("_end_soc_pct_exact") - start_soc_pct) / 100.0 * cap
        v["residual_credit"] = round(d_kwh * v_res, 3)
        v["adjusted_cost"] = round(v["energy_cost"] - v["residual_credit"], 3)
        # Per-day adjusted cost: the same credit, attributed to the day that moved the
        # SoC. Without this a day-level table punishes whichever strategy happens to end
        # the day holding cheap energy -- which is the whole point of a TOU battery -- and
        # that is what made the daily "who won" row flip strategy almost at random.
        edges = v.pop("_soc_edges")
        v["by_day_adjusted"] = {
            d: round(c - (edges[d][1] - edges[d][0]) / 100.0 * cap * v_res, 3)
            for d, c in sorted(v["by_day"].items())}
        v["by_day_residual"] = {
            d: round((edges[d][1] - edges[d][0]) / 100.0 * cap * v_res, 3)
            for d in sorted(v["by_day"])}

    # ---- fidelity ---------------------------------------------------------------------
    # A day the logger only half covered understates every strategy's energy, and it
    # understates them unequally (the hot high-deficit hours are exactly the ones a gap
    # tends to eat). Rank on high-fidelity days; keep the rest visible but flagged.
    out["fidelity"] = day_fidelity(rows)

    # ACTUAL: what the system really cost over the span, priced from the logged grid
    # meter rather than simulated at all. None of the four strategies is this -- including
    # `self_consumption`, which is a PROPOSED policy, not a recording. On the
    # live block the two diverge completely in state even while landing near each other in
    # dollars: the real pack never drops below 74% SoC while self_consumption sits on
    # its 15% floor. Without this row every quoted saving is a comparison between two
    # hypotheticals, and cannot answer "what would this save me against what I pay today".
    #
    # It is priced ENERGY-ONLY, exactly as cost.price_trace prices the strategies. It used
    # to come from estimate_bill, which adds the fixed daily charge and subtracts the flat
    # monthly credit -- so a full bill was being compared against energy-only simulations
    # and every "saves $X vs actual" was overstated by that difference. Those two lines are identical under every strategy and are reported
    # separately as `fixed_charges` rather than folded into one side of the comparison.
    #
    # It also gets the SAME residual credit as the strategies, from the pack's first and
    # last logged SoC. Every strategy is credited for charge it leaves in the pack; the
    # meter was not, so on any span where the real pack ended fuller than it began, the
    # energy the unit bought to get there was billed to ACTUAL and credited to nobody --
    # and every strategy "saved" that much extra. `cost` is the credited figure, so every
    # reader comparing it with a strategy's adjusted_cost compares like with like;
    # `energy_cost` is the uncredited meter cost.
    try:
        ab = cost.buckets_from_samples(_db.db_path(con),
                                       tariff, lo, hi)
        a_energy = cost.energy_only(tariff, ab, calib)
        a_start = first_logged_soc(con, lo, hi)
        a_end = last_logged_soc(con, lo, hi)
        a_credit = ((a_end - a_start) / 100.0 * cap * v_res
                    if a_start is not None and a_end is not None else 0.0)
        out["actual"] = {"cost": round(a_energy - a_credit, 3),
                         "energy_cost": round(a_energy, 3),
                         "residual_credit": round(a_credit, 3),
                         "adjusted_cost": round(a_energy - a_credit, 3),
                         "import_kwh": round(sum(ab.import_kwh.values()), 1),
                         "export_kwh": round(sum(ab.export_kwh.values()), 1),
                         "measured_start_soc_pct": a_start,
                         "measured_end_soc_pct": a_end}
        out["fixed_charges"] = round(
            (ab.days * tariff.fixed_daily - tariff.monthly_credit * (ab.days / 30.0))
            * (1 + tariff.tax_frac), 2)
    except Exception:
        out["actual"] = None

    # Savings are quoted against the ACTUAL measured bill, because that is the only real
    # reference: it is what the meter recorded with the stock unit running the pack. Then
    # "saves 19%" means "19% less than you are paying today" instead of "19% less than a
    # different hypothetical". self_consumption is reported as one more candidate policy,
    # never as the yardstick.
    if out.get("actual"):
        a = out["actual"]["cost"]
        out["saves_vs_actual"] = {
            n: round(a - v["adjusted_cost"], 3) for n, v in out["strategies"].items()}
        out["saves_pct"] = {
            n: round(100.0 * (a - v["adjusted_cost"]) / a, 2)
            for n, v in out["strategies"].items()} if a else {}
    if out["strategies"]:
        out["winner"] = min(out["strategies"],
                            key=lambda k: out["strategies"][k]["adjusted_cost"])
    return out


def _lp_span_forecast(con, rows, tariff, pol, start_soc_pct,
                      horizon_days=LP_HORIZON_DAYS, bucket_s=dispatch.DEFAULT_BUCKET_S):
    """The LP scored the way it would actually run: forecast in, no peeking.

    `_lp_span` below re-solves from real logged load and solar, so it knows the next 24
    hours exactly. That is a legitimate upper bound and an illegitimate advertisement.
    This one drives the identical loop from `forecast.forecast_steps`, capped by
    `as_of_ts` at everything on disk at that moment -- the learned load profile, its
    temperature slope, the solar shape, the kWh/MJ ratio and the weather row. Execution,
    intent classification, floors and pricing are shared with `_lp_span`, so the only
    difference between the two numbers is forecast error.

    The learned model is rebuilt once per calendar day rather than once per bucket. That
    matches how the model actually moves (a day of new samples barely shifts an hourly
    mean) and keeps a 13-day backtest to seconds instead of minutes on a small single-board computer.

    Returns None when scipy is missing or there is not yet enough history to forecast
    from, so the tournament degrades to the other strategies rather than losing the span.
    """
    if not dispatch.HAVE_SOLVER:
        return None
    try:
        by_bucket: dict = {}
        for r in rows:
            by_bucket.setdefault(dispatch.bucket_start(r["ts"], bucket_s), []).append(r)
        if not by_bucket:
            return None
        cap = pol.battery_capacity_kwh
        soc = float(start_soc_pct); min_soc = soc; trace: list = []
        merged = simulate.Buckets(); hit_floor = False; prev_ts = None
        n_solved = 0
        model = None
        for k in sorted(by_bucket):
            when = _dt.datetime.fromtimestamp(k)
            # Refit once per calendar day: an hourly-mean profile moves by minutes over a
            # day, and refitting per bucket turns a 13-day replay from seconds into
            # minutes. `as_of_ts` still caps the fit at the day's start, so nothing the
            # controller could not have known that morning leaks into its decisions.
            if model is None or model.for_day != when.date():
                model = forecast.ForecastModel(
                    con, as_of_ts=int(_dt.datetime.combine(
                        when.date(), _dt.time()).timestamp()))
            # ...but the weather forecast is re-read every bucket, exactly as the live
            # tick does. It is the one input that moves within the day, and freezing it
            # at midnight plans today against yesterday's forecast.
            model.refresh_weather(con, as_of_ts=k)
            steps = forecast.steps_from_model(
                model, when, horizon_days, bucket_s,
                uplift_z=getattr(pol, "load_forecast_uplift_z", 0.0))
            sched: dict = {}
            if steps:
                plan = dispatch.solve(steps, tariff, pol, soc0_kwh=soc / 100.0 * cap)
                if plan.status == "optimal":
                    st0 = steps[0]
                    sched = {k: (plan.charge_kw[0] * 1000.0, plan.discharge_kw[0] * 1000.0,
                                 max(0.0, st0.solar_kw - st0.load_kw) * 1000.0)}
                    n_solved += 1
            # An empty schedule is HOLD-and-soak-PV, which is what lp_live returns when it
            # cannot solve -- the controller falls back to the rule engine there, so this
            # is if anything pessimistic about the forecast path.
            tr: list = []
            res = simulate.run(by_bucket[k], tariff, pol,
                               simulate.intent_strategy(sched, bucket_s),
                               start_soc_pct=soc, trace=tr, prev_ts=prev_ts)
            soc = res.end_soc_kwh / cap * 100.0
            prev_ts = res.last_ts if res.last_ts is not None else prev_ts
            min_soc = min(min_soc, res.min_soc_pct); hit_floor |= res.hit_floor
            trace += tr
            merged.merge(res.buckets)
        if not n_solved:
            return None
        merged.days = (rows[-1]["ts"] - rows[0]["ts"]) / 86400.0
        res = simulate.SimResult(buckets=merged, end_soc_pct=round(soc, 1),
                                 min_soc_pct=round(min_soc, 1), hit_floor=hit_floor)
        return (res, trace)
    except Exception:
        return None


def _lp_span(rows, tariff, pol, start_soc_pct, horizon_days=LP_HORIZON_DAYS,
             bucket_s=dispatch.DEFAULT_BUCKET_S, terminal_value=None):
    """The LP as a CONTROLLER, not a schedule: receding-horizon (MPC), executed by intent.

    At every 15-minute bucket the LP is re-solved from the pack's REAL (simulated) state
    of charge over the next `horizon_days`, and only the first bucket's decision is
    executed -- closed-loop through simulate.intent_strategy -- before the next re-solve.
    This is exactly how the LP would run live (one small solve every 15 min),
    so what is scored here is what would ship.

    It replaces a one-shot solve of the whole span whose schedule was then replayed
    open-loop. That version could not lose on paper (its objective beat every heuristic)
    and could not win in the tournament, because a power trajectory sized to 15-minute
    mean load cannot be tracked minute by minute; the LP was being scored on its tracking
    error, not its decisions. Re-solving from the true state also removes the horizon
    question entirely: 1-day and 2-day look-aheads land within a few cents on the logged block.

    Cost is ~10 ms per solve on a laptop, a few minutes for a 10-day block on a Raspberry Pi 3B+,
    which is why the controller only re-scores once a day.
    """
    if not dispatch.HAVE_SOLVER:
        return None
    try:
        steps = dispatch.steps_from_samples(rows, bucket_s)
        if not steps:
            return None
        H = max(1, int(round(horizon_days * 86400 / bucket_s)))
        idx = {s.ts: i for i, s in enumerate(steps)}
        by_bucket: dict = {}
        for r in rows:
            by_bucket.setdefault(dispatch.bucket_start(r["ts"], bucket_s), []).append(r)
        cap = pol.battery_capacity_kwh
        soc = float(start_soc_pct); min_soc = soc; trace: list = []
        merged = simulate.Buckets(); hit_floor = False
        prev_ts = None
        for k in sorted(by_bucket):
            i = idx.get(k)
            if i is None:                       # bucket had no usable load/solar rows
                continue
            plan = dispatch.solve(steps[i:i + H], tariff, pol, soc0_kwh=soc / 100.0 * cap,
                                  terminal_value=terminal_value)
            st0 = steps[i]
            sched = ({k: (plan.charge_kw[0] * 1000.0, plan.discharge_kw[0] * 1000.0,
                          max(0.0, st0.solar_kw - st0.load_kw) * 1000.0)}
                     if plan.status == "optimal" else {})
            tr: list = []
            # prev_ts carries the interval width across the bucket seam. Without it every
            # logger gap straddling a boundary was priced as 60 s FOR THE LP ONLY, hiding
            # 6.5% of the net load from it -- see simulate.run's `prev_ts` note.
            res = simulate.run(by_bucket[k], tariff, pol,
                               simulate.intent_strategy(sched, bucket_s),
                               start_soc_pct=soc, trace=tr, prev_ts=prev_ts)
            # carry the pack forward at full precision (not the 0.1% SimResult rounding),
            # so ~1000 hand-offs don't random-walk the SoC
            soc = res.end_soc_kwh / cap * 100.0
            prev_ts = res.last_ts if res.last_ts is not None else prev_ts
            min_soc = min(min_soc, res.min_soc_pct); hit_floor |= res.hit_floor
            trace += tr
            merged.merge(res.buckets)
        merged.days = (rows[-1]["ts"] - rows[0]["ts"]) / 86400.0
        res = simulate.SimResult(buckets=merged, end_soc_pct=round(soc, 1),
                                 min_soc_pct=round(min_soc, 1), hit_floor=hit_floor)
        return (res, trace)
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description="Backtest strategies on logged data (who wins)")
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--policy", default=os.path.join(repo_root(), "config", "policy.json"))
    ap.add_argument("--day", help="YYYY-MM-DD (default: all complete logged days)")
    args = ap.parse_args()
    con = _db.connect(args.db)
    tariff = load_tariff(args.rate)
    pol = load_policy(args.policy)
    calib = cost.load_calib()
    days = [args.day] if args.day else distinct_days(con)
    if not days:
        print("no complete logged days yet"); return
    totals = {s: 0.0 for s in STRATS}
    for d in days:
        r = compare_day(con, tariff, pol, d, calib=calib)
        if not r["strategies"]:
            continue
        s = r["strategies"]
        print(f"{d}: " + " | ".join(f"{n}=${s[n]['cost']:.2f}" for n in STRATS) +
              f"  winner={r['winner']}")
        for n in STRATS:
            totals[n] += s[n]["cost"]
    print("\nTOTALS over", len([d for d in days]), "days:",
          " | ".join(f"{n}=${totals[n]:.2f}" for n in STRATS))
    if totals.get("self_consumption"):
        print(f"rule saves ${totals['self_consumption']-totals['rule']:.2f}, planner saves "
              f"${totals['self_consumption']-totals['planner']:.2f} vs self-consumption "
              f"(a candidate policy, NOT the baseline -- use compare_span for vs-ACTUAL)")


if __name__ == "__main__":
    main()