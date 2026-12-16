#!/usr/bin/env python3
"""
Climate comfort-band auto-tune.
Low-stakes, reversible, safe to apply automatically (unlike battery SoC floors, which
stay human-gated per policy): learns what the household ACTUALLY sets while occupied
(the real ground truth for "what does comfortable mean here") from the `hvac` table,
and nudges ClimatePolicy.occupied_cool_f/occupied_heat_f GRADUALLY toward that, clamped
to the existing safety_floor_f/safety_ceiling_f, and logs every change with the
evidence that drove it to `autotune_log` (see solar_follower.common.db).

Gradual, not instantaneous (max_step_f per run): a single anomalous day (someone set
the thermostat unusually for a party, a repair visit, whatever) shouldn't swing the
policy in one jump. It takes several consistent days pulling the same direction to
move the band meaningfully -- the same discipline as solar_follower.adaptive's shadow-first
evidence gate, just applied continuously instead of via a manual go/no-go.
"""
from __future__ import annotations
import json, os, time
from solar_follower.common import db as _db

MIN_SAMPLES = 50            # occupied hvac rows needed before trusting the median
MAX_STEP_F = 1.0            # per invocation (run this at most ~daily)
DEADBAND_F = 0.3            # don't bother logging a change smaller than this
TUNABLE_FIELDS = ("occupied_cool_f", "occupied_heat_f")   # comfort bands ONLY


def _median(xs: list) -> float | None:
    xs = sorted(xs)
    n = len(xs)
    if n == 0:
        return None
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2.0


def learn_occupied_targets(con, min_samples: int = MIN_SAMPLES) -> dict | None:
    """Median actual desired_cool_f/desired_heat_f over every logged hvac row where
    the house was occupied. Returns None if there isn't enough data yet to trust it."""
    rows = con.execute("SELECT desired_cool_f, desired_heat_f FROM hvac "
                       "WHERE ok = 1 AND any_occupied = 1").fetchall()
    if len(rows) < min_samples:
        return None
    cools = [r["desired_cool_f"] for r in rows if r["desired_cool_f"] is not None]
    heats = [r["desired_heat_f"] for r in rows if r["desired_heat_f"] is not None]
    return {"occupied_cool_f": _median(cools), "occupied_heat_f": _median(heats), "n": len(rows)}


def apply_climate_autotune(con, policy_path: str, min_samples: int = MIN_SAMPLES,
                           max_step_f: float = MAX_STEP_F) -> dict:
    """Load the raw policy JSON (preserving any _comment/_note keys -- NOT a round
    trip through the ClimatePolicy dataclass, which would drop them), nudge the
    comfort bands toward the learned target by at most max_step_f, clamp to the
    file's own safety_floor_f/safety_ceiling_f, write back, and log what changed.
    Returns {"changed": {field: (old, new)}, "learned": {...} | None}."""
    learned = learn_occupied_targets(con, min_samples)
    if learned is None:
        return {"changed": {}, "learned": None}

    raw = {}
    if os.path.exists(policy_path):
        with open(policy_path) as f:
            raw = json.load(f)
    safety_floor = raw.get("safety_floor_f", 45.0)
    safety_ceiling = raw.get("safety_ceiling_f", 90.0)

    changed = {}
    for field in TUNABLE_FIELDS:
        target = learned.get(field)
        if target is None:
            continue
        cur = raw.get(field, target)
        step = max(-max_step_f, min(max_step_f, target - cur))
        new = cur + step
        new = max(safety_floor, min(safety_ceiling, new))
        new = round(new, 1)
        if abs(new - cur) >= DEADBAND_F:
            raw[field] = new
            changed[field] = (cur, new)

    if changed:
        ts = int(time.time())
        for field, (old, new) in changed.items():
            _db.record_autotune(con, ts, "climate", field, old, new,
                               reason=f"nudged toward the {learned['n']}-sample median "
                                     f"of actual occupied setpoints",
                               evidence_json=json.dumps(learned))
        os.makedirs(os.path.dirname(os.path.abspath(policy_path)), exist_ok=True)
        tmp = policy_path + ".tmp"       # never rewrite the live policy in place: a crash or power
        with open(tmp, "w") as f:        # cut mid-write would leave the controller a truncated file
            json.dump(raw, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, policy_path)
    return {"changed": changed, "learned": learned}
