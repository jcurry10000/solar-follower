#!/usr/bin/env python3
"""
Climate policy (occupancy-based setpoint rules) -- deliberately simple defaults;
the actual rule VALUES are expected to be tuned per household, not per code change.

Mirrors solar_follower.adaptive.policy's shape (a flat, JSON-loadable dataclass) so the two
control domains (battery, climate) stay consistent to read/tune.
"""
from __future__ import annotations
import json, os
from dataclasses import dataclass, asdict, field, fields as _dc_fields


@dataclass
class ClimatePolicy:
    hvac_mode: str = "cool"             # "cool" | "heat" | "auto" -- which side(s) we manage

    # --- comfort bands (deg F) ---
    occupied_cool_f: float = 74.0       # target while >=1 room is occupied
    occupied_heat_f: float = 68.0
    unoccupied_cool_f: float = 80.0     # eco setback once NO room anywhere is occupied
    unoccupied_heat_f: float = 62.0
    long_absence_min: float = 120.0     # minutes with zero occupancy before the deeper setback
    deep_setback_cool_f: float = 85.0
    deep_setback_heat_f: float = 55.0

    # --- safety rails (apply even during the deepest eco setback -- pipes/pets/electronics) ---
    safety_floor_f: float = 45.0        # never let the effective heat target go below this
    safety_ceiling_f: float = 90.0      # never let the effective cool target go above this

    # --- room reconciliation ---
    # One system, many rooms -> one setpoint. Cooling uses the WARMEST occupied room (so a hot
    # occupied room doesn't get ignored just because another occupied room is already cool);
    # heating uses the COLDEST occupied room, symmetrically. priority_rooms (sensor `name` or
    # `sensor_id`) are checked FIRST and win outright if occupied, regardless of other rooms --
    # e.g. put the primary bedroom ahead of a guest room so a hot guest room can't overrule it.
    priority_rooms: list = field(default_factory=list)
    occupancy_stale_min: float = 45.0   # ignore a sensor's occupancy if its last update is older
                                         # than this (dead battery / dropped SmartSensor)

    # --- anti-thrash ---
    deadband_f: float = 1.0             # suppress a re-hold unless the new target drifts >= this
    min_hold_interval_min: float = 15.0 # rate-limit: don't re-issue a hold more often than this

    # --- firmware-program coexistence (see ecobee.set_hold docstring) ---
    default_hold_type: str = "nextTransition"   # self-heals to ecobee's own schedule if we die
    human_override_backoff_min: float = 90.0    # stand down this long after a detected manual change

    # --- optional coupling to the site's energy signals (battery/solar), when present ---
    prepeak_precool_enabled: bool = False       # nudge occupied_cool_f down before an expensive peak
    prepeak_precool_delta_f: float = 2.0
    prepeak_precool_lead_min: float = 90.0


def load_policy(path: str | None) -> ClimatePolicy:
    """Load a ClimatePolicy from JSON, overriding only the keys present (same pattern as
    solar_follower.adaptive.policy.load_policy -- unknown keys warn instead of erroring)."""
    pol = ClimatePolicy()
    if not path:
        return pol
    with open(path) as f:
        data = json.load(f)
    known = {f.name for f in _dc_fields(pol)}
    for k, v in data.items():
        if k in known:
            setattr(pol, k, v)
        elif not k.startswith("_"):
            print(f"   [config] ignoring unknown climate policy key {k!r}")
    return pol


def save_policy_default(path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(asdict(ClimatePolicy()), f, indent=2)
