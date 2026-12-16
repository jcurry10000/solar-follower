#!/usr/bin/env python3
"""
Build ExternalSignals for the rule engine from the logged data + live weather/HVAC.

This finally wires the engine's stubbed `ExternalSignals()` to real inputs:
  * hvac_running / hvac_expected_soon — from the ecobee `hvac` table + a hot-day forecast
  * solar_forecast_kwh_today          — from tomorrow's radiation via the site solar model
"""
from __future__ import annotations
import datetime as _dt
from solar_follower.adaptive.engine import ExternalSignals
from solar_follower.adaptive import profiles
from solar_follower.common import db as _db

HOT_DAY_TMAX_F = 90.0    # above this, expect heavy afternoon HVAC load into the peak
WX_MAX_AGE_S = 3 * 3600  # the collector polls every 15 min; older than this it is down
HVAC_MAX_AGE_S = 20 * 60 # the ecobee collector polls every 5 min
EV_MAX_AGE_S = 300       # ev_samples older than this are not "now"


def ev_charging_w(con, now: _dt.datetime | None = None) -> float:
    """Live EV charger draw (W) from solar_follower.ev's ev_samples, 0 when absent/stale/off."""
    row = _db.latest(con, "ev_samples")
    if row is None:
        return 0.0
    ts = (now or _dt.datetime.now()).timestamp()
    if ts - row["ts"] > EV_MAX_AGE_S or not row["charging"]:
        return 0.0
    return float(row["power_w"] or 0.0)


def build_signals(con, now: _dt.datetime | None = None) -> ExternalSignals:
    now = now or _dt.datetime.now()
    hv = profiles.hvac_recent(con)
    hvr = _db.latest(con, "hvac")
    if hvr is None or not -300 <= now.timestamp() - hvr["ts"] <= HVAC_MAX_AGE_S:
        hv = dict(hv, running=False)    # a dead collector's last row is not "running now"
    wx = _db.latest(con, "weather")
    tmax = wx["today_tmax_f"] if wx else None
    # "Today's high" is only today's if the row was written today, and recently. Without
    # this a collector that died on a hot day armed the hot-day grid charge every day
    # after it (db.latest has no age limit).
    if wx is not None and tmax is not None:
        age = now.timestamp() - wx["ts"]
        same_day = _dt.datetime.fromtimestamp(wx["ts"]).date() == now.date()
        if not same_day or age > WX_MAX_AGE_S or age < -300:
            tmax = None
    tomorrow_rad = wx["tomorrow_radiation_mj"] if wx else None
    hot = bool(tmax and tmax >= HOT_DAY_TMAX_F)
    # expect HVAC into the peak if it's hot today and we're within a few hours of the peak start
    approaching_peak = 14 <= now.hour < 17
    return ExternalSignals(
        hvac_running=hv["running"],
        hvac_expected_soon=hv["running"] or (hot and approaching_peak),
        solar_forecast_kwh_today=profiles.predict_solar_kwh(con, tomorrow_rad),
        ev_charging_w=ev_charging_w(con, now),
        tmax_f_today=float(tmax) if tmax is not None else None,
    )
