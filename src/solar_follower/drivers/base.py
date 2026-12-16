"""The driver interface: what the optimizer needs from a battery or hybrid inverter.

A driver does two jobs. It performs input and output with one make of device, and it
translates between the neutral vocabulary used by the strategies (`Setting`, with values in
percent of state of charge, watts and hours) and the device's own native fields. The
translation lives in a `SettingsCodec`, which needs no device and can be used by reports and
tests. The controllers never build native fields by hand: they build neutral settings, ask
the codec to encode them, and then compare, merge and write native dictionaries.

A driver declares what it can do in `CAPABILITIES`. A controller feature that needs a
capability the driver lacks is switched off with one log line; it is never attempted.

Every write a controller makes goes through `solar_follower.safety.SafeDevice`, which adds
the shadow switch, the write limits and the rate limits in front of the driver. A driver
never needs to implement those itself. See docs/DRIVERS.md for the full contract.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, ClassVar, Mapping, NamedTuple

from solar_follower.common.errors import (  # noqa: F401  (re-exported for driver authors)
    DeviceUnavailable, HoldLimitExceeded, NoAckError, StaleLinkError, UnsupportedOperation,
    UnsupportedSetting, WriteNotSent, WriteRefused)
from solar_follower.common.readings import Telemetry


class Capability(str, Enum):
    """What a driver can do. READ_STATUS is mandatory."""
    READ_STATUS = "read_status"
    READ_SETTINGS = "read_settings"            # a read-back of the device's settings
    SOC_THRESHOLDS = "soc_thresholds"          # the discharge floor and related thresholds
    GRID_CHARGE = "grid_charge"                # charging the pack from the grid on request
    AC_OUTPUT_HOLD = "ac_output_hold"          # holding the AC output at N W for a window
    WORK_MODE = "work_mode"                    # switching the self-consumption mode
    PACK_DISCHARGE_LIMIT = "pack_discharge_limit"   # a cap on the pack's discharge power
    DEVICE_CLOCK = "device_clock"              # keeping the device's UTC offset current
    NATIVE_FIELD_RESTORE = "native_field_restore"   # restoring a native field after a test
    MANUAL_FILL_FLAG = "manual_fill_flag"      # mirroring a vendor app's manual-fill toggle
    READ_INFO = "read_info"                    # a device information snapshot


class Setting(str, Enum):
    """Neutral settings. Percentages are percent of the pack's state of charge."""
    GRID_CHARGE_ENABLED = "grid_charge_enabled"                  # bool
    GRID_CHARGE_START_BELOW_PCT = "grid_charge_start_below_pct"  # grid-charge while below
    GRID_CHARGE_STOP_AT_PCT = "grid_charge_stop_at_pct"          # and stop at this level
    AC_CHARGE_STOP_PCT = "ac_charge_stop_pct"                    # see docs/DRIVERS.md
    LOAD_DISCHARGE_START_PCT = "load_discharge_start_pct"        # cover the house from here
    DISCHARGE_FLOOR_PCT = "discharge_floor_pct"                  # and stop at this level
    LOW_ALARM_PCT = "low_alarm_pct"                              # the low-battery alarm
    MANUAL_FILL_FLAG = "manual_fill_flag"                        # bool
    WORK_MODE = "work_mode"                                      # a WorkMode
    PACK_MAX_DISCHARGE_W = "pack_max_discharge_w"                # watts
    DEVICE_UTC_OFFSET_H = "device_utc_offset_h"                  # whole hours
    DEVICE_ZONE_NAME = "device_zone_name"                        # IANA zone name, read only
    PACK_MAX_CHARGE_W = "pack_max_charge_w"                      # watts, read only


PERCENT_SETTINGS = frozenset({
    Setting.GRID_CHARGE_START_BELOW_PCT, Setting.GRID_CHARGE_STOP_AT_PCT,
    Setting.AC_CHARGE_STOP_PCT, Setting.LOAD_DISCHARGE_START_PCT,
    Setting.DISCHARGE_FLOOR_PCT, Setting.LOW_ALARM_PCT})
BOOL_SETTINGS = frozenset({Setting.GRID_CHARGE_ENABLED, Setting.MANUAL_FILL_FLAG})


class WorkMode(str, Enum):
    SELF_CONSUMPTION = "self_consumption"   # cover the house from PV and the pack first
    EXPORT_SURPLUS = "export_surplus"       # send the PV surplus to the grid


@dataclass(frozen=True)
class StatusSnapshot:
    """One reading of the device.

    Sign conventions: `battery_w` is positive while the pack discharges and negative while
    it charges; `grid_w` is positive while the house imports and negative while it exports.
    A reading without a state of charge is an error and must never be reported as 0 %.
    """
    ts: float
    soc_pct: float
    battery_w: float | None = None
    pv_w: float | None = None
    grid_w: float | None = None
    load_w: float | None = None
    grid_v: float | None = None
    grid_present: bool | None = None
    raw: dict | None = None

    def to_telemetry(self) -> Telemetry:
        """The controllers' Telemetry. A missing power reads as 0.0."""
        return Telemetry(soc_pct=self.soc_pct, grid_w=self.grid_w or 0.0,
                         solar_w=self.pv_w or 0.0, load_w=self.load_w or 0.0,
                         battery_w=self.battery_w if self.battery_w is not None else 0.0,
                         status=0)


class HoldResult(NamedTuple):
    """The outcome of creating a hold. It unpacks as `(verified, hold_id)`."""
    verified: bool
    hold_id: str | None


@dataclass(frozen=True)
class Limits:
    """Hardware and protocol limits that the safety gate enforces in front of the driver.

    `min_interval_s` maps "settings", "hold" and "release" to the shortest gap between two
    writes of that kind; the gate uses the larger of its own default and this value.
    `read_freshness_s`, when set, says the driver itself refuses a write unless the device
    answered a read within that many seconds.
    `max_pack_discharge_w` is the largest value the device accepts for its pack discharge
    limit (Setting.PACK_MAX_DISCHARGE_W), or None when the driver knows no such maximum. It
    is a different number from `max_hold_w`, which bounds a hold of the AC output.
    """
    max_hold_w: int
    max_hold_s: int
    min_interval_s: Mapping[str, float] = field(default_factory=dict)
    read_freshness_s: int | None = None
    max_pack_discharge_w: int | None = None


def template_stub(fn):
    """Mark a method as an unimplemented stub (see drivers/_template.py). A driver that
    declares a capability whose methods are still marked stubs is refused."""
    fn.__template_stub__ = True
    return fn


class SettingsCodec:
    """Translation between neutral settings and native fields.

    This base class is the identity codec: the native field names are the neutral setting
    values, percentages are kept as they are, and a bool is written as 0 or 1. A driver whose
    device speaks a different vocabulary subclasses it.
    """
    SUPPORTED: ClassVar[frozenset] = frozenset(Setting)

    def _check(self, setting):
        s = Setting(setting)
        if s not in self.SUPPORTED:
            raise UnsupportedSetting(f"{type(self).__name__} does not support {s.value}")
        return s

    def encode(self, settings: Mapping) -> dict:
        """An ordered native patch. Keys keep the order of `settings`."""
        out = {}
        for k, v in settings.items():
            s = self._check(k)
            if s in BOOL_SETTINGS:
                v = int(bool(v))
            elif s is Setting.WORK_MODE:
                v = WorkMode(v).value
            out[s.value] = v
        return out

    def decode(self, native: Mapping) -> dict:
        out = {}
        for s in self.SUPPORTED:
            if s.value in native:
                v = native[s.value]
                if s in BOOL_SETTINGS:
                    v = bool(v)
                elif s is Setting.WORK_MODE:
                    try:
                        v = WorkMode(v)
                    except ValueError:
                        v = None
                out[s] = v
        return out

    def quantize(self, setting, value):
        """The value the device would hold after `value` is written and read back."""
        s = self._check(setting)
        return self.decode(self.encode({s: value})).get(s)

    def native_keys(self, setting) -> tuple:
        return (self._check(setting).value,)

    def work_mode(self, native) -> "WorkMode | None":
        if not native:
            return None
        return self.decode(native).get(Setting.WORK_MODE)

    def work_mode_label(self, native) -> str:
        m = self.work_mode(native)
        return "UNKNOWN" if m is None else m.name

    def clock_correction(self, native, when=None) -> tuple:
        """(native patch needed now, reason). The identity codec keeps no device clock."""
        return {}, None

    def is_soc_threshold(self, native_key) -> bool:
        """True when this native field is a state-of-charge threshold that must stay at or
        above the safety floor. The low-battery alarm is not one: it is only an alarm."""
        keys = set()
        for s in (Setting.GRID_CHARGE_START_BELOW_PCT, Setting.GRID_CHARGE_STOP_AT_PCT,
                  Setting.AC_CHARGE_STOP_PCT, Setting.LOAD_DISCHARGE_START_PCT,
                  Setting.DISCHARGE_FLOOR_PCT):
            if s in self.SUPPORTED:
                keys.update(self.native_keys(s))
        return native_key in keys

    def grid_present(self, sample_row) -> bool:
        """Whether a logged sample shows the grid present. Default: a grid voltage above 0."""
        try:
            return float(sample_row["grid_v"] or 0.0) > 0.0
        except (KeyError, TypeError, ValueError, IndexError):
            return False


class DeviceDriver(abc.ABC):
    """One make of battery or hybrid inverter. See docs/DRIVERS.md for the contract."""
    NAME: ClassVar[str] = ""
    CAPABILITIES: ClassVar[frozenset] = frozenset({Capability.READ_STATUS})
    HOLD_INCLUDES_PV: ClassVar[bool] = True
    LIMITS: ClassVar[Limits] = Limits(max_hold_w=0, max_hold_s=0)
    ENV_PREFIX: ClassVar[str] = ""
    ENV_KEYS: ClassVar[dict] = {}
    codec: ClassVar[SettingsCodec] = SettingsCodec()
    SIMULATED: ClassVar[bool] = False

    def __init__(self, env: Mapping[str, str]):
        """Must not touch the network. Raise ValueError naming any missing setting."""
        self.env = dict(env or {})

    # ---- reads ---------------------------------------------------------------------------
    @abc.abstractmethod
    def read_status(self) -> StatusSnapshot:
        """A full snapshot, or DeviceUnavailable once the driver's retries are spent."""

    def read_settings(self) -> dict:
        """The device's settings as native fields, or DeviceUnavailable."""
        raise UnsupportedOperation(f"{self.NAME}: read_settings")

    def read_holds(self) -> "dict | None":
        """{hold_id: {"start_ts", "end_ts", "watts"}}, or None when the list is unknown."""
        raise UnsupportedOperation(f"{self.NAME}: read_holds")

    def read_info(self) -> "dict | None":
        raise UnsupportedOperation(f"{self.NAME}: read_info")

    def seconds_since_good_read(self) -> "float | None":
        return None

    def read_sample(self):
        """(the logger's sample columns or None, the raw reply or None, read attempts).

        The default builds the columns from read_status(). A read that fails is returned as
        (None, None, None), never raised, so one bad exchange becomes a missed sample. The
        columns are the ones in solar_follower.logger.battery.SAMPLE_COLS; a driver that
        knows more (voltages, daily energy counters) overrides this method."""
        try:
            s = self.read_status()
        except Exception as e:
            import time as _t
            print(f"[{int(_t.time())}] read_status error: {e}", flush=True)
            return None, None, None
        cols = dict.fromkeys(("soc_pct", "grid_w", "solar_w", "load_w", "batt_p_raw",
                              "batt_w", "grid_v", "grid_hz", "batt_v", "batt_a",
                              "load_day", "solar_day", "grid_day", "batt_dsg_day",
                              "batt_chg_day"))
        cols.update(soc_pct=s.soc_pct, grid_w=s.grid_w, solar_w=s.pv_w, load_w=s.load_w,
                    batt_w=s.battery_w, grid_v=s.grid_v)
        return cols, (s.raw if s.raw else {"soc_pct": s.soc_pct}), None

    # ---- writes (called only through solar_follower.safety.SafeDevice) -------------------
    def write_settings(self, native_patch: dict):
        """Apply a field-level patch as one transaction, without retrying it.

        Returns the device's reply. Raises NoAckError when no acknowledgement came back and
        WriteRefused when the device said no."""
        raise UnsupportedOperation(f"{self.NAME}: write_settings")

    def create_hold(self, start_ts: int, end_ts: int, watts: int) -> HoldResult:
        """Hold the AC output at `watts` from start_ts to end_ts. Not idempotent."""
        raise UnsupportedOperation(f"{self.NAME}: create_hold")

    def modify_hold(self, hold_id: str, start_ts: int, end_ts: int, watts: int) -> bool:
        raise UnsupportedOperation(f"{self.NAME}: modify_hold")

    def release_hold(self, hold_id: str) -> bool:
        raise UnsupportedOperation(f"{self.NAME}: release_hold")


# The methods each capability needs. A method still marked with @template_stub does not count.
CAPABILITY_METHODS = {
    Capability.READ_STATUS: ("read_status",),
    Capability.READ_SETTINGS: ("read_settings",),
    Capability.SOC_THRESHOLDS: ("write_settings",),
    Capability.GRID_CHARGE: ("write_settings",),
    Capability.WORK_MODE: ("write_settings",),
    Capability.PACK_DISCHARGE_LIMIT: ("write_settings",),
    Capability.DEVICE_CLOCK: ("write_settings",),
    Capability.NATIVE_FIELD_RESTORE: ("write_settings",),
    Capability.MANUAL_FILL_FLAG: ("write_settings",),
    Capability.AC_OUTPUT_HOLD: ("read_holds", "create_hold", "modify_hold", "release_hold"),
    Capability.READ_INFO: ("read_info",),
}

WRITE_CAPABILITIES_NEEDING_SETTINGS = frozenset({
    Capability.SOC_THRESHOLDS, Capability.GRID_CHARGE, Capability.WORK_MODE,
    Capability.PACK_DISCHARGE_LIMIT, Capability.DEVICE_CLOCK, Capability.MANUAL_FILL_FLAG,
    Capability.NATIVE_FIELD_RESTORE})


def validate_driver_class(cls) -> None:
    """Raise ValueError when a driver class declares an impossible set of capabilities."""
    caps = frozenset(cls.CAPABILITIES)
    if Capability.READ_STATUS not in caps:
        raise ValueError(f"driver {cls.NAME!r} must declare READ_STATUS")
    for cap in caps:
        for name in CAPABILITY_METHODS.get(cap, ()):
            if getattr(getattr(cls, name, None), "__template_stub__", False):
                raise ValueError(f"driver {cls.NAME!r} declares {cap.value} but {name} is "
                                 f"still the template's stub")
    if caps & WRITE_CAPABILITIES_NEEDING_SETTINGS and Capability.READ_SETTINGS not in caps:
        raise ValueError(f"driver {cls.NAME!r} writes settings but cannot read them back")
    if Capability.AC_OUTPUT_HOLD in caps:
        for name in ("read_holds", "create_hold", "modify_hold", "release_hold"):
            if getattr(cls, name) is getattr(DeviceDriver, name):
                raise ValueError(f"driver {cls.NAME!r} declares AC_OUTPUT_HOLD but does "
                                 f"not implement {name}")
        if cls.LIMITS.max_hold_w <= 0 or cls.LIMITS.max_hold_s <= 0:
            raise ValueError(f"driver {cls.NAME!r} declares AC_OUTPUT_HOLD without limits")
    if caps & WRITE_CAPABILITIES_NEEDING_SETTINGS:
        if cls.write_settings is DeviceDriver.write_settings:
            raise ValueError(f"driver {cls.NAME!r} declares a settings capability but does "
                             f"not implement write_settings")
    if Capability.READ_SETTINGS in caps and cls.read_settings is DeviceDriver.read_settings:
        raise ValueError(f"driver {cls.NAME!r} declares READ_SETTINGS but does not "
                         f"implement read_settings")
