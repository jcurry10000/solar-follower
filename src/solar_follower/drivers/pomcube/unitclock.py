"""Keep the unit's clock on local time across the daylight-saving changes.

WHY IT IS NEEDED. The unit keeps its local time as UTC plus its config field `TimeZone`, a
whole number of hours, and it does not apply daylight saving by itself. When the local
clocks change but the unit still holds the old `TimeZone`, its built-in peak window runs
an hour early or late. Observed on one installation: after the clocks went back, the
battery stopped covering the house an hour before the peak ended and the grid carried the
load at the peak price. Every command must also carry a `Timezone` that is current, not a
hard-coded value.

HOW THE UNIT USES THE FIELDS. `TimeZone` is a fixed whole-hour offset that somebody has to
push to the unit. Its `DST` field only records whether the zone observes daylight saving
at all, and its `Location` field holds the zone name, for example "Europe/Berlin".
The firmware has no time-sync command; the only clock inputs are `Time`/`Timezone` on every
UDP command and the `TimeZone` config field.

WHAT THIS MODULE DOES. It works out the UTC offset that is in effect NOW in the unit's
zone, so that the controller can write it to `TimeZone` whenever the two differ. That
happens twice a year in a zone with daylight saving and never in a zone without it.

The zone is ALWAYS the unit's own `Location`. A correction is never worked out from this
machine's zone: if the machine were left on UTC, that would write TimeZone 0 and move the
unit's peak window by several hours. With no usable
`Location`, no correction is asked for. A zone whose offset is not a whole number of hours
(India, Newfoundland, parts of Australia) cannot be represented in the field, so the
module reports that and asks for no write rather than writing a wrong value.

The `Timezone` sent with every command uses the same zone. Each process remembers the
`Location` from the unit's config read, and a small file in the data folder carries it to
processes that have not read the config yet. Only before the first config read ever does
a command fall back to this machine's zone.
"""
from __future__ import annotations
import datetime as _dt
import json as _json
import os as _os
from solar_follower.common.env import data_path

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:                       # Python < 3.9: fall back to the local zone only
    ZoneInfo = None
    ZoneInfoNotFoundError = Exception

FIELD = "TimeZone"
OFFSET_RANGE = (-12, 14)                  # every UTC offset in use falls inside this
LOCATION_PATH = data_path("unit_location.json")
_known = {"location": None}


def _zone(name):
    """A tzinfo for `name`, or None when it is empty or unknown on this machine."""
    if not name or ZoneInfo is None:
        return None
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def offset_hours(zone_name=None, when: "_dt.datetime | None" = None) -> float:
    """The UTC offset in hours in effect at `when` (default now), daylight saving included.

    `zone_name` is an IANA name such as "Europe/Berlin". When it is empty or unknown,
    this machine's local zone is used.
    """
    tz = _zone(zone_name)
    if when is None:
        when = _dt.datetime.now(_dt.timezone.utc)
    elif when.tzinfo is None:
        when = when.astimezone()           # a naive time is read as this machine's local time
    local = when.astimezone(tz) if tz is not None else when.astimezone()
    return local.utcoffset().total_seconds() / 3600.0


def remember_location(cfg) -> None:
    """Keep the unit's `Location` from a config read, for command_offset()."""
    loc = cfg.get("Location") if isinstance(cfg, dict) else None
    if _zone(loc) is None or loc == _known["location"]:
        return
    _known["location"] = loc
    try:
        _os.makedirs(_os.path.dirname(LOCATION_PATH), exist_ok=True)
        tmp = LOCATION_PATH + ".tmp"
        with open(tmp, "w") as f:
            _json.dump({"Location": loc}, f)
        _os.replace(tmp, LOCATION_PATH)
    except OSError:
        pass                              # the in-process copy still serves this process


def known_location():
    """The unit's `Location` as last read by this process or any other; None if never."""
    if _known["location"]:
        return _known["location"]
    try:
        with open(LOCATION_PATH) as f:
            loc = _json.load(f).get("Location")
    except (OSError, ValueError, AttributeError):
        return None
    if _zone(loc) is None:
        return None
    _known["location"] = loc
    return loc


def command_offset(when: "_dt.datetime | None" = None) -> int:
    """The `Timezone` value to send with each command: the current offset of the unit's zone.

    It is truncated toward zero to a whole hour, which is what the vendor app does
    (`CommonInsUtil.getPhoneTimezone`). Before any config read has named the unit's zone,
    this machine's zone is used.
    """
    return int(offset_hours(known_location(), when))


def correction(unit_cfg, when: "_dt.datetime | None" = None):
    """({"TimeZone": n}, why) when the unit's offset is wrong now; ({}, why) otherwise.

    The unit's read-back must carry `TimeZone`. Without a read there is no evidence that
    the field is wrong, so no write is asked for.
    """
    if not unit_cfg or FIELD not in unit_cfg:
        return {}, None
    loc = unit_cfg.get("Location")
    if _zone(loc) is None:
        return {}, (f"the unit's Location {loc!r} is not a zone this machine knows, so its "
                    f"{FIELD} ({unit_cfg.get(FIELD)}) cannot be checked; not correcting it")
    zone_label = loc
    want_f = offset_hours(loc, when)
    if want_f != int(want_f):
        return {}, (f"{zone_label} is at UTC{want_f:+g}, which the unit's whole-hour "
                    f"{FIELD} field cannot hold; leaving it at {unit_cfg.get(FIELD)}")
    want = int(want_f)
    if not OFFSET_RANGE[0] <= want <= OFFSET_RANGE[1]:
        return {}, None
    try:
        have = int(unit_cfg.get(FIELD))
    except (TypeError, ValueError):
        have = None
    if have == want:
        return {}, None
    return {FIELD: want}, (f"the unit's {FIELD} is {unit_cfg.get(FIELD)} but {zone_label} "
                           f"is at UTC{want:+d} now (daylight saving changed); setting "
                           f"{FIELD} to {want}")
