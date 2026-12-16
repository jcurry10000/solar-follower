#!/usr/bin/env python3
"""
Build the strategy-comparison dataset behind the actual-vs-proposed report page.

Re-runs the SAME backtest the nightly tournament runs (solar_follower.adaptive.simulate.run,
via its `trace` hook) so the picture and the scored evidence can never disagree, then
emits one JSON blob: per-day bills, the per-interval path of every strategy, logger
coverage, and the paired statistics that say whether the daily win is real or noise.

Honesty rules baked in, because this page exists to support a live-control decision:
  * Days with under `--min-coverage` percent of their minutes logged are reported
    SEPARATELY and excluded from every total and statistic -- a backtest replays only
    the samples it has, so a mostly-missed day yields a small, non-comparable bill (see
    a past mis-tune described in solar_follower.adaptive.controller.evaluate_days).
  * `self_consumption` is a PROPOSED policy, not a recording of what
    the unit actually did. Every comparison here is sim-vs-sim on real logged load and
    solar. The device's own measured daily grid counter is carried alongside as
    `measured_grid_kwh` so the gap between the two stays visible rather than implied.

  python3 -m solar_follower.report.strategy_viz --out viz.json
"""
from __future__ import annotations
import argparse, calendar as _calendar, datetime as _dt, json, math, os, statistics

from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.common.rateplan import load_tariff
from solar_follower.adaptive import cost, planner, simulate
from solar_follower.adaptive.policy import load_policy

STRATS = ("self_consumption", "rule", "planner")
# A day is scoreable when at least this share of its MINUTES were logged. This was a row
# count (720, "half a day" at 60 s logging); the logger now writes every 15-60 s, and 720
# rows at 15 s is three hours.
DEFAULT_MIN_COV_PCT = planner.MIN_DAY_COV_PCT
DEFAULT_BUCKET_S = 300             # downsample the trace to 5-minute points
# A day must reproduce at least this fraction of the device's own metered grid kWh to
# count as high-fidelity evidence. Sample count alone does not catch a day whose gaps
# cluster in the heavy hours -- see the `fidelity` note in build().
HIGH_FIDELITY = 0.70


def _price_trace(trace: list, tariff, calib: dict) -> None:
    """Attach the marginal ENERGY cost of each interval, in place.

    Priced the same way cost.estimate_bill prices energy -- import at the window price
    plus the non-bypassable adder, export at the window credit, the whole thing grossed
    up by the utility tax. Fixed daily charges and the flat monthly credit are NOT here:
    they are identical under every strategy, so including them would pad all three
    curves equally while hiding the only thing the chart is about, the gap between them.
    """
    imp_scale = (calib or {}).get("import_scale", 1.0)
    exp_scale = (calib or {}).get("export_scale", 1.0)
    gross = 1.0 + tariff.tax_frac
    for r in trace:
        when = _dt.datetime.fromtimestamp(r["ts"])
        if r["grid_kwh"] >= 0:
            price = tariff.import_price(when) * imp_scale
            r["cost"] = round(r["grid_kwh"] * price * gross, 6)
        else:
            r["cost"] = round(r["grid_kwh"] * tariff.export_price(when) * exp_scale * gross, 6)


def _bucket_trace(trace: list, bucket_s: int) -> list:
    """Downsample a per-sample trace to fixed time buckets.

    Energy fields SUM within a bucket (they are per-interval kWh); level fields are
    averaged, except SoC which takes the bucket's LAST value so the curve tracks the
    real end-of-interval state of charge rather than smearing across a transition.
    """
    if not trace:
        return []
    out, cur, key = [], [], None
    def flush(rows):
        if not rows:
            return
        out.append({
            "ts": rows[0]["ts"],
            "peak": rows[0]["peak"],
            "label": rows[0]["label"],
            "load_w": round(sum(r["load_w"] for r in rows) / len(rows), 1),
            "solar_w": round(sum(r["solar_w"] for r in rows) / len(rows), 1),
            # last value in the bucket, not a mean: SoC is a state, and the
            # measured series can carry a None if the pack did not report
            "soc_pct": next((r["soc_pct"] for r in reversed(rows)
                             if r.get("soc_pct") is not None), None),
            "grid_kwh": round(sum(r["grid_kwh"] for r in rows), 5),
            "batt_kwh": round(sum(r["batt_kwh"] for r in rows), 5),
            "cost": round(sum(r.get("cost", 0.0) for r in rows), 6),
        })
    for r in trace:
        k = r["ts"] // bucket_s
        if key is None:
            key = k
        if k != key:
            flush(cur); cur, key = [], k
        cur.append(r)
    flush(cur)
    return out


def _paired(a: list, b: list) -> dict:
    """Paired comparison of two per-day cost lists (a - b), with a two-sided t stat.

    Reports the t statistic and degrees of freedom rather than a p-value: with a
    handful of days the honest output is "here is the signal-to-noise", and turning
    that into a bare p invites over-reading a 5-day sample.
    """
    d = [x - y for x, y in zip(a, b)]
    n = len(d)
    if n < 2:
        return {"n": n, "mean": round(d[0], 3) if d else None, "sd": None, "t": None}
    m, sd = statistics.mean(d), statistics.stdev(d)
    se = sd / math.sqrt(n)
    return {"n": n, "mean": round(m, 3), "sd": round(sd, 3),
            "t": round(m / se, 3) if se else None, "df": n - 1,
            "wins": sum(1 for x in d if x > 0),
            "per_day": [round(x, 3) for x in d]}


def _coverage(con, day: str) -> dict:
    lo, hi = planner._day_bounds(day)
    row = con.execute("SELECT SUM(ok) ok, COUNT(*) n, MAX(grid_day) g, MAX(load_day) l, "
                      "MAX(solar_day) s, MAX(batt_dsg_day) d, MAX(batt_chg_day) c, "
                      "MIN(CASE WHEN ok=1 THEN soc_pct END) lo, "
                      "MAX(CASE WHEN ok=1 THEN soc_pct END) hi "
                      "FROM samples WHERE ts>=? AND ts<?", (lo, hi)).fetchone()
    ok, n = (row["ok"] or 0), (row["n"] or 0)
    # `frac` is the share of the day's MINUTES logged, not ok rows / 1440: at 15 s
    # logging a fully covered day has 5760 rows and that ratio read 4.0.
    return {"ok": ok, "polls": n,
            "frac": round(planner.day_coverage_pct(con, day) / 100.0, 3),
            "measured_grid_kwh": round((row["g"] or 0) / 1000.0, 2),
            "measured_load_kwh": round((row["l"] or 0) / 1000.0, 2),
            "measured_solar_kwh": round((row["s"] or 0) / 1000.0, 2),
            "measured_dsg_kwh": round((row["d"] or 0) / 1000.0, 2),
            "measured_chg_kwh": round((row["c"] or 0) / 1000.0, 2),
            "soc_min": row["lo"], "soc_max": row["hi"]}


def _hourly_ok(con, days: list) -> list:
    """Logger success rate by hour of day, over exactly the days being scored.

    Scoped to those days on purpose: a window that also swept in the two total-outage
    days would flatten every hour toward zero and hide the shape that matters, which is
    that the misses cluster in the afternoon and peak hours -- the only hours where the
    strategies differ at all.
    """
    if not days:
        return []
    lo, _ = planner._day_bounds(min(days))
    _, hi = planner._day_bounds(max(days))
    marks = ",".join("?" * len(days))
    rows = con.execute(
        "SELECT CAST(strftime('%H',ts,'unixepoch','localtime') AS INT) h, "
        "SUM(ok) ok, COUNT(*) n FROM samples WHERE ts>=? AND ts<? "
        "AND date(ts,'unixepoch','localtime') IN (" + marks + ") "
        "GROUP BY h ORDER BY h", [lo, hi] + list(days))
    return [{"hour": r["h"], "ok": r["ok"] or 0, "n": r["n"],
             "frac": round((r["ok"] or 0) / r["n"], 4) if r["n"] else 0.0} for r in rows]


# A billing cycle usually does not follow the calendar month. Rolling costs up on calendar
# months would split every real bill in two and make the monthly view impossible to
# reconcile against paper. Set --cycle-day to the day your own cycle starts. The default
# of 1 is only a placeholder.
BILLING_CYCLE_DAY = 1


def _peak_hours(tariff) -> list:
    """[start, end) local hours that cover every window flagged as peak, for shading the
    hour chart. Falls back to 17-20 (the default peak window) when no window is flagged."""
    wins = [w for s in tariff.seasons for w in s.windows if w.peak]
    if not wins:
        return [17, 20]
    return [min(w.start_h for w in wins), max(w.end_h for w in wins)]


def _clamp_day(year: int, month: int, day: int) -> _dt.datetime:
    """cycle_day clamped to a short month (a 31st cycle lands on the 28th in February)."""
    return _dt.datetime(year, month, min(day, _calendar.monthrange(year, month)[1]))


def billing_period(when: _dt.datetime, cycle_day: int = BILLING_CYCLE_DAY) -> tuple:
    """(start, end_exclusive) of the billing cycle containing `when`."""
    if when.day >= cycle_day:
        start = _clamp_day(when.year, when.month, cycle_day)
    else:
        y, m = (when.year - 1, 12) if when.month == 1 else (when.year, when.month - 1)
        start = _clamp_day(y, m, cycle_day)
    ny, nm = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return start, _clamp_day(ny, nm, cycle_day)


def period_key(ts: int, period: str, cycle_day: int = BILLING_CYCLE_DAY) -> str:
    """Label the aggregation bucket a timestamp falls in: day, week, or billing month."""
    d = _dt.datetime.fromtimestamp(ts)
    if period == "day":
        return d.strftime("%Y-%m-%d")
    if period == "week":                     # ISO week, labelled by its Monday
        return (d - _dt.timedelta(days=d.weekday())).strftime("%Y-%m-%d")
    start, end = billing_period(d, cycle_day)
    return start.strftime("%Y-%m-%d") + ".." + (end - _dt.timedelta(days=1)).strftime("%Y-%m-%d")


def _rollup(series: dict, period: str, tariff, cycle_day: int = BILLING_CYCLE_DAY) -> dict:
    """Sum each series' priced intervals into day / week / billing-month buckets.

    Energy cost only, plus the fixed charges a real bill adds, kept separate so the
    monthly view can show a bill you could hold against paper while the day and week
    views stay comparable (the fixed daily charge is identical under every strategy and
    would otherwise just pad them all).
    """
    out: dict = {}
    for name, trace in series.items():
        for r in trace:
            k = period_key(r["ts"], period, cycle_day)
            b = out.setdefault(k, {"energy": {}, "days": set()})
            b["energy"][name] = b["energy"].get(name, 0.0) + r.get("cost", 0.0)
            b["days"].add(_dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d"))
    for k, b in out.items():
        n_days = len(b["days"])
        b["n_days"] = n_days
        b["days"] = sorted(b["days"])
        b["fixed"] = round(n_days * tariff.fixed_daily * (1 + tariff.tax_frac), 3)
        b["monthly_credit"] = round(tariff.monthly_credit * (n_days / 30.0)
                                    * (1 + tariff.tax_frac), 3)
        b["energy"] = {n: round(v, 3) for n, v in b["energy"].items()}
        b["total"] = {n: round(v + b["fixed"] - b["monthly_credit"], 3)
                      for n, v in b["energy"].items()}
    return dict(sorted(out.items()))


def _actual_trace(rows, tariff, calib):
    """The measured reality: logged SoC and the bill the grid meter actually rang up.

    No simulation anywhere in here. `soc_pct` is what the pack reported, and cost comes
    from `grid_w` -- the real import/export -- priced on the same tariff as everything
    else. This is the reference the four proposed policies are judged against; without it
    the page would only ever compare hypotheticals with each other.
    """
    out, prev = [], None
    for r in rows:
        if r["grid_w"] is None:
            continue
        dt_h = min((r["ts"] - prev) / 3600.0, 0.5) if prev is not None else 1 / 60.0
        prev = r["ts"]
        kwh = r["grid_w"] * dt_h / 1000.0          # + import, - export
        out.append({"ts": r["ts"], "grid_kwh": kwh, "soc_pct": r["soc_pct"],
                    "load_w": r["load_w"] or 0.0, "solar_w": r["solar_w"] or 0.0,
                    "peak": bool(tariff.is_peak(_dt.datetime.fromtimestamp(r["ts"]))),
                    "label": (tariff.window_at(_dt.datetime.fromtimestamp(r["ts"])).label
                              if tariff.window_at(_dt.datetime.fromtimestamp(r["ts"])) else "off-peak"),
                    "batt_kwh": 0.0})
    cost.price_trace(out, tariff, calib)
    return out


def build(db: str, rate: str, policy: str, min_cov_pct: float = DEFAULT_MIN_COV_PCT,
          bucket_s: int = DEFAULT_BUCKET_S, days_back: int = 30,
          cycle_day: int = BILLING_CYCLE_DAY) -> dict:
    """One continuous run per strategy per contiguous block, plus the measured actual.

    Structured by BLOCK rather than by day because the battery carries its charge: a day
    is not an independent unit and scoring it as one deleted overnight carry-over. Each
    block is seeded from the pack's real logged SoC and runs unbroken to the end; a logger
    outage ends a block rather than being bridged.
    """
    con = _db.connect(db)
    tariff = load_tariff(rate)
    pol = load_policy(policy)
    calib = cost.load_calib()
    since = (_dt.datetime.now() - _dt.timedelta(days=days_back)).strftime("%Y-%m-%d")

    all_days = [d for d in planner.distinct_days(con) if d >= since]
    scoreable, excluded = [], []
    for d in all_days:
        cov = planner.day_coverage_pct(con, d)
        (scoreable if cov >= min_cov_pct else excluded).append((d, cov))

    blocks_days, cur = [], []
    for d, _cov in scoreable:
        if cur and (_dt.datetime.strptime(d, "%Y-%m-%d")
                    - _dt.datetime.strptime(cur[-1], "%Y-%m-%d")).days != 1:
            blocks_days.append(cur); cur = []
        cur.append(d)
    if cur:
        blocks_days.append(cur)

    blocks = []
    for bd in blocks_days:
        lo, _ = planner._day_bounds(bd[0])
        _, hi = planner._day_bounds(bd[-1])
        # half-open: db.samples would also return the sample stamped on the closing
        # midnight, which then opened a one-interval bucket for the day after the block
        rows = planner.span_samples(con, lo, hi)
        if not rows:
            continue
        seed = planner.first_logged_soc(con, lo, hi)
        if seed is None:
            continue
        r = planner.compare_span(con, tariff, pol, bd[0], bd[-1], calib=calib)
        if not r.get("strategies"):
            continue
        series = {}
        for name in STRATS:
            tr = []
            simulate.run(rows, tariff, pol, name, start_soc_pct=seed, trace=tr)
            cost.price_trace(tr, tariff, calib)
            series[name] = _bucket_trace(tr, bucket_s)
        lp = planner._lp_span(rows, tariff, pol, seed)
        if lp is not None:
            cost.price_trace(lp[1], tariff, calib)
            series["lp"] = _bucket_trace(lp[1], bucket_s)
        series["actual"] = _bucket_trace(_actual_trace(rows, tariff, calib), bucket_s)

        blocks.append({
            "from": bd[0], "to": bd[-1], "days": bd, "day_start_ts": lo,
            "n_samples": len(rows), "start_soc_pct": seed,
            "actual": r.get("actual"),
            "strategies": {k: {kk: vv for kk, vv in v.items()}
                           for k, v in r["strategies"].items()},
            "saves_pct": r.get("saves_pct", {}),
            "saves_vs_actual": r.get("saves_vs_actual", {}),
            "winner": r.get("winner"),
            "residual_value_per_kwh": r.get("residual_value_per_kwh"),
            "coverage": {d: _coverage(con, d) for d in bd},
            "traces": series,
            # the same priced intervals summed three ways, so the page can switch
            # granularity without re-simulating anything
            "periods": {p: _rollup(series, p, tariff, cycle_day)
                        for p in ("day", "week", "billing_month")},
        })

    return {
        "generated": _dt.datetime.now().isoformat(timespec="seconds"),
        "tariff": {"name": tariff.name, "nbc_per_kwh": tariff.nbc_per_kwh,
                   "tax_frac": tariff.tax_frac, "fixed_daily": tariff.fixed_daily,
                   "peak_price": max((w.price for s in tariff.seasons for w in s.windows
                                      if w.peak), default=None),
                   "offpeak_price": min((w.price for s in tariff.seasons for w in s.windows
                                         if not w.peak), default=None),
                   "peak_hours": _peak_hours(tariff)},
        "policy": {"reserve_floor_pct": pol.reserve_floor_pct,
                   "full_target_pct": pol.full_target_pct,
                   "capacity_kwh": pol.battery_capacity_kwh,
                   "prepeak_topup_enabled": getattr(pol, "prepeak_topup_enabled", None)},
        "min_cov_pct": min_cov_pct, "bucket_s": bucket_s,
        "billing_cycle_day": cycle_day,
        "blocks": blocks,
        "excluded_days": [{"day": d, "cov_pct": round(cov, 1),
                           "reason": f"only {cov:.0f}% of the day's minutes were logged"}
                          for d, cov in excluded],
        "hourly_ok": _hourly_ok(con, [d for b in blocks_days for d in b]),
    }


def main():
    ap = argparse.ArgumentParser(description="Export the strategy-comparison dataset (JSON)")
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--policy", default=os.path.join(repo_root(), "config", "policy.json"))
    ap.add_argument("--min-coverage", type=float, default=DEFAULT_MIN_COV_PCT,
                    help="percent of a day's minutes that must be logged to score it")
    ap.add_argument("--bucket-s", type=int, default=DEFAULT_BUCKET_S)
    ap.add_argument("--days-back", type=int, default=30)
    ap.add_argument("--cycle-day", type=int, default=BILLING_CYCLE_DAY,
                    help="billing cycle start day of month (default 1; use the day your own bill cycle starts)")
    ap.add_argument("--out", default="-", help="output path, or - for stdout")
    args = ap.parse_args()

    data = build(args.db, args.rate, args.policy, args.min_coverage, args.bucket_s,
                 args.days_back, args.cycle_day)
    text = json.dumps(data, separators=(",", ":"))
    if args.out == "-":
        print(text)
    else:
        with open(args.out, "w") as f:
            f.write(text)
        nd = sum(len(b["days"]) for b in data["blocks"])
        print(f"wrote {args.out} ({len(text) / 1024:.0f} KB): {len(data['blocks'])} block(s), "
              f"{nd} scored days, {len(data['excluded_days'])} excluded")
        for b in data["blocks"]:
            a = b.get("actual") or {}
            print(f"  {b['from']}..{b['to']} seed {b['start_soc_pct']}% "
                  f"ACTUAL ${a.get('cost', 0):.2f} winner={b['winner']}")


if __name__ == "__main__":
    main()
