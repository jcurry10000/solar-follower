#!/usr/bin/env python3
"""
Occupancy-based climate decision engine -- pure/offline-testable, same shape as
solar_follower.adaptive.engine's decide(): given sensor readings + a policy (+ optional site
energy signals), return the setpoint hold ecobee.set_hold() should write, or None if
nothing should change right now. No network, no device I/O in this module.

Vendor-neutral on purpose: this module knows nothing about Pomcube, Ecobee's transport,
or any particular solar or battery API. It only consumes:
  - SensorReading list  (normalized in solar_follower.logger.ecobee._sensor_rows() shape)
  - ClimatePolicy        (this site's tunable rules)
  - EnergySignals        (optional; None fields degrade gracefully -- a site can start
                          with everything unset until its energy source is connected)
so the same engine can serve any site; only the adapter feeding it differs.
"""
from __future__ import annotations
from dataclasses import dataclass


@dataclass
class SensorReading:
    sensor_id: str
    name: str
    occupied: "bool | None"     # None = capability absent/unknown, not "unoccupied"
    temp_f: "float | None"
    age_min: float = 0.0        # minutes since this reading was taken (staleness check)


@dataclass
class EnergySignals:
    """Generic bridge to whatever battery/solar system is on site. Every field is
    optional -- a site can pass an all-None instance until its energy source is connected,
    and the engine simply skips any rule that needs it (e.g. pre-cooling)."""
    on_peak: "bool | None" = None
    battery_soc_pct: "float | None" = None
    solar_surplus_w: "float | None" = None
    minutes_to_peak: "float | None" = None


@dataclass
class HoldDecision:
    cool_f: float
    heat_f: float
    hold_type: str
    reason: str


def _usable(readings, policy):
    """Drop sensors with unknown occupancy or a stale last-update."""
    return [r for r in readings if r.occupied is not None and r.age_min <= policy.occupancy_stale_min]


def _reconcile_occupied_temp(occupied, policy, warmest: bool):
    """One number out of many occupied rooms. Priority rooms win outright if occupied
    (checked in listed order); otherwise take the warmest room (cooling) / coldest room
    (heating) among the occupied ones so no occupied room is left uncomfortable."""
    by_name = {r.name: r for r in occupied if r.temp_f is not None}
    for pr in policy.priority_rooms:
        if pr in by_name:
            return by_name[pr].temp_f
    temps = [r.temp_f for r in occupied if r.temp_f is not None]
    if not temps:
        return None
    return max(temps) if warmest else min(temps)


def decide(readings, policy, minutes_since_any_occupied=0.0, energy=None,
           last_decision=None, human_overridden=False) -> "HoldDecision | None":
    """readings: list[SensorReading]. Returns None when no write should happen --
    either nothing changed enough to matter, or a human is presumed to be in control."""
    if human_overridden:
        return None

    usable = _usable(readings, policy)
    occupied = [r for r in usable if r.occupied]

    if occupied:
        cool_f = policy.occupied_cool_f
        heat_f = policy.occupied_heat_f
        reason = "occupied"
        # let a genuinely hot/cold occupied room pull the target toward comfort even
        # inside the "occupied" band, rather than only ever using the flat default
        ref = _reconcile_occupied_temp(occupied, policy, warmest=(policy.hvac_mode != "heat"))
        if ref is not None:
            reason += f" (ref room {ref}F)"
    elif minutes_since_any_occupied >= policy.long_absence_min:
        cool_f, heat_f, reason = policy.deep_setback_cool_f, policy.deep_setback_heat_f, "long absence"
    else:
        cool_f, heat_f, reason = policy.unoccupied_cool_f, policy.unoccupied_heat_f, "away"

    # optional pre-cool ahead of an expensive peak (only fires if the site actually has
    # energy signals wired up -- the rule stays inert until a source exists)
    if (policy.prepeak_precool_enabled and occupied and energy is not None
            and energy.minutes_to_peak is not None
            and 0 <= energy.minutes_to_peak <= policy.prepeak_precool_lead_min):
        cool_f -= policy.prepeak_precool_delta_f
        reason += ", pre-peak precool"

    cool_f = min(cool_f, policy.safety_ceiling_f)
    heat_f = max(heat_f, policy.safety_floor_f)

    if last_decision is not None:
        drift = max(abs(cool_f - last_decision.cool_f), abs(heat_f - last_decision.heat_f))
        if drift < policy.deadband_f:
            return None

    return HoldDecision(cool_f=cool_f, heat_f=heat_f, hold_type=policy.default_hold_type, reason=reason)
