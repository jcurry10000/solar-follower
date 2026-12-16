#!/usr/bin/env python3
"""
Day-ahead forecast for the LP's receding-horizon solve.

`planner._lp_span` (the backtest) gets its "future" for free -- it is replaying real
logged history, so dispatch.solve sees the load/solar that actually happened. A LIVE
solve has no such luxury: at tick time the next `horizon_days` haven't happened yet, so
something has to stand in for them. This module builds that stand-in from what's
already logged, reusing the same learned-profile approach `profiles.py` already uses
for the rule engine's solar-forecast signal:

  * load  -- the learned (weekday/weekend, hour) load profile plus a per-hour
             sensitivity to the day's forecast high (profiles.load_profile_temp),
             repeated flat across each hour's 15-min buckets. The temperature term is
             what makes a heat-wave evening forecastable at all: the flat mean misses
             the peak-window deficit by more kWh than the temperature fit does on the
             logged days of one installation.
  * solar -- a learned diurnal SHAPE (this hour's fraction of a typical day's total PV
             energy), scaled to the weather collector's forecast day-total radiation
             via profiles.predict_solar_kwh (the same site-calibrated kWh/MJ ratio the
             rule engine already trusts for its own solar-forecast signal).

This is a real forecast, not a replay, and it will be wrong in ways the backtest never
sees -- an unusually hot/cold day, a load spike, a forecast bust. Live LP performance
should therefore be expected to track BELOW the backtested numbers by some real margin;
the point of running it in SHADOW first is to see how much.
"""
from __future__ import annotations
import datetime as _dt
import os

from solar_follower.adaptive import profiles
from solar_follower.adaptive.dispatch import Step, bucket_start
from solar_follower.common import db as _db


def solar_shape_by_hour(con, as_of_ts: int | None = None) -> dict:
    """{hour: fraction of a typical day's total PV energy produced in that hour}.

    Averaging solar_w over a calendar hour and treating the result as if it held for the
    full hour approximates that hour's share of the day's kWh (avg W x 1h = Wh), so
    normalizing 24 such numbers to sum to 1 gives each hour's fraction of a day's total
    -- exactly what's needed to spread a single forecast day-total back out across
    buckets.

    Each hour's number is the profiles.SOLAR_QUANTILE quantile, across days, of that
    day's mean power in the hour -- not the mean of every sample. Logged PV is curtailed
    once the pack is full, which happens in the afternoon: averaging those samples in
    flattens exactly the hours the pre-peak plan depends on. Curtailment only ever
    lowers a day's value, so the upper quantile reads the shape off the days the array
    ran free (the same argument, and the same quantile, as profiles.solar_kwh_per_mj).

    Only days strictly before the as-of day are read (profiles.solar_fit_cutoff), which
    is never later than `as_of_ts`, so a backtest cannot see its own future. A day the
    logger covered only in part still contributes the hours it did log: an hour's mean
    is valid on its own, unlike a day total.
    """
    by_hour: dict = {}
    sums = profiles._day_hour_sums(con, "solar_w", profiles.solar_fit_cutoff(as_of_ts))
    for (_d, hour, _wk), (total, n) in sorted(sums.items()):
        by_hour.setdefault(hour, []).append(total / n)
    # MEAN across days, deliberately not the upper quantile profiles.predict_solar_kwh uses.
    # An upper quantile of raw hourly watts inflates the late-afternoon share (curtailment
    # caps midday on clear days, never inside the peak window), which over-predicts PV inside the peak and
    # so UNDER-states what the peak needs from the pack: 10.9-11.1 kWh against a true 13.3
    # on synthetic curtailed data, where the mean gave 12.6-12.7. The
    # pre-peak top-up and the follower's reserve are sized from this; low is the costly side.
    hour_w = {h: sum(v) / len(v) for h, v in by_hour.items()}
    total = sum(hour_w.values())
    return {h: (v / total if total else 0.0) for h, v in hour_w.items()}


def day_total_solar_kwh(con, date: _dt.date, today: _dt.date, weather_row,
                        as_of_ts: int | None = None) -> float | None:
    """Forecast PV kWh for `date`, from the weather table's radiation forecast.

    The collector only ever carries two radiation numbers -- today's and tomorrow's --
    so this resolves anything further out to None. That's fine: LP_HORIZON_DAYS is 1.0,
    so a live solve's horizon never reaches past tomorrow.
    """
    if weather_row is None:
        return None
    if date == today:
        mj = _field(weather_row, "today_radiation_mj")
    elif date == today + _dt.timedelta(days=1):
        mj = _field(weather_row, "tomorrow_radiation_mj")
    else:
        return None
    return profiles.predict_solar_kwh(con, mj, as_of_ts)


def _field(row, name):
    """A weather column that may not exist on an older database (or a test fixture
    carrying only the columns its case needs). Missing reads as absent, not as a crash."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def day_tmax_f(date: _dt.date, today: _dt.date, weather_row) -> float | None:
    """Forecast high for `date`, from the same two-day window the collector carries.
    None for anything further out, which zeroes the temperature term rather than
    extrapolating a number nobody forecast."""
    if weather_row is None:
        return None
    if date == today:
        v = _field(weather_row, "today_tmax_f")
    elif date == today + _dt.timedelta(days=1):
        v = _field(weather_row, "tomorrow_tmax_f")
    else:
        return None
    return float(v) if v is not None else None


class ForecastModel:
    """Everything learned from history that a solve needs, fitted once.

    Fitting scans the whole `samples` table, so doing it per solve is the expensive part
    of a forecast-driven backtest (a 13-day replay re-fits ~1250 times) and is pure waste
    on a live controller, which re-fits every 300 s tick against a model that moves by minutes
    per day. Build one and reuse it for as long as the model can be considered current --
    `for_day` records which calendar day it was fitted for, which is the natural refresh
    grain for a daily-mean profile.

    THE WEATHER ROW IS NOT PART OF THAT. It is the one input that moves fast and matters
    immediately: the collector rewrites `today_tmax_f`/`today_radiation_mj` through the
    morning, and the row still current at midnight is the PREVIOUS day's forecast. Caching
    it with the profile once meant a day was planned against a 76.4 F high when the
    morning forecast said 93.5 F -- 17 degrees, about 36 points of pre-peak SoC target at
    the sensitivity measured on one installation. Call `refresh_weather`
    before every solve; it is one indexed row.
    """

    __slots__ = ("base", "slope", "tmax_ref", "sigma", "avg_load_w", "shape", "wx",
                 "kwh_per_mj", "for_day")

    def __init__(self, con, as_of_ts: int | None = None):
        (self.base, self.slope, self.tmax_ref,
         self.sigma) = profiles.load_profile_temp(con, as_of_ts)
        self.avg_load_w = (sum(self.base.values()) / len(self.base)) if self.base else 0.0
        self.shape = solar_shape_by_hour(con, as_of_ts) if self.base else {}
        self.wx = _db.latest(con, "weather", as_of_ts)
        self.kwh_per_mj = (profiles.solar_kwh_per_mj(con, as_of_ts, q=None)
                           if self.base else None)
        self.for_day = _dt.date.fromtimestamp(as_of_ts) if as_of_ts else _dt.date.today()

    def __bool__(self) -> bool:
        return bool(self.base)

    def refresh_weather(self, con, as_of_ts: int | None = None) -> None:
        """Re-read the newest weather row (cheap; see the class docstring)."""
        self.wx = _db.latest(con, "weather", as_of_ts)

    def day_solar_kwh(self, date: _dt.date, today: _dt.date) -> float | None:
        if self.wx is None or self.kwh_per_mj is None:
            return None
        if date == today:
            mj = _field(self.wx, "today_radiation_mj")
        elif date == today + _dt.timedelta(days=1):
            mj = _field(self.wx, "tomorrow_radiation_mj")
        else:
            return None
        return None if mj is None else round(self.kwh_per_mj * mj, 1)


def steps_from_model(model: ForecastModel, now: _dt.datetime, horizon_days: float,
                     bucket_s: int = 900, uplift_z: float = 0.0) -> list[Step]:
    """Spread a fitted ForecastModel across the planning grid. See forecast_steps.

    `uplift_z` biases the load forecast upward by that many residual standard deviations
    -- see Policy.load_forecast_uplift_z for why the mean is the wrong thing to plan
    against on this tariff."""
    if not model:
        return []
    today = now.date()
    start_ts = bucket_start(int(now.timestamp()), bucket_s)   # same alignment dispatch/simulate use
    n = max(1, int(round(horizon_days * 86400 / bucket_s)))
    steps = []
    day_kwh_cache: dict = {}
    for i in range(n):
        when = _dt.datetime.fromtimestamp(start_ts + i * bucket_s)
        d = when.date()
        # The evening load here is mostly air conditioning, so the forecast high is the
        # strongest single predictor of the peak-window deficit every strategy competes over --
        # see profiles.load_profile_temp. With no fit yet (or no forecast high) the slope
        # term is absent and this is exactly the old flat (weekday, hour) mean.
        load_w = profiles.expected_load_w(model.base, model.slope, model.tmax_ref,
                                          when.weekday() < 5, when.hour,
                                          day_tmax_f(d, today, model.wx), model.avg_load_w,
                                          sigma=model.sigma, uplift_z=uplift_z)
        if d not in day_kwh_cache:
            day_kwh_cache[d] = model.day_solar_kwh(d, today)
        day_kwh = day_kwh_cache[d]
        # shape[hour] is that hour's fraction of a typical day's total kWh, so the
        # average power (kW) during this bucket's hour is simply day_kwh * shape[hour]
        # -- flat across that hour's four 15-min buckets, a reasonable day-ahead grain.
        solar_kw = (day_kwh * model.shape.get(when.hour, 0.0)) if day_kwh else 0.0
        steps.append(Step(ts=int(when.timestamp()), dt_h=bucket_s / 3600.0,
                          load_kw=load_w / 1000.0, solar_kw=max(0.0, solar_kw)))
    return steps


# Fitted models for the callers that go through forecast_steps, newest last.
# The controller calls forecast_steps twice per 300 s tick (the shadow LP and the
# follow reserve) and each call used to fit from scratch: four `SELECT *` scans of the
# whole `samples` table, measured at 2.6 s and 413 MB peak for 259,200 rows on a laptop
# (not measured on a single-board computer), inside the loop whose 15 s sub-ticks it then starved. A model
# moves by minutes per day, so one fit per (database, calendar day, as-of) is reused and
# only its weather row is re-read: 0.55 s and 19 MB for the first call, ~0 after.
_MODEL_CACHE: dict = {}
_MODEL_CACHE_MAX = 8        # a backtest walks many as-of instants; keep only the newest


def _db_identity(con) -> tuple | None:
    """(path, inode) of the file `con` is open on, or None for an in-memory/temporary
    database, which has no identity that outlives the connection and is never cached.
    The inode is there so a file deleted and recreated at the same path is a new one."""
    try:
        for _seq, name, file in con.execute("PRAGMA database_list"):
            if name == "main" and file:
                return (file, os.stat(file).st_ino)
    except Exception:
        pass
    return None


def cached_model(con, as_of_ts: int | None = None) -> ForecastModel:
    """A ForecastModel for (this database, this calendar day, this as-of), fitted at most
    once, with its weather row re-read on every call.

    The key carries `as_of_ts` itself, so a backtest asking for a different instant never
    gets a model fitted on other data; live callers pass None and share one model until
    the date changes. An EMPTY model (not enough history yet) is not kept, so a fresh
    deploy starts forecasting as soon as there is something to fit.
    """
    ident = _db_identity(con)
    day = _dt.date.fromtimestamp(as_of_ts) if as_of_ts else _dt.date.today()
    key = (ident, day, as_of_ts)
    model = _MODEL_CACHE.get(key) if ident else None
    if model is not None:
        model.refresh_weather(con, as_of_ts)
        return model
    model = ForecastModel(con, as_of_ts)
    if ident and model:
        _MODEL_CACHE[key] = model
        while len(_MODEL_CACHE) > _MODEL_CACHE_MAX:
            _MODEL_CACHE.pop(next(iter(_MODEL_CACHE)))
    return model


def forecast_steps(con, now: _dt.datetime, horizon_days: float,
                   bucket_s: int = 900, as_of_ts: int | None = None,
                   uplift_z: float = 0.0) -> list[Step]:
    """Build the Step list a live dispatch.solve() call should use, starting at the
    bucket containing `now` and running `horizon_days` forward. Returns [] if there's
    not enough logged history yet to build a load profile (too early after a fresh
    deploy) -- callers should fall back to the rule engine in that case, not solve
    against fabricated numbers.

    `as_of_ts` caps every input -- load profile, solar shape, kWh/MJ ratio, weather row --
    at what was on disk at that instant. Live callers leave it None (everything logged IS
    everything known). A BACKTEST must pass it, or it scores a controller that fitted its
    load profile on the very afternoon it is about to be graded on.

    The fitted model is reused per (database, calendar day, as-of) -- see cached_model --
    and the weather row is re-read every call.
    """
    return steps_from_model(cached_model(con, as_of_ts), now, horizon_days, bucket_s,
                            uplift_z=uplift_z)
