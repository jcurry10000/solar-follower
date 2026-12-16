#!/usr/bin/env python3
"""
Operating MODE as a control output, plus HVAC pre-positioning -- the two decisions the
controller has never made for itself.

WHY MODE BELONGS IN THE CONTROLLER. The unit has two operating modes, and each is wrong
half the time. They are two config fields (writable over the local protocol, and confirmed
by reading them back):

    Self Sufficiency      DumpEnergy_En=0, Meter_En=0
    Excess Solar To Grid  DumpEnergy_En=1, Meter_En=1

Behaviour seen on one installation:

  * PACK FULL. In Excess Solar To Grid the array can go idle and not serve the house
    even though the string voltage is normal and no fault is reported. After switching
    back to Self Sufficiency the same load was served from the array again. So at 100%
    SoC only Self Sufficiency reliably lets PV power the house.
  * PACK CHARGING. Excess Solar To Grid exports the spill that Self Sufficiency simply
    discards.
  * PEAK. During an air-conditioner cycle in the peak window, Excess Solar To Grid let
    the share of the load covered by the battery fade as the cycle went on, while Self
    Sufficiency covered most of the load and covered more of it as the cycle went on. The
    fade came from the mode, not from an inverter limit or a low state of charge. The
    value per cycle is the avoided grid energy times the peak price.

Hence: Excess Solar To Grid only while the pack is still taking charge and the sun is
up; Self Sufficiency whenever the pack is full or the peak window is near. Peak wins over
everything, because its error is the expensive one.

HYSTERESIS is not optional. SoC sits at 99-100% for hours, and every config write costs
the unit 10-20 s of output while the grid takes the load, so a rule that chatters at the
boundary pays that repeatedly. Release well below the trigger, and make the pre-peak
switch EARLY so the blip lands off-peak rather than inside the expensive window.

HVAC PRE-POSITIONING. In Self Sufficiency the battery still starts a cycle behind: it
covers most of the load at minute 0 and only reaches its full share after several
minutes, so some grid power flows for the first few minutes of every compressor start.
That ramp-in lag is the entire residual leak. A schedule slot (Cmd 135, signed watts,
seen to fire on time and to override the plan window) set BEFORE the compressor lands is
the only lever that addresses it.

The trigger is the LOAD STEP in the unit's own telemetry, not the thermostat: the
thermostat collector polls every 300 s, and a 5-minute lag on a 9-minute median cycle is
useless, quite apart from being a cloud dependency in a system that is meant to run
without one. The thermostat signal is used for what it is actually good at: telling us
WHICH call is coming, so the slot is sized for cooling rather than for a gas furnace's
blower. The two draws below are example values; replace them with your own.

EVERYTHING HERE IS ADVISORY. These functions return decisions; they never write. The
controller logs them so the choices can be reviewed over real days before anything is
applied.
"""
from __future__ import annotations
import datetime as _dt

# The two modes, as the field pairs a Pomcube unit actually stores. The Pomcube codec owns
# them; they are named here too because this module's rules were written against them.
from solar_follower.drivers.pomcube.codec import (  # noqa: E402,F401
    SELF_SUFFICIENCY, EXCESS_SOLAR_TO_GRID, MODE_NAMES, mode_name)

FULL_SOC_PCT = 99.0          # "pack is full"; Bms.Soc reports whole percent only
FULL_RELEASE_PCT = 96.0      # hysteresis: only go back to export mode below this
PRE_PEAK_MARGIN_MIN = 10     # switch to Self Sufficiency this early, so the write's
                             # 10-20 s output blip lands OUTSIDE the peak window
MIN_PV_W = 300.0             # below this there is no spill worth exporting

# The HVAC draws below are example values; adjust them for your equipment. With a gas
# furnace a heat call is just the blower and is nearly free, so cooling is the whole
# prize. With a heat pump both draws are large.
HVAC_STEP_W = 2500.0         # a compressor start is a step of a few kW
COOL_DRAW_W = 3500.0         # example cooling draw
HEAT_DRAW_W = 800.0          # example heat draw (a furnace blower)
RAMP_COVER_MIN = 6           # the ramp-in lag is a few minutes
MIN_SLOT_W = 800.0           # a slot smaller than this is not worth the write: every
                             # config/timer write risks the unit's 10-20 s output blip,
                             # which on a few hundred watts costs more than it saves
SLOT_MINUTES = 15            # short, self-expiring slots: the timer lives ON THE UNIT,
                             # so a controller crash must not leave it discharging. A
                             # slot that expires on its own is the fail-safe.


def minutes_until_peak(tariff, now: _dt.datetime, horizon_min: int = 360) -> int | None:
    """Minutes until the next peak window opens, or None if none within the horizon.

    Walks the tariff rather than assuming a fixed start hour, so a rate change is a config edit --
    the same reason dispatch.py reads prices per interval instead of branching on a
    boolean. Returns 0 while already inside a peak window.
    """
    if tariff is None:
        return None
    if tariff.is_peak(now):
        return 0
    for m in range(1, horizon_min + 1):
        if tariff.is_peak(now + _dt.timedelta(minutes=m)):
            return m
    return None


def desired_mode(soc_pct: float, solar_w: float, minutes_to_peak: int | None,
                 current: dict | None = None) -> tuple[dict, str]:
    """The mode the unit should be in, with the reason. Never writes.

    `current` is the unit's own read-back, used only for hysteresis: once we are in
    Self Sufficiency because the pack filled, we stay there until SoC falls clearly
    below the trigger, rather than flapping while it hovers at 99-100%.
    """
    if minutes_to_peak is not None and minutes_to_peak <= PRE_PEAK_MARGIN_MIN:
        where = "in peak" if minutes_to_peak == 0 else f"peak in {minutes_to_peak} min"
        return (SELF_SUFFICIENCY,
                f"{where}: Self Sufficiency covers far more of the HVAC load than "
                f"Excess Solar To Grid, and export never beats self-use at peak")

    in_ss_now = mode_name(current) == "SELF_SUFFICIENCY"
    threshold = FULL_RELEASE_PCT if in_ss_now else FULL_SOC_PCT
    if soc_pct >= threshold:
        return (SELF_SUFFICIENCY,
                f"pack full ({soc_pct:.0f}% >= {threshold:.0f}%): in export mode the "
                f"array idles and the grid carries the house")

    if solar_w is not None and solar_w >= MIN_PV_W:
        return (EXCESS_SOLAR_TO_GRID,
                f"charging with {solar_w:.0f} W of sun: spill goes to the meter "
                f"instead of being curtailed away")

    return (SELF_SUFFICIENCY,
            "no spill to sell (dark or no surplus); default to the mode that serves "
            "the house")


def hvac_expected_draw_w(cooling: bool | None, heating: bool | None) -> float | None:
    """What the call about to land will draw, or None if no call is known.

    Cooling and heating are NOT interchangeable here: with a gas furnace a heat call is
    the blower alone (about 800 W in the example values) against a compressor's 3,500 W. Sizing a
    discharge slot for the wrong one is either a large export at the low export price or
    no help at all.
    """
    if cooling:
        return COOL_DRAW_W
    if heating:
        return HEAT_DRAW_W
    return None


def hvac_preposition(baseline_load_w: float, solar_w: float, soc_pct: float,
                     reserve_floor_pct: float, minutes_to_peak: int | None,
                     cooling: bool | None = None, heating: bool | None = None,
                     load_step_w: float | None = None) -> tuple[int | None, str]:
    """Watts the discharge slot should be set to, or None to do nothing, plus a reason.

    Negative watts = discharge (the unit's convention).
    """
    if minutes_to_peak is None or minutes_to_peak > 0:
        return None, "outside the peak window: the unit will not discharge anyway"
    if soc_pct <= reserve_floor_pct + 5.0:
        return None, (f"SoC {soc_pct:.0f}% is at/near the {reserve_floor_pct:.0f}% "
                      f"reserve floor: never force a discharge into the reserve")

    expected = hvac_expected_draw_w(cooling, heating)
    if expected is None and (load_step_w or 0) >= HVAC_STEP_W:
        expected = load_step_w          # no ecobee signal; the step itself is the size
    if expected is None:
        return None, "no HVAC call and no load step: nothing to pre-position for"
    if expected < HVAC_STEP_W:
        return None, (f"expected draw {expected:.0f} W is the gas furnace blower, not a "
                      f"compressor: not worth a write")

    # Cover what the grid would otherwise carry: the whole load, less whatever the sun
    # is already contributing. The slot is a FIXED setpoint, not load-following, so
    # overshoot exports at the export price what self-use is worth at the peak price -- size it to the load, and
    # let the unit's own dispatch handle the rest once it has ramped.
    target = max(0.0, baseline_load_w + expected - max(0.0, solar_w or 0.0))
    # NOTE the two thresholds are different questions and must not share a constant.
    # HVAC_STEP_W asks "is this a compressor start at all" -- a TRIGGER test on the
    # event. MIN_SLOT_W asks "is the grid's share big enough to be worth a write" -- a
    # SIZING test on the residual. Using the trigger value here declined to cover 2,091 W
    # of peak grid import merely because the sun happened to be carrying part of the load.
    if target < MIN_SLOT_W:
        return None, (f"only {target:.0f} W would fall to the grid "
                      f"({solar_w:.0f} W of sun): not worth the write")
    return (-int(round(target)),
            f"cover the {RAMP_COVER_MIN}-min ramp-in lag: {baseline_load_w:.0f} W base "
            f"+ {expected:.0f} W HVAC - {solar_w:.0f} W sun")
