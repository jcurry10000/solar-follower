#!/usr/bin/env python3
"""
EV charge engine -- pure, offline-testable decide() (same shape as the battery engine).

Question it answers every tick: "should the charger be enabled right now, and at what
current limit?" given the TOU window, the home battery's live state, and the charger's
own reading. The controller turns the answer into (at most) two DP writes.

Rules, in priority order:
  1. manual override        "hold" -> never charge; "now" -> charge at max even at peak
  2. PEAK                   hold the car, UNLESS the home battery has surplus: SoC above
                            `peak_battery_start_soc_pct` (with hysteresis down to
                            `peak_battery_stop_soc_pct`) -> charge from the battery at the
                            largest current that keeps the house under the BMS discharge
                            limit minus headroom. If the charger is on a panel that the battery
                            unit does not serve, the pack cannot reach it and such a charge
                            comes from the grid at the peak price: keep `peak_from_battery` false.
  3. OFF-PEAK "max"         charge at max_current_a. The battery controller's hold for a
                            charging car (ev_hold_battery_offpeak) is off by default.
     OFF-PEAK "solar_surplus" charge only from PV surplus (evcc-style), else wait.
"""
from __future__ import annotations
import datetime as _dt
from dataclasses import dataclass, field, replace

from solar_follower.ev.charger import ChargerStatus


@dataclass
class EvPolicy:
    max_current_a: int = 40             # what the circuit and plug allow; set it for your own charger
    min_current_a: int = 6              # J1772 minimum; below this hold instead
    nominal_voltage_v: float = 240.0
    current_step_a: int = 2             # ignore setpoint deltas smaller than this (anti-thrash)
    # peak: charge from the home battery only while it has surplus
    peak_from_battery: bool = True
    peak_battery_start_soc_pct: float = 70.0
    peak_battery_stop_soc_pct: float = 40.0
    battery_max_discharge_w: float = 12500.0   # BMSMaxDSGPower, the value read from the unit
    battery_headroom_w: float = 2500.0         # keep for house spikes (HVAC start etc.)
    # off-peak behaviour
    offpeak_mode: str = "max"                  # "max" | "solar_surplus"
    surplus_start_w: float = 1500.0
    surplus_stop_w: float = 300.0

    @classmethod
    def from_dict(cls, d: dict | None) -> "EvPolicy":
        d = {k: v for k, v in (d or {}).items() if not k.startswith("_")}
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)


@dataclass
class EvState:
    override: str | None = None          # None | "now" | "hold"
    peak_battery_active: bool = False    # hysteresis latch for rule 2
    surplus_active: bool = False         # hysteresis latch for solar_surplus


@dataclass
class EvDecision:
    allow: bool
    current_a: int
    mode: str
    reason: str
    state: EvState = field(default_factory=EvState)


def amps_for(watts: float, pol: EvPolicy) -> int:
    """Largest whole-amp setpoint that draws <= watts, clamped to [0, max]."""
    if watts <= 0:
        return 0
    return max(0, min(pol.max_current_a, int(watts / pol.nominal_voltage_v)))


def _unit_load_w(batt) -> float | None:
    """The load the battery unit serves. The unit measures only the loads panel it
    serves. When the car is on a different panel, load_w never includes the charger and
    nothing is subtracted: taking the car's draw off it made the load look
    smaller by that draw and kept solar_surplus switched on once the car started. Only
    the peak rule and solar_surplus read it."""
    if batt is None or batt.load_w is None:
        return None
    return max(0.0, float(batt.load_w))


def decide(now: _dt.datetime, ch: ChargerStatus, peak: bool, batt, pol: EvPolicy,
           state: EvState | None = None) -> EvDecision:
    """`batt` is the battery Telemetry (soc_pct/solar_w/load_w) or None when the logger
    is stale -- then peak means hold and off-peak means max; never guess from old data."""
    ns = replace(state or EvState())
    house = _unit_load_w(batt)

    if ns.override == "hold":
        return EvDecision(False, 0, "HOLD", "manual hold: EV charging paused", ns)
    if ns.override == "now":
        return EvDecision(True, pol.max_current_a, "MANUAL_NOW",
                          f"manual: charge now at {pol.max_current_a} A (ignores TOU)", ns)

    if peak:
        ns.surplus_active = False
        if pol.peak_from_battery and batt is not None:
            soc = float(batt.soc_pct)
            active = (soc > pol.peak_battery_stop_soc_pct) if ns.peak_battery_active \
                else (soc >= pol.peak_battery_start_soc_pct)
            ns.peak_battery_active = active
            if active:
                avail = pol.battery_max_discharge_w - pol.battery_headroom_w - (house or 0.0)
                amps = amps_for(avail, pol)
                if amps >= pol.min_current_a:
                    return EvDecision(True, amps, "PEAK_FROM_BATTERY",
                                      f"PEAK: EV from home battery (SoC {soc:.0f}% > "
                                      f"{pol.peak_battery_stop_soc_pct:.0f}% stop) at {amps} A; "
                                      f"house {house or 0:.0f} W leaves {avail:.0f} W", ns)
                return EvDecision(False, 0, "PEAK_HOLD",
                                  f"PEAK: battery has surplus (SoC {soc:.0f}%) but house load "
                                  f"{house or 0:.0f} W leaves < {pol.min_current_a} A; hold", ns)
            return EvDecision(False, 0, "PEAK_HOLD",
                              f"PEAK: hold until off-peak (battery SoC {soc:.0f}% below "
                              f"{pol.peak_battery_start_soc_pct:.0f}% start)", ns)
        ns.peak_battery_active = False
        why = "no battery telemetry" if batt is None else "peak-from-battery disabled"
        return EvDecision(False, 0, "PEAK_HOLD", f"PEAK: hold until off-peak ({why})", ns)

    ns.peak_battery_active = False
    if pol.offpeak_mode == "solar_surplus" and batt is not None:
        surplus = float(batt.solar_w or 0.0) - (house or 0.0)
        active = (surplus >= pol.surplus_stop_w) if ns.surplus_active \
            else (surplus >= pol.surplus_start_w)
        ns.surplus_active = active
        amps = amps_for(surplus, pol) if active else 0
        if active and amps >= pol.min_current_a:
            return EvDecision(True, amps, "OFFPEAK_SOLAR",
                              f"OFF-PEAK: PV surplus {surplus:.0f} W -> {amps} A", ns)
        ns.surplus_active = False
        return EvDecision(False, 0, "OFFPEAK_WAIT_SURPLUS",
                          f"OFF-PEAK: waiting for PV surplus ({surplus:.0f} W now)", ns)
    ns.surplus_active = False
    return EvDecision(True, pol.max_current_a, "OFFPEAK_MAX",
                      f"OFF-PEAK: charge at {pol.max_current_a} A", ns)


def plan_writes(ch: ChargerStatus, d: EvDecision, pol: EvPolicy) -> list[tuple[str, object]]:
    """Pure: the minimal DP writes that move the charger to the decision. Current is set
    before enabling so a start never begins at a stale limit. Returns [] when the charger
    already matches (or is offline / has no switch DP to drive)."""
    if not ch.online:
        return []
    writes: list[tuple[str, object]] = []
    if d.allow and d.current_a > 0 and ch.set_current_a is not None \
            and abs(ch.set_current_a - d.current_a) >= pol.current_step_a:
        writes.append(("set_current", int(d.current_a)))
    if ch.switch_on is not None and bool(ch.switch_on) != bool(d.allow):
        writes.append(("switch", bool(d.allow)))
    return writes
