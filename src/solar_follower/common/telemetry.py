#!/usr/bin/env python3
"""
Telemetry extraction and battery-runtime estimation for the HomeKit and MQTT bridges.

Pure stdlib (no pyhap, no network dependencies) so it is fully unit-testable offline. The
HomeKit layer (pomcube_homekit.py) imports these to feed its accessories.

Two unknowns until a live `status` reply has been read (use `python3 -m solar_follower.drivers.pomcube.protocol status --show-ids`):
  * whether the unit reports PV *voltage* and per-phase grid *voltage*, and under what
    field names. Everything here is driven by a configurable TelemetryMap so the field
    names get corrected without code changes. If PV voltage is absent, pv_percent()
    falls back to solar *power* as a % of a configured max.
"""
from __future__ import annotations
import json
from collections import deque
from dataclasses import dataclass, field, asdict, fields as _dc_fields


def find_field(obj, name):
    """Resolve `name` to a value in the status tree.

    A dotted name ("Inverter.TotalGridVolt") is resolved as a strict path first —
    the live status reuses leaf keys (P/Volt/TotalVolt/Power) under Grid/Load/Solar/
    Bms/Mppt/Inverter, so a plain recursive search would return an arbitrary subtree's
    copy. If the path doesn't resolve, fall back to a nesting-agnostic search on the
    last segment (keeps single-name lookups working)."""
    if name is None:
        return None
    if isinstance(name, str) and "." in name:
        cur = obj
        for seg in name.split("."):
            if isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            else:
                cur = None
                break
        if cur is not None:
            return cur
        name = name.split(".")[-1]
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        for v in obj.values():
            r = find_field(v, name)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_field(v, name)
            if r is not None:
                return r
    return None


def find_first(obj, names):
    """find_field over a list of candidate names (or a single name); first hit wins.
    Lets telemetry.json list several possible field names until one is confirmed."""
    if names is None:
        return None
    if isinstance(names, str):
        names = [names]
    for n in names:
        v = find_field(obj, n)
        if v is not None:
            return v
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def clamp_pct(x):
    return max(0.0, min(100.0, x))


def _scaled(v, scale):
    """Multiply a raw reading by its device-unit scale (None stays None)."""
    return None if v is None else v * scale


# ---------------------------------------------------------------- telemetry mapping
@dataclass
class TelemetryMap:
    # SoC + battery power (best-guess field names; confirm via --read-status).
    # The live status is in raw device units — set the *_scale factors below to
    # convert to real units (SoC x10, volts/current x100 on this unit; power is W).
    soc_field: str = "Soc"
    soc_scale: float = 1.0                           # Bms.Soc 990 -> 99.0% => 0.1
    battery_power_field: str = "Power"
    battery_power_scale: float = 1.0                 # Bms.Power already in W => 1.0
    battery_power_discharge_positive: bool = True   # +ve value == discharging?
    # PV: prefer a string/input voltage as % of max; else fall back to power % of max
    pv_voltage_field: str | None = "PVVolt"
    pv_voltage_scale: float = 1.0
    pv_voltage_max: float = 450.0
    pv_power_field: str | None = "SolarPower"
    pv_power_scale: float = 1.0                       # Solar.P already in W => 1.0
    pv_power_max_w: float = 6000.0
    # Grid (single-phase, about 230 V). Candidate field names; the live
    # `status` uses one of them — confirm with `python3 -m solar_follower.drivers.pomcube.protocol status`.
    grid_voltage_field: list = field(default_factory=lambda: [
        "GridTotalVoltage", "TotalGridVolt", "GridVoltage", "gridVoltage"])
    grid_voltage_scale: float = 1.0                 # Inverter.TotalGridVolt 23310 -> 233.1 => 0.01
    grid_voltage_nominal: float = 230.0
    grid_voltage_min: float = 207.0                 # red below this (~-10%)
    grid_voltage_max: float = 253.0                 # red above this (~+10%)
    grid_current_field: list = field(default_factory=lambda: [
        "GridCurrent", "TotalGridCurr", "GridCurr"])     # used directly if present
    grid_current_scale: float = 1.0
    grid_power_field: list = field(default_factory=lambda: [
        "GridPower", "TotalGridPower", "gridPower"])      # else current = |power| / voltage
    grid_power_scale: float = 1.0
    grid_power_watts: bool = True                   # is grid power in W (vs kW)?
    # Battery volts/amps (shown under SoC on the app status page)
    battery_voltage_field: list = field(default_factory=lambda: ["BatteryVoltage", "PackVolt"])
    battery_voltage_scale: float = 1.0              # Bms.TotalVolt 41000 -> 410.0 => 0.01
    battery_current_field: list = field(default_factory=lambda: ["BatteryCurr", "PackCurrent"])
    battery_current_scale: float = 1.0              # Bms.TotalCurr 90 -> 0.9 => 0.01
    # Legacy multi-phase support (unused for this single-phase unit)
    grid_phase_voltage_fields: list = field(default_factory=list)

    def labels_for_phases(self):
        return [f"Grid L{i+1}" for i in range(len(self.grid_phase_voltage_fields))]


def load_telemetry_map(path: str | None) -> TelemetryMap:
    tm = TelemetryMap()
    if not path:
        return tm
    with open(path) as f:
        data = json.load(f)
    known = {fld.name for fld in _dc_fields(tm)}
    for k, v in data.items():
        if k in known:
            setattr(tm, k, v)
    return tm


# ---------------------------------------------------------------- % extractors
def pv_percent(status, tm: TelemetryMap):
    """PV input as % of max. Prefers voltage; falls back to power. None if neither present."""
    v = _scaled(_num(find_field(status, tm.pv_voltage_field)), tm.pv_voltage_scale)
    if v is not None and tm.pv_voltage_max:
        return clamp_pct(v / tm.pv_voltage_max * 100.0)
    p = _scaled(_num(find_field(status, tm.pv_power_field)), tm.pv_power_scale)
    if p is not None and tm.pv_power_max_w:
        return clamp_pct(p / tm.pv_power_max_w * 100.0)
    return None


def grid_phase_percents(status, tm: TelemetryMap):
    """Per-phase grid line-in voltage as % of max. None per phase if that field is absent."""
    out = []
    for fld in tm.grid_phase_voltage_fields:
        v = _num(find_field(status, fld))
        out.append(clamp_pct(v / tm.grid_voltage_max * 100.0) if v is not None and tm.grid_voltage_max else None)
    return out


def grid_voltage(status, tm: TelemetryMap):
    """Grid line voltage (V) from the first matching candidate field, or None."""
    return _scaled(_num(find_first(status, tm.grid_voltage_field)), tm.grid_voltage_scale)


def grid_voltage_ok(volts, tm: TelemetryMap):
    """True if within [min, max], False if out of range, None if unknown."""
    if volts is None:
        return None
    return tm.grid_voltage_min <= volts <= tm.grid_voltage_max


def grid_current_amps(status, tm: TelemetryMap):
    """Total grid current (A): use a reported current field if present, else |power| / voltage."""
    c = _scaled(_num(find_first(status, tm.grid_current_field)), tm.grid_current_scale)
    if c is not None:
        return abs(c)
    p = _scaled(_num(find_first(status, tm.grid_power_field)), tm.grid_power_scale)
    v = grid_voltage(status, tm)
    if p is not None and v and v > 1:
        watts = p if tm.grid_power_watts else p * 1000.0
        return abs(watts) / v
    return None


def battery_voltage(status, tm: TelemetryMap):
    return _scaled(_num(find_first(status, tm.battery_voltage_field)), tm.battery_voltage_scale)


def battery_current_amps(status, tm: TelemetryMap):
    c = _scaled(_num(find_first(status, tm.battery_current_field)), tm.battery_current_scale)
    return abs(c) if c is not None else None


def battery_net_kw(status, tm: TelemetryMap):
    """Signed battery power in kW: +discharging / -charging. None if field absent."""
    p = _scaled(_num(find_field(status, tm.battery_power_field)), tm.battery_power_scale)
    if p is None:
        return None
    if not tm.battery_power_discharge_positive:
        p = -p
    return p / 1000.0


def battery_discharge_kw(status, tm: TelemetryMap) -> float:
    """Current battery *discharge* power in kW (>=0; 0 when charging/idle)."""
    net = battery_net_kw(status, tm)
    return max(0.0, net) if net is not None else 0.0


def is_charging(status, tm: TelemetryMap) -> bool:
    net = battery_net_kw(status, tm)
    return net is not None and net < -0.05


# ---------------------------------------------------------------- runtime estimate
class RuntimeEstimator:
    """Rolling average of battery discharge power over a time window (default 60 min)."""
    def __init__(self, window_s: int = 3600):
        self.window_s = window_s
        self.samples: deque = deque()   # (ts, discharge_kw)

    def add(self, ts: float, discharge_kw: float):
        self.samples.append((ts, max(0.0, discharge_kw)))
        cutoff = ts - self.window_s
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()

    def avg_kw(self) -> float:
        return sum(k for _, k in self.samples) / len(self.samples) if self.samples else 0.0


def available_kwh(soc_pct: float, floor_pct: float, capacity_kwh: float) -> float:
    """Usable energy from current SoC down to a floor (can't go negative)."""
    return max(0.0, (soc_pct - floor_pct) / 100.0 * capacity_kwh)


def runtime_hours(avail_kwh: float, load_kw: float):
    """Hours until the floor at a given draw. None when not meaningfully discharging."""
    if load_kw <= 0.05:
        return None
    return avail_kwh / load_kw


def estimate_runtime(status, tm: TelemetryMap, capacity_kwh: float, floor_pct: float,
                     estimator: RuntimeEstimator, now_ts: float) -> dict:
    """Feed one sample and return the instantaneous + 60-min-rolling runtime estimate."""
    soc = _scaled(_num(find_field(status, tm.soc_field)), tm.soc_scale) or 0.0
    dkw = battery_discharge_kw(status, tm)
    estimator.add(now_ts, dkw)
    avail = available_kwh(soc, floor_pct, capacity_kwh)
    return {
        "soc_pct": soc,
        "available_kwh": round(avail, 3),
        "discharge_kw": round(dkw, 3),
        "avg_discharge_kw": round(estimator.avg_kw(), 3),
        "runtime_h_instant": runtime_hours(avail, dkw),
        "runtime_h_60min": runtime_hours(avail, estimator.avg_kw()),
    }


def snapshot(status, tm: TelemetryMap, capacity_kwh: float, floor_pct: float,
             estimator: RuntimeEstimator, now_ts: float) -> dict:
    """One shared telemetry snapshot for every consumer (HomeKit + MQTT/HA).
    Runs a single estimator sample and returns all derived readings."""
    r = estimate_runtime(status, tm, capacity_kwh, floor_pct, estimator, now_ts)
    net = battery_net_kw(status, tm)                       # + discharging / - charging
    r["charging"] = is_charging(status, tm)
    r["battery_net_kw"] = None if net is None else round(net, 3)
    r["battery_power_w"] = None if net is None else round(net * 1000.0, 1)
    r["pv_pct"] = pv_percent(status, tm)
    gv = grid_voltage(status, tm)
    r["grid_voltage"] = gv
    r["grid_current_a"] = grid_current_amps(status, tm)
    r["grid_v_ok"] = grid_voltage_ok(gv, tm)
    r["grid_v_fault"] = (r["grid_v_ok"] is False)
    r["batt_v"] = battery_voltage(status, tm)
    r["batt_a"] = battery_current_amps(status, tm)
    return r
