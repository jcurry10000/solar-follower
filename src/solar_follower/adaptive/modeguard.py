#!/usr/bin/env python3
"""
Hold the unit in Self Sufficiency: re-assert it whenever the unit reads back otherwise.

WHY. The unit can be left in Excess Solar To Grid by something other than this software
(the vendor app, a firmware update). In that mode a full pack idles the array while the
grid carries the load, so a unit left there for weeks adds a large amount of grid import
that nobody sees, because modes.py only ever ADVISES. So this guard writes.

WHY ALWAYS SELF SUFFICIENCY, not modes.desired_mode(). desired_mode would use Excess Solar
To Grid while the pack is still charging, to export the spill Self Sufficiency destroys
(about 0.5 kW, measured on one installation). That is worth cents a day at the midday
export credit; the failure it risks is the idle array, which costs far more per day. If dynamic mode control is
ever made live, this guard must follow ITS target instead of fighting it.

GUARDRAILS.
  * Acts only on a real read-back showing another mode. A failed config read never
    produces a write: the only evidence of a flip is the unit saying so.
  * Adds the two fields to the tick's own config write rather than making a second one,
    so the unit's 10-20 s output blip is paid at most once per tick.
  * At most MAX_PER_DAY live attempts per rolling 24 h, acked or not. Something that keeps
    flipping it back is a fight this code should not have with the vendor's software; it stops
    and the watchdog pages instead.
  * Every attempt is a row in mode_guard_log, and the watchdog pages on each one.
  * `--mode-guard off` for a deliberate mode experiment.
"""
from __future__ import annotations
import time

from solar_follower.common import db as _db
from solar_follower.adaptive import modes

MAX_PER_DAY = 4

# A SCHEDULED mode test pauses the guard by writing {"until": <epoch>, "why": ...} here.
# The pause EXPIRES ON ITS OWN: if every later step of a test fails, the guard still
# resumes at `until` and restores Self Sufficiency on its next tick. That is the fail-safe
# that makes an unattended test acceptable.
import json as _json, os as _os
PAUSE_PATH = _os.path.join(_os.path.dirname(_db.DEFAULT_DB), "mode_guard_pause.json")


def paused(now: float | None = None, path: str | None = None) -> dict | None:
    """The active pause, or None. A missing, unreadable or expired file is not a pause.
    path None = PAUSE_PATH as it is NOW, not as it was at import (tests/_isolate.py)."""
    path = PAUSE_PATH if path is None else path
    now = time.time() if now is None else now
    try:
        with open(path) as f:
            p = _json.load(f)
        return p if float(p.get("until", 0)) > now else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


# A FIELD EXPERIMENT run by an external tool writes one non-mode config field the controller
# never touches, so nothing else would ever put it back. The tool records the original here,
# and the always-running controller restores it once `until` has passed -- the same
# fail-safe as the pause above, and it survives a reboot that kills the test's own timers.
FIELD_RESTORE_PATH = _os.path.join(_os.path.dirname(_db.DEFAULT_DB), "field_test_restore.json")
FIELD_RESTORE_MAX_AGE_S = 6 * 3600


def field_restore(unit_cfg: dict | None, now: float | None = None,
                  path: str | None = None) -> tuple[dict, str | None]:
    """({field: original} to add to this tick's write, log line or None).

    The file is {"field", "restore", "until"} for one field or {"fields": {name: original},
    "until"} for several. Acts only when the file is readable, its `until`
    has passed, and the unit's own read-back shows a field somewhere other than the recorded
    original. No read-back, no write.

    path None = FIELD_RESTORE_PATH as it is NOW, not as it was at import.
    """
    now = time.time() if now is None else now
    path = FIELD_RESTORE_PATH if path is None else path
    try:
        with open(path) as f:
            r = _json.load(f)
        until = float(r["until"])
        want = dict(r["fields"]) if "fields" in r else {r["field"]: r["restore"]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}, None
    if now < until or not unit_cfg:
        return {}, None
    if now > until + FIELD_RESTORE_MAX_AGE_S:          # an abandoned file must not police fields forever
        return {}, None
    bad = {}
    for field, orig in want.items():
        if field not in unit_cfg:
            continue
        try:
            if float(unit_cfg[field]) == float(orig):
                continue
        except (TypeError, ValueError):
            pass
        bad[field] = orig
    if not bad:
        return {}, None
    return bad, "field test over, restoring " + ", ".join(f"{k}={v} (reads {unit_cfg[k]})" for k, v in bad.items())


def attempts_last_24h(con, now: float | None = None) -> int:
    now = time.time() if now is None else now
    if not _db.has_table(con, "mode_guard_log"):
        return 0
    return con.execute("SELECT COUNT(*) FROM mode_guard_log WHERE live=1 AND ts>=?",
                       (int(now - 86400),)).fetchone()[0]


def _c(codec):
    from solar_follower.adaptive.engine import DEFAULT_CODEC
    return codec or DEFAULT_CODEC


def plan(con, unit_cfg: dict | None, now: float | None = None,
         codec=None) -> tuple[dict, str | None, str]:
    """(fields to add to this tick's write, log line or None, mode read back).

    `codec` is the device's codec; the fields come back in its own vocabulary."""
    from solar_follower.drivers.base import Setting, WorkMode
    c = _c(codec)
    have = c.work_mode_label(unit_cfg) if unit_cfg else "UNKNOWN"
    if not unit_cfg or c.work_mode(unit_cfg) is WorkMode.SELF_CONSUMPTION:
        return {}, None, have
    if have == "UNKNOWN":
        # Every real combination of the two fields has a name in modes.MODE_NAMES, so
        # UNKNOWN on a non-empty reply means a field is MISSING or unreadable -- a
        # truncated reply, not a mode. That is no evidence of a flip, and this guard
        # writes only on evidence. Say so and leave the unit alone.
        shown = ", ".join(f"{k}={unit_cfg.get(k, 'absent')!r}"
                          for k in c.native_keys(Setting.WORK_MODE))
        return {}, (f"mode not readable from this reply ({shown}) -- no evidence of a "
                    f"flip, not writing"), have
    n = attempts_last_24h(con, now)
    if n >= MAX_PER_DAY:
        return {}, (f"unit reads {have}, but {n} re-asserts in 24 h already -- STOPPED, "
                    f"something keeps changing the mode"), have
    want = c.encode({Setting.WORK_MODE: WorkMode.SELF_CONSUMPTION})
    return (want,
            f"unit reads {have}; {c.work_mode_label(want)} due [{n + 1}/{MAX_PER_DAY} in 24 h]",
            have)


def note_read(con, unit_cfg: dict | None, now: float | None = None, codec=None) -> bool:
    """Put this tick's config read into config_snap when its mode differs from the newest row.

    The watchdog's mode alarm reads config_snap, which the logger fills once an hour. That
    could leave it paging a mode the guard had already undone, and a real flip could take an hour to page. The controller reads the
    config every tick anyway; recording it only on a CHANGE keeps the newest row true to
    within one tick at a few rows a day, not 288. Returns True when a row was written.
    """
    if not unit_cfg:
        return False
    try:
        label = _c(codec).work_mode_label
        have = label(unit_cfg)
        row = (con.execute("SELECT json FROM config_snap WHERE kind='config' "
                           "ORDER BY ts DESC LIMIT 1").fetchone()
               if _db.has_table(con, "config_snap") else None)
        if row is not None:
            try:
                if label(_json.loads(row[0])) == have:
                    return False
            except (TypeError, ValueError):
                pass
        cfg = _db.strip_private(dict(unit_cfg))
        con.execute("CREATE TABLE IF NOT EXISTS config_snap ("
                    "ts INTEGER PRIMARY KEY, kind TEXT, json TEXT)")
        con.execute("INSERT OR REPLACE INTO config_snap (ts, kind, json) VALUES (?,?,?)",
                    (int(time.time() if now is None else now), "config",
                     _json.dumps(cfg, separators=(",", ":"))))
        con.commit()
        return True
    except Exception as e:                  # bookkeeping must never break a live tick
        print(f"   [MODE-GUARD] could not record the read: {type(e).__name__}: {e}", flush=True)
        return False


def record(con, from_mode: str, live: bool, ok: bool | None, reason: str) -> None:
    try:
        _db.ensure_mode_guard_log(con)
        con.execute("INSERT OR REPLACE INTO mode_guard_log (ts, from_mode, live, ok, reason) "
                    "VALUES (?,?,?,?,?)",
                    (int(time.time()), from_mode, int(live),
                     None if not live else int(bool(ok)), reason))
        con.commit()
    except Exception as e:                  # logging must never break a live tick
        print(f"   [MODE-GUARD] could not log: {type(e).__name__}: {e}", flush=True)
