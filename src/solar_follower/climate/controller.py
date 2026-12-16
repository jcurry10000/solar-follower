#!/usr/bin/env python3
"""
Occupancy climate shadow controller -- the climate-side counterpart to
solar_follower.adaptive.controller, same shape and same discipline. Every tick: read the
latest per-sensor occupancy/temp from the shared DB (written by solar_follower.logger.ecobee),
run solar_follower.climate.engine.decide(), and log what it WOULD set next to what the
thermostat is ACTUALLY set to right now. SHADOW by default -- never writes to the
thermostat. --live wires to ecobee.set_hold()/resume_program(), gated behind the same
"explicit per-action approval" policy this project already holds for battery writes;
do not enable it without that conversation happening first.

Also folds in the battery/tariff side as EnergySignals (on_peak, minutes_to_peak,
battery_soc_pct, solar_surplus_w) from the shared `samples` table + config/rateplan.json,
so the optional pre-cool rule has real signals to act on -- completing the two-way
coupling: solar_follower.adaptive.signals already feeds HVAC state INTO the battery engine,
this feeds battery/tariff state INTO the climate engine.

IMPORTANT LIMITATION -- read before trusting this like strategy_eval:
Unlike the battery side (solar_follower.adaptive's strategy_eval, which can re-dispatch the
battery against LOGGED, mostly-exogenous load/solar and price the exact counterfactual),
a dollar-true "what would this setpoint have cost" backtest for HVAC needs a thermal/
load-response model (how much would runtime actually change for a given setpoint delta)
that does not exist yet -- that's a real modeling project, not something wirable from
existing pieces. What IS recorded here instead:
  - the DECISION itself next to the ACTUAL setpoint at that moment (climate_eval table)
    so a human can see how often/how much the engine would have diverged
  - occupied_count / on_peak flags per tick, so peak-hour-while-unoccupied overlap (the
    biggest real opportunity, per the discussion this session) is directly queryable
    without needing a cost model
This is evidence for tuning ClimatePolicy and judging "is the occupancy signal any
good", not yet a dollar backtest -- say so plainly if asked "does this save money".
"""
from __future__ import annotations
import argparse, datetime as _dt, os, time

from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.common.rateplan import load_tariff
from solar_follower.climate.policy import ClimatePolicy, load_policy
from solar_follower.climate.engine import SensorReading, EnergySignals, HoldDecision, decide
from solar_follower.common.env import data_path

DEFAULT_DB = _db.DEFAULT_DB


def latest_sensor_readings(con, now_ts: int) -> list:
    """All sensor rows from the most recent poll cycle (one shared ts per cycle --
    see solar_follower.logger.ecobee.log_once). age_min lets the engine ignore a stale batch
    if the ecobee collector has stopped running."""
    row = con.execute("SELECT max(ts) AS mx FROM sensors").fetchone()
    if not row or row["mx"] is None:
        return []
    ts = row["mx"]
    age_min = max(0.0, (now_ts - ts) / 60.0)
    rows = con.execute("SELECT * FROM sensors WHERE ts = ?", (ts,)).fetchall()
    return [SensorReading(sensor_id=r["sensor_id"], name=r["name"],
                          occupied=(bool(r["occupied"]) if r["occupied"] is not None else None),
                          temp_f=r["temp_f"], age_min=age_min) for r in rows]


def minutes_since_any_occupied(con, now_ts: int) -> float:
    """Minutes since ANY sensor last showed occupied=1. No such row ever logged ->
    a large sentinel (treated as a long absence -- reasonable default; there is no
    real consequence to this in shadow mode)."""
    row = con.execute("SELECT max(ts) AS mx FROM sensors WHERE occupied = 1").fetchone()
    if not row or row["mx"] is None:
        return 1e6
    return max(0.0, (now_ts - row["mx"]) / 60.0)


def latest_actual_setpoints(con) -> dict:
    row = _db.latest(con, "hvac")
    if not row:
        return {}
    return {"desired_heat_f": row["desired_heat_f"], "desired_cool_f": row["desired_cool_f"],
            "hvac_mode": row["hvac_mode"], "indoor_f": row["indoor_f"],
            "any_occupied": row["any_occupied"], "occupied_count": row["occupied_count"]}


def build_energy_signals(con, tariff, now: _dt.datetime) -> EnergySignals:
    """Best-effort bridge to the battery/tariff side; every field degrades to None
    if the data isn't available (e.g. no rateplan.json, or the logger hasn't run) --
    the engine already treats a None EnergySignals field as "skip that rule"."""
    on_peak = minutes_to_peak = soc = surplus = None
    if tariff is not None:
        on_peak = tariff.is_peak(now)
        nxt = tariff.to_rateplan(now).next_peak_start(now)
        if nxt is not None:
            minutes_to_peak = max(0.0, (nxt - now).total_seconds() / 60.0)
    srow = _db.latest(con, "samples")
    if srow is not None:
        soc = srow["soc_pct"]
        if srow["solar_w"] is not None and srow["load_w"] is not None:
            surplus = srow["solar_w"] - srow["load_w"]
    return EnergySignals(on_peak=on_peak, battery_soc_pct=soc,
                         solar_surplus_w=surplus, minutes_to_peak=minutes_to_peak)


def ensure_climate_eval(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS climate_eval (
        ts INTEGER PRIMARY KEY, cool_f REAL, heat_f REAL, reason TEXT,
        actual_cool_f REAL, actual_heat_f REAL, indoor_f REAL,
        occupied_count INTEGER, on_peak INTEGER, wrote INTEGER)""")
    con.commit()


def record_decision(con, ts: int, decision, actual: dict, on_peak, wrote: bool) -> None:
    ensure_climate_eval(con)
    con.execute("INSERT OR REPLACE INTO climate_eval (ts, cool_f, heat_f, reason, "
               "actual_cool_f, actual_heat_f, indoor_f, occupied_count, on_peak, wrote) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)",
               (ts, decision.cool_f if decision else None, decision.heat_f if decision else None,
                decision.reason if decision else "no change", actual.get("desired_cool_f"),
                actual.get("desired_heat_f"), actual.get("indoor_f"),
                actual.get("occupied_count"), int(bool(on_peak)) if on_peak is not None else None,
                int(wrote)))
    con.commit()


def tick(con, policy: ClimatePolicy, tariff, live: bool, ecobee_token: str | None,
        last_decision) -> "HoldDecision | None":
    now = _dt.datetime.now()
    now_ts = int(time.time())
    readings = latest_sensor_readings(con, now_ts)
    mins_away = minutes_since_any_occupied(con, now_ts)
    energy = build_energy_signals(con, tariff, now)
    actual = latest_actual_setpoints(con)

    decision = decide(readings, policy, mins_away, energy, last_decision,
                      human_overridden=False) if readings else None

    wrote = False
    if live and decision is not None:
        from solar_follower.common.ratelimit import RateLimitExceeded
        from solar_follower.logger import ecobee as _ecobee
        try:
            tok = _ecobee._access_token(ecobee_token)
            _ecobee.set_hold(tok, decision.cool_f, decision.heat_f,
                             hold_type=policy.default_hold_type)
            wrote = True
        except RateLimitExceeded as e:
            print(f"   [rate-limit] skipped write: {e}", flush=True)

    occ = ", ".join(f"{r.name}={'occ' if r.occupied else 'empty'}" for r in readings
                    if r.occupied is not None) or "no sensor data"
    if decision:
        print(f"{now:%m-%d %H:%M} {'LIVE' if wrote else '[SHADOW]'} would set "
             f"cool={decision.cool_f} heat={decision.heat_f} ({decision.reason}) "
             f"| actual cool={actual.get('desired_cool_f')} heat={actual.get('desired_heat_f')} "
             f"| {occ}", flush=True)
    else:
        print(f"{now:%m-%d %H:%M} no change | actual cool={actual.get('desired_cool_f')} "
             f"heat={actual.get('desired_heat_f')} | {occ}", flush=True)

    record_decision(con, now_ts, decision, actual, energy.on_peak, wrote)
    return decision if decision is not None else last_decision


def safe_tick(con, policy: ClimatePolicy, tariff, live: bool, ecobee_token: str | None,
              last_decision, _tick=None) -> "HoldDecision | None":
    """One loop iteration that cannot take the process down: any error in tick() (sqlite
    'database is locked' while the loggers write, a network error in --live) is printed and
    the PREVIOUS decision is kept, so the hysteresis that depends on it survives the bad tick."""
    try:
        return (_tick or tick)(con, policy, tariff, live, ecobee_token, last_decision)
    except Exception as e:
        print(f"   [tick error] {type(e).__name__}: {e}", flush=True)
        try:
            con.rollback()               # do not carry a half-open transaction into the next tick
        except Exception:
            pass
        return last_decision


def main():
    ap = argparse.ArgumentParser(description="Occupancy climate controller (shadow/live)")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--climate-policy", default=os.path.join(repo_root(), "config", "climate_policy.json"))
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--ecobee-token", default=data_path("ecobee_token.json"))
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--live", action="store_true",
                    help="write real holds to ecobee (default: shadow, no writes -- "
                         "do not enable without an explicit go-ahead)")
    args = ap.parse_args()

    policy = load_policy(args.climate_policy if os.path.exists(args.climate_policy) else None)
    tariff = load_tariff(args.rate) if os.path.exists(args.rate) else None
    con = _db.connect(args.db)
    mode = "LIVE (writes real holds)" if args.live else "SHADOW (no writes)"
    print(f"climate controller up: {mode} occupied_cool={policy.occupied_cool_f} "
         f"unoccupied_cool={policy.unoccupied_cool_f}", flush=True)

    last_decision = None
    if args.once:                        # a one-shot still fails loudly
        tick(con, policy, tariff, args.live, args.ecobee_token, last_decision)
        return
    while True:
        last_decision = safe_tick(con, policy, tariff, args.live, args.ecobee_token, last_decision)
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    main()
