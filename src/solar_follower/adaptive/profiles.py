#!/usr/bin/env python3
"""
Learn site patterns from the logged SQLite so the controller can adapt:
  * load profile  — average household load by hour x weekday/weekend
  * solar model   — kWh produced per MJ/m2 of forecast radiation (site-calibrated)
  * hvac state    — recent heating/cooling activity

All pure stdlib; degrade gracefully when a table/column is missing or sparse.
"""
from __future__ import annotations
import datetime as _dt
from solar_follower.common import db as _db


def _local_hour(ts, memo: dict) -> tuple:
    """(date string, hour, is_weekday) of a sample, computed once per quarter hour.

    Every fit below walks the whole `samples` table, and at a 15 s logging cadence that
    is hundreds of thousands of rows whose only per-row cost worth saving is the
    timestamp conversion. Every real UTC offset is a multiple of 15 minutes, so all the
    samples inside one epoch quarter-hour share a local date and hour."""
    k = int(ts) // 900
    v = memo.get(k)
    if v is None:
        when = _dt.datetime.fromtimestamp(k * 900)
        v = memo[k] = (when.strftime("%Y-%m-%d"), when.hour, when.weekday() < 5)
    return v


def _day_hour_sums(con, column: str, before_ts) -> dict:
    """{(date, hour, is_weekday): [sum, count]} of one `samples` column, ts < before_ts.

    Reads two columns and walks the cursor. This used to be `SELECT *` + fetchall via
    db.samples -- every column of every row (the raw status JSON included) held in
    memory at once, four times per fit: 413 MB peak for 259,200 rows on a laptop, and a
    small single-board computer has about 1 GB."""
    if not _db.has_table(con, "samples"):
        return {}
    assert column in ("load_w", "solar_w")
    out: dict = {}
    memo: dict = {}
    for ts, v in con.execute(f"SELECT ts, {column} FROM samples WHERE ok=1 "
                             f"AND {column} IS NOT NULL AND ts < ?", (before_ts,)):
        key = _local_hour(ts, memo)
        e = out.get(key)
        if e is None:
            out[key] = [v, 1]
        else:
            e[0] += v; e[1] += 1
    return out


def _load_base(day_hour: dict) -> dict:
    acc: dict = {}
    cnt: dict = {}
    for (_d, hour, wk), (s, n) in sorted(day_hour.items()):
        key = (wk, hour)
        acc[key] = acc.get(key, 0.0) + s
        cnt[key] = cnt.get(key, 0) + n
    return {k: acc[k] / cnt[k] for k in acc}


def load_profile(con, as_of_ts: int | None = None) -> dict:
    """{(is_weekday, hour): avg_load_w} over all logged samples.

    `as_of_ts` restricts the fit to samples strictly BEFORE that instant, so a backtest
    can reproduce what the controller could actually have learned by then instead of
    fitting on the future it is about to be scored against."""
    return _load_base(_day_hour_sums(con, "load_w", as_of_ts if as_of_ts else 2 ** 31 + 1))


MIN_TEMP_FIT_DAYS = 5       # below this a slope is noise; fall back to the flat mean
MAX_W_PER_F = 400.0         # sanity clamp on the fitted sensitivity (W of load per degF)


def _day_tmax(con, as_of_ts: int | None = None) -> dict:
    """{date: forecast high F} from the weather table, one number per logged day."""
    out: dict = {}
    if not _db.has_table(con, "weather"):
        return out
    # The column arrived with the forecast-high collector; an older database (or a test
    # fixture carrying only the columns its case needs) simply has no temperature signal,
    # and the caller degrades to the flat profile rather than failing.
    cols = {r[1] for r in con.execute("PRAGMA table_info(weather)")}
    if "today_tmax_f" not in cols:
        return out
    for r in con.execute("SELECT ts, today_tmax_f FROM weather WHERE ok=1 "
                         "AND today_tmax_f IS NOT NULL AND ts < ?",
                         (as_of_ts or 2 ** 31,)):
        d = _dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d")
        out[d] = max(out.get(d, 0.0), float(r["today_tmax_f"]))
    return out


def load_profile_temp(con, as_of_ts: int | None = None) -> tuple[dict, dict, float, dict]:
    """Load profile split into a base shape and a per-hour TEMPERATURE sensitivity.

    Returns (base, slope, tmax_ref, sigma) where the expected load is

        load_w(is_weekday, hour, tmax_f) = base[(is_weekday, hour)]
                                         + slope[hour] * (tmax_f - tmax_ref)

    WHY. `load_profile` above is a flat (weekday, hour) mean, and on the installation this was developed on that is a
    poor predictor of the one quantity every strategy is competing over -- the peak
    deficit -- because the evening load is mostly air conditioning. Over one measured block of days
    the peak deficit ranged 1.4-17.2 kWh and correlated 0.82 with the morning
    forecast high, while PV correlated -0.10. Leave-one-out over those days: the flat mean
    misses the peak deficit by 3.57 kWh on average (17 points of SoC), a linear fit on the
    forecast high by 2.41 kWh (11 points) -- about 2.1 points of pre-peak SoC target per
    degree F.

    `sigma[hour]` is the residual spread of that fit -- how far a day's actual mean load
    in that hour typically lands from the prediction. It is not decoration: the cost of
    getting this wrong is ASYMMETRIC (see Policy.load_forecast_uplift_z), so the caller
    needs a spread, not just a centre, to bias the forecast in the cheaper direction.

    The fit is per hour-of-day and deliberately tiny: one slope, ordinary least squares,
    on the days that have both a logged load and a forecast high. Below MIN_TEMP_FIT_DAYS
    days, or where an hour has fewer than two distinct temperatures, the slope is zero and
    this degrades exactly to `load_profile`. Slopes are clamped to +/-MAX_W_PER_F so one
    freak day (a car charging through a heat wave) cannot swing the whole forecast.
    """
    tmax = _day_tmax(con, as_of_ts)
    # ONE scan of the table serves both the flat profile and the per-day means below.
    sums = _day_hour_sums(con, "load_w", as_of_ts if as_of_ts else 2 ** 31 + 1)
    base = _load_base(sums)
    slope: dict = {}
    sigma: dict = {}
    if len(tmax) < MIN_TEMP_FIT_DAYS:
        return base, slope, (sum(tmax.values()) / len(tmax) if tmax else 0.0), sigma

    # mean load per (day, hour), so every day weighs the same regardless of coverage
    day_hour = {(d, hour): s / n for (d, hour, _wk), (s, n) in sums.items()}

    tmax_ref = sum(tmax.values()) / len(tmax)
    for hour in range(24):
        pts = [(tmax[d], w) for (d, h), w in day_hour.items() if h == hour and d in tmax]
        if len(pts) < MIN_TEMP_FIT_DAYS or len({round(t, 1) for t, _ in pts}) < 2:
            continue
        mx = sum(t for t, _ in pts) / len(pts)
        my = sum(w for _, w in pts) / len(pts)
        den = sum((t - mx) ** 2 for t, _ in pts)
        if den <= 0:
            continue
        b = sum((t - mx) * (w - my) for t, w in pts) / den
        b = max(-MAX_W_PER_F, min(MAX_W_PER_F, b))
        slope[hour] = b
        resid = [w - (my + b * (t - mx)) for t, w in pts]
        # population sd of the residuals; n-2 would be the unbiased estimate for a fitted
        # line but with 13 days that correction is larger than the signal it refines.
        sigma[hour] = (sum(e * e for e in resid) / len(resid)) ** 0.5
    return base, slope, tmax_ref, sigma


def expected_load_w(base: dict, slope: dict, tmax_ref: float,
                    is_weekday: bool, hour: int, tmax_f: float | None,
                    fallback_w: float, sigma: dict | None = None,
                    uplift_z: float = 0.0) -> float:
    """Apply a load_profile_temp fit for one bucket. Never returns a negative load.

    `uplift_z` shifts the answer up by that many residual standard deviations, turning a
    central estimate into an upper quantile. See Policy.load_forecast_uplift_z for why
    the right forecast to plan against here is not the mean.
    """
    w = base.get((is_weekday, hour), fallback_w)
    if tmax_f is not None and hour in slope:
        w += slope[hour] * (tmax_f - tmax_ref)
    if uplift_z and sigma:
        w += uplift_z * sigma.get(hour, 0.0)
    return max(0.0, w)


# ---- solar model ---------------------------------------------------------------------
# The share of the daily kWh/MJ ratios (and of each hour's per-day mean power) the solar
# model reads off. See solar_kwh_per_mj for why this is an upper quantile and not a mean.
SOLAR_QUANTILE = 0.8
# A day's `solar_day` counter is only that day's production once the logger has seen it
# AFTER the array stopped producing. 20:00 local is an example choice that suits many
# sites for most of the year; set it later if your array still produces at that hour
# (for example at high latitudes in summer) or earlier if you want settled days sooner.
SOLAR_SETTLED_HOUR = 20


def quantile(values, q: float):
    """Linear-interpolated quantile of a non-empty sequence (q=0.5 is the median)."""
    xs = sorted(values)
    pos = q * (len(xs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def solar_fit_cutoff(as_of_ts: int | None = None) -> int:
    """Local midnight opening the as-of day: the solar model only reads data before it.

    The as-of day itself is always partial -- its counter is still climbing -- and was
    being averaged in as if it were a whole day's production. The cut is never later
    than `as_of_ts`, so a backtest still cannot see its own future."""
    day = _dt.date.fromtimestamp(as_of_ts) if as_of_ts else _dt.date.today()
    return int(_dt.datetime.combine(day, _dt.time()).timestamp())


def solar_day_ratios(con, as_of_ts: int | None = None) -> dict:
    """{date: realized PV kWh per forecast MJ/m2} for each COMPLETE day before the
    as-of day.

    Complete means the day's `solar_day` counter (a within-day cumulative Wh) was logged
    at or after SOLAR_SETTLED_HOUR, so its maximum really is the day's total. A day the
    logger lost before sunset carries a part-day total and is left out rather than read
    as a day of low production."""
    if not (_db.has_table(con, "samples") and _db.has_table(con, "weather")):
        return {}
    cut = solar_fit_cutoff(as_of_ts)
    wh: dict = {}
    settled: set = set()
    memo: dict = {}
    for ts, v in con.execute("SELECT ts, solar_day FROM samples WHERE ok=1 "
                             "AND solar_day IS NOT NULL AND ts < ?", (cut,)):
        d, hour, _wk = _local_hour(ts, memo)
        if v > wh.get(d, 0.0):
            wh[d] = v
        else:
            wh.setdefault(d, 0.0)
        if hour >= SOLAR_SETTLED_HOUR:
            settled.add(d)
    mj: dict = {}
    for ts, v in con.execute("SELECT ts, today_radiation_mj FROM weather WHERE ok=1 "
                             "AND today_radiation_mj IS NOT NULL AND ts < ?", (cut,)):
        d = _local_hour(ts, memo)[0]
        if v and v > mj.get(d, 0.0):
            mj[d] = v
    return {d: (wh[d] / 1000.0) / mj[d] for d in sorted(settled) if mj.get(d, 0.0) > 0}


def solar_kwh_per_mj(con, as_of_ts: int | None = None,
                     q: "float | None" = SOLAR_QUANTILE) -> float | None:
    """Site ratio: PV kWh the array CAN make per MJ/m2 of forecast radiation.

    Uses samples.solar_day (daily Wh) vs weather.today_radiation_mj by date, over
    complete days strictly before the as-of day (see solar_day_ratios).

    It is the SOLAR_QUANTILE quantile of the daily ratios, not their mean. Logged PV is
    not what the array could make: once the pack is full the MPPT backs off and PV tracks
    the house load, so a full-pack day logs a fraction of its real production. That error
    is one-sided -- curtailment can only ever push a day's ratio DOWN -- so the mean of
    all days is biased low (for example, 9.4 kWh forecast for a day that produced 21.5),
    while the uncurtailed days sit at the top of the distribution. An upper quantile
    reads the ratio off those days without needing to know which they are.

    The alternative, dropping every day that reached >= 95% SoC in daylight, was not
    chosen: the pack can fill on most sunny days, so it would leave the
    fit with a handful of cloudy days, or none, and then no estimate at all. The maximum
    is not used either: one day whose radiation forecast came in far too low would set
    the ratio for everything.

    What the choice costs: with no curtailment at all the quantile sits a little above
    the mean, and if fewer than about a fifth of the fitted days ran uncurtailed it is
    still biased low. SOLAR_QUANTILE = 0.8 has NOT been tuned against the site's logged
    data (no copy of the database was at hand when this was written) -- check it there.
    """
    ratios = solar_day_ratios(con, as_of_ts)
    if len(ratios) < 2:
        return None
    if q is None:                       # the plain mean (forecast.ForecastModel asks for it)
        return sum(ratios.values()) / len(ratios)
    return quantile(ratios.values(), q)


def predict_solar_kwh(con, radiation_mj: float | None,
                      as_of_ts: int | None = None) -> float | None:
    r = solar_kwh_per_mj(con, as_of_ts)
    if r is None or radiation_mj is None:
        return None
    return round(r * radiation_mj, 1)


def hvac_recent(con) -> dict:
    """Latest HVAC state (running now?) from the hvac table."""
    row = _db.latest(con, "hvac")
    if not row:
        return {"running": False, "cool": False, "heat": False}
    return {"running": bool(row["cool_on"] or row["heat_on"]),
            "cool": bool(row["cool_on"]), "heat": bool(row["heat_on"])}
