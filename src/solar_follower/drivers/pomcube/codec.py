"""Translation between the neutral settings and a Pomcube unit's configuration fields.

State-of-charge fields on the unit are in units of 0.1 %, so 30 % is written as 300. A
percentage is encoded as `int(v * 10)`, which is the expression the strategies have always
used, so a neutral setting encodes to exactly the value they used to write.

The unit's work mode is the pair of fields DumpEnergy_En and Meter_En: (0, 0) is Self
Sufficiency, which the optimizer calls SELF_CONSUMPTION, and (1, 1) is Excess Solar To
Grid, which it calls EXPORT_SURPLUS. The two mixed pairs are not a mode the optimizer asks
for; they decode to None.
"""
from __future__ import annotations

import json

from solar_follower.drivers.base import (
    PERCENT_SETTINGS, SettingsCodec, Setting, StatusSnapshot, UnsupportedSetting, WorkMode)

PCT = 10  # 1 % of state of charge is 10 units on the unit

NATIVE = {
    Setting.GRID_CHARGE_ENABLED: ("ACDCForceCHGEN",),
    Setting.GRID_CHARGE_START_BELOW_PCT: ("ForceGridCHG_SOC",),
    Setting.GRID_CHARGE_STOP_AT_PCT: ("ForceGridStopCHG_SOC",),
    Setting.AC_CHARGE_STOP_PCT: ("ACDCStopCHGSOC",),
    Setting.LOAD_DISCHARGE_START_PCT: ("OnGridLoadDSGSOC",),
    Setting.DISCHARGE_FLOOR_PCT: ("OnGridLoadStopDSGSOC",),
    Setting.LOW_ALARM_PCT: ("LowBatterySoc",),
    Setting.MANUAL_FILL_FLAG: ("FillUp",),
    Setting.WORK_MODE: ("DumpEnergy_En", "Meter_En"),
    Setting.PACK_MAX_DISCHARGE_W: ("BMSMaxDSGPower",),
    Setting.DEVICE_UTC_OFFSET_H: ("TimeZone",),
    Setting.DEVICE_ZONE_NAME: ("Location",),
    Setting.PACK_MAX_CHARGE_W: ("BMSMaxCHGPower",),
}
READ_ONLY = frozenset({Setting.DEVICE_ZONE_NAME, Setting.PACK_MAX_CHARGE_W})

SELF_SUFFICIENCY = {"DumpEnergy_En": 0, "Meter_En": 0}
EXCESS_SOLAR_TO_GRID = {"DumpEnergy_En": 1, "Meter_En": 1}
MODE_NAMES = {(0, 0): "SELF_SUFFICIENCY", (1, 1): "EXCESS_SOLAR_TO_GRID",
              (0, 1): "METER_ZERO?", (1, 0): "MIXED?"}
_MODE_PAIRS = {WorkMode.SELF_CONSUMPTION: (0, 0), WorkMode.EXPORT_SURPLUS: (1, 1)}

# A logged grid voltage inside this band, together with the unit's own flags, means the grid
# is there. Outside it the grid is treated as gone.
GRID_OK_V = (200.0, 260.0)


def mode_name(cfg) -> str:
    """The unit's mode label from a config read: SELF_SUFFICIENCY, EXCESS_SOLAR_TO_GRID,
    METER_ZERO?, MIXED? or UNKNOWN."""
    if not cfg:
        return "UNKNOWN"
    try:
        return MODE_NAMES.get((int(cfg.get("DumpEnergy_En", -1)),
                               int(cfg.get("Meter_En", -1))), "UNKNOWN")
    except (TypeError, ValueError):
        return "UNKNOWN"


def _num(d, *path):
    """Fetch a nested numeric leaf by path; None if it is missing or not a number."""
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d if isinstance(d, (int, float)) else None


class PomcubeCodec(SettingsCodec):
    SUPPORTED = frozenset(NATIVE)

    def encode(self, settings) -> dict:
        out = {}
        for k, v in settings.items():
            s = self._check(k)
            if s in READ_ONLY:
                raise UnsupportedSetting(f"{s.value} is read only on a Pomcube unit")
            if s in PERCENT_SETTINGS:
                out[NATIVE[s][0]] = int(v * PCT)
            elif s in (Setting.GRID_CHARGE_ENABLED, Setting.MANUAL_FILL_FLAG):
                out[NATIVE[s][0]] = int(bool(v))
            elif s is Setting.WORK_MODE:
                a, b = _MODE_PAIRS[WorkMode(v)]
                out["DumpEnergy_En"], out["Meter_En"] = a, b
            else:                                     # watts and whole hours
                out[NATIVE[s][0]] = int(v)
        return out

    def decode(self, native) -> dict:
        out = {}
        if not native:
            return out
        for s, keys in NATIVE.items():
            if s is Setting.WORK_MODE:
                if any(k in native for k in keys):
                    out[s] = self.work_mode(native)
                continue
            k = keys[0]
            if k not in native:
                continue
            v = native[k]
            try:
                if s in PERCENT_SETTINGS:
                    out[s] = v / PCT
                elif s in (Setting.GRID_CHARGE_ENABLED, Setting.MANUAL_FILL_FLAG):
                    out[s] = bool(int(v))
                elif s is Setting.DEVICE_ZONE_NAME:
                    out[s] = v
                else:
                    out[s] = int(v)
            except (TypeError, ValueError):
                continue
        return out

    def quantize(self, setting, value):
        s = self._check(setting)
        if s in PERCENT_SETTINGS:
            return int(value * PCT) / PCT
        if s in (Setting.GRID_CHARGE_ENABLED, Setting.MANUAL_FILL_FLAG):
            return bool(value)
        if s is Setting.WORK_MODE:
            return WorkMode(value)
        return int(value)

    def native_keys(self, setting) -> tuple:
        return NATIVE[self._check(setting)]

    def work_mode(self, native):
        name = mode_name(native)
        return {"SELF_SUFFICIENCY": WorkMode.SELF_CONSUMPTION,
                "EXCESS_SOLAR_TO_GRID": WorkMode.EXPORT_SURPLUS}.get(name)

    def work_mode_label(self, native) -> str:
        return mode_name(native)

    def clock_correction(self, native, when=None):
        from solar_follower.drivers.pomcube import unitclock
        return unitclock.correction(native, when)

    def is_soc_threshold(self, native_key) -> bool:
        """Every Pomcube field whose name ends in "SOC" is a state-of-charge threshold in
        tenths of a percent. LowBatterySoc ends in "Soc" and is the alarm, not a threshold."""
        return isinstance(native_key, str) and native_key.endswith("SOC")

    def grid_present(self, row) -> bool:
        """True only when this logger row carries the whole on-grid signature: a grid voltage
        inside GRID_OK_V, a grid state flag of 1 when the unit reports one, and no backup
        countdown (LeftTime)."""
        try:
            v = row["grid_v"]
            if v is None or not GRID_OK_V[0] <= float(v) <= GRID_OK_V[1]:
                return False
            raw = json.loads(row["raw"]) if row["raw"] else {}
            if not isinstance(raw, dict):
                return False
            grid = raw.get("Grid")
            if isinstance(grid, dict) and "S" in grid and grid["S"] != 1:
                return False
            if raw.get("LeftTime"):
                return False
            return True
        except (TypeError, ValueError, KeyError, IndexError):
            return False

    def snapshot(self, st: dict, ts: float) -> StatusSnapshot:
        """A status frame (Cmd 100) as a snapshot.

        SoC is in units of 0.1 %. The unit's Battery.P is + while charging, which is the
        opposite of the optimizer's convention, so it is negated here (confirmed on one
        installation in both directions against the grid, load and PV balance).
        """
        soc_raw = _num(st, "Bms", "Soc")
        batt_raw = _num(st, "Battery", "P")
        if soc_raw is None:
            # A partial frame is a failed read. Reporting it as 0 % would have the engine
            # start a pre-peak grid charge on a pack whose state it does not know.
            raise ValueError("status frame has no Bms.Soc")
        gv = _num(st, "Inverter", "TotalGridVolt")
        return StatusSnapshot(
            ts=ts, soc_pct=soc_raw * 0.1,
            battery_w=(-batt_raw) if batt_raw is not None else None,
            pv_w=_num(st, "Solar", "P"), grid_w=_num(st, "Grid", "P"),
            load_w=_num(st, "Load", "P"),
            grid_v=None if gv is None else gv * 0.01,
            raw=st)

    def sample_columns(self, st: dict) -> dict:
        """Flatten a status frame (Cmd 100) into the logger's sample columns. None where a
        field is absent. Raw units: SoC x0.1 %, voltages and currents x0.01."""
        soc = _num(st, "Bms", "Soc")
        batt_p = _num(st, "Battery", "P")   # + charge / - discharge (the unit's sign)
        gv = _num(st, "Inverter", "TotalGridVolt")
        hz = _num(st, "Inverter", "GridFreq")
        bv = _num(st, "Bms", "TotalVolt")
        ba = _num(st, "Bms", "TotalCurr")
        return {
            "soc_pct":    (soc * 0.1) if soc is not None else None,
            "grid_w":     _num(st, "Grid", "P"),
            "solar_w":    _num(st, "Solar", "P"),
            "load_w":     _num(st, "Load", "P"),
            "batt_p_raw": batt_p,                                     # the unit's sign
            "batt_w":     (-batt_p) if batt_p is not None else None,  # + discharging
            "grid_v":     (gv * 0.01) if gv is not None else None,
            "grid_hz":    (hz * 0.01) if hz is not None else None,
            "batt_v":     (bv * 0.01) if bv is not None else None,
            "batt_a":     (ba * 0.01) if ba is not None else None,
            "load_day":     _num(st, "Load", "T"),
            "solar_day":    _num(st, "Solar", "T"),
            "grid_day":     _num(st, "Grid", "T"),
            "batt_dsg_day": _num(st, "Battery", "T"),
            "batt_chg_day": _num(st, "Battery", "ChT"),
        }
