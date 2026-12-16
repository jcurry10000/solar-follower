#!/usr/bin/env python3
"""Off-peak load following: stop buying the house baseline while the pack sits full.

THE LEAK. Outside the peak window the grid meter keeps supplying the house baseline while
the pack sits idle with a large amount of energy above its reserve floor. On the
installation where this was measured, the energy bought off-peak in the pre-dawn hours, in
daylight with the pack full and the array curtailed, and in the evening after the peak was
many times the energy bought during the peak window itself, even though the peak window is
where the price is highest. Overnight the pack also drifts down by a few state-of-charge
points through standby losses while the grid carries the house. The figures differ on every
installation, so measure yours with the logger before relying on any of this.

WHY THE UNIT WILL NOT DO THIS ITSELF. It does not discharge outside its own plan
window, at all, whatever the SoC (observed on one installation). A timer slot (Cmd 0x87/0x88) is
the only lever that makes it discharge outside that window, and a slot is a FIXED
setpoint: it does not load-follow. `prepos` uses it in event shots around a compressor.
This module uses it as a continuous controller -- one always-on slot, retargeted as the
house load moves -- which is what the flat overnight baseline actually needs.

WHAT MAKES THAT AFFORDABLE (measured on one installation):
  * A timer write costs NO OUTPUT. A Modify held the battery at +252 W across 35
    consecutive samples with the grid flat at 21-53 W. The 10-20 s dropout that
    setDeviceConfig causes is not a property of this command.
  * A Modify RETARGETS a live slot -- no delete/create pair. Retracking is one write.
  * The setpoint is delivered AC-side to ~1% (asked 500/1500/2500/3500, got
    504/1492/2480/3464 out of the terminals). Size to AC watts; no calibration factor.
  * The unit re-reads its schedule about every 15 s, so that is the response floor and
    there is no point deciding faster.

THE COST ASYMMETRY IS THE OPPOSITE OF prepos's, AND IT SETS THE ESTIMATOR.
Inside the peak window prepos sizes just OVER the house: under a slot the grid carries the
house above it, so an undershoot is bought at the peak import price while an overshoot is
exported at the (lower) export credit. Off-peak the arithmetic flips. With O the off-peak
import price and X the export credit, and X below O:
  * UNDER-cover by 1 kWh -> import it at O. The kWh stays in the pack and is spent later at
    a price of at least O, because the pack is nowhere near binding. The net cost is about
    zero; it is a timing difference, not a loss.
  * OVER-cover by 1 kWh -> export it at X and it is gone, against the O it was worth
    tonight. The net cost is about O - X per kWh, a real loss.
So overshoot is still the expensive mistake and undershoot is still nearly free -- but
the thing that produces overshoot here is not a bad guess, it is a NOISY LOAD.

WHY A MEDIAN IS NOT ENOUGH: SIZE ON A LOW QUANTILE. On one evening the house
load alternated 500 <-> 1950 W on every 15 s sample while the battery sat pinned at a
fixed 1689 W setpoint, exporting ~1.2 kW on half the samples. (Both load and grid move
together and the unit's own energy balance is consistent across the swing, so the load
really is oscillating; it is not a reading artefact.) Against a square wave like that:
  * the mean or median (~1200 W) exports ~700 W half the time      -> pays the loss
  * the 25th percentile (~500 W) covers the trough and lets the
    grid take the peaks                                            -> costs ~nothing
With the cost asymmetry above, the low quantile is simply the cheaper estimator, and on
a flat baseline -- the overwhelmingly common case overnight -- p25 and the median are
the same number, so it costs nothing to use it always.

THE ENERGY GATE, WHICH IS THE REAL ANSWER TO "DO NOT ROB THE EVENING".
A SoC threshold is the wrong shape: 90% means one thing in June and another in December.
What the pack actually owes is the NEXT peak window's net load, so that is what is
reserved -- from the same day-ahead forecast the LP plans against, but biased by
RESERVE_UPLIFT_Z rather than the LP's own. Borrowing the LP's 0.88 was the first version
of this and it was wrong by 2.6x; see that constant. Everything above the reserve, and
above the human-gated reserve floor, is spendable now.

AND IT IS DELIBERATELY COMPUTED ASSUMING ZERO SOLAR REFILL. The pack gets to keep the
whole next peak window's need even if tomorrow is completely overcast. That sounds
timid; run the numbers and it costs nothing at all. Available above the floor is
roughly a dozen kWh or more on the installation this was tuned on, the forecast peak need is a few
kWh and the overnight job is a few kWh as well. The
conservative assumption still leaves several kWh spendable, about twice what is wanted. So this module takes no forecast risk
on the refill: the forecast only ever SIZES the reserve, it never promises to replace it.

THE SECOND PRIZE, WHICH ARRIVES FOR FREE. Ending the night lower means the pack is not
full by 11:00, and a pack that is not full stops throttling the array. The MPPT backs
off at 100% SoC -- `tools/curtailment.py` put the loss at several kWh on each clear
day, on top of what is actually produced (one installation). Nothing here controls that directly;
it is a consequence of leaving room, and it should show up as more logged PV rather than
as anything this module can claim.

WHO OWNS THE LEVER. `prepos` and this module both write timer slots, and two slots
discharging at once would double-count straight into an export. The rule is one line:
PREPOS HAS PRIORITY. While prepos holds a cycle, this module stands down (deleting its
own slot first if it has one). Inside the peak window it stands down unconditionally --
there the unit's own dispatch load-follows natively (about 91% coverage on one installation) and prepos covers the
ramp-in, and a fixed setpoint on top of that could only overshoot. When this module runs
LIVE the caller also switches prepos's off-peak branch off entirely, because a continuous
follower already covers the compressor it was placed for, plus the baseline underneath it
that prepos ignores by design.

EVERYTHING HERE IS ADVISORY. `observe()` returns an Action; it never touches the device.
The caller decides whether to log it or apply it.
"""
from __future__ import annotations
import datetime as _dt
import statistics
from typing import NamedTuple

from solar_follower.adaptive.prepos import Action, SlotLedger, ORPHAN_GRACE_S

# --- sizing ---------------------------------------------------------------------------
SMOOTH_WINDOW_S = 90        # how much recent load the quantile is taken over. Six 15 s
                            # samples: long enough to ride out the 15 s square wave
                            # measured on one installation, short enough to follow a real step.
SIZE_QUANTILE = 0.25        # see the module docstring: the cost-asymmetry-correct
                            # estimator for a noisy load, identical to the median on a
                            # flat one.
SIZE_MARGIN = 0.95          # undershoot on purpose, same reason as prepos
MIN_SLOT_W = 100
# An earlier value of 200 W was too high. The deep-night baseline can be far lower than the
# evening one: on the installation this was tuned on, the hours from 00:15 to 08:00 ran at
# a typical load under 200 W, so that most
# samples fell under the 211 W that a 200 W floor needs after the 0.95 margin. The follower
# therefore switched itself off for most of the hours between midnight and dawn while the
# log looked healthy.
# 100 W is still above what the unit was seen delivering cleanly (it answered a 215 W ask
# with 252-295 W DC, about 1.2x, which is the DC-versus-AC conversion gap at these levels,
# not over-delivery) and it is under the measured 10th percentile. Below 100 W the
# unit's behaviour is UNMEASURED; if the delivered ratio in the digest starts drifting at the bottom end, that
# is where to look first.
CREATE_MIN_FRAC = 0.12      # with no slot held, one is created only when the shortfall is
                            # also this fraction of the house. See _size and PINNED_FRAC.
DAYLIGHT_DWELL_S = 600      # ...and for this long after a slot was withdrawn WITH THE SUN
DWELL_MIN_FRAC = 0.25       # UP, only when it is this fraction: readings that hover at a
DAYLIGHT_PV_W = 50.0        # threshold (+/-3% of noise is enough) otherwise buy a create
                            # and a delete every couple of minutes, and six hours of that
                            # is the day's write ceiling. A compressor start over an array
                            # it outruns is well past 25% and is not held up.
PINNED_FRAC = 0.975         # a slot the ARRAY ALONE is filling (PV at this fraction of it
                            # or more) is withdrawn: the pack is adding nothing, and at a
                            # full pack the slot is what holds the array to 95% of the
                            # house (found in review: above a 2.1 kW house the
                            # "is a slot wanted" test read its own 5% margin as a shortfall
                            # and the slot never went). CREATE_MIN_FRAC is the other half:
                            # 1 - 0.975 x 0.95 = 7.4% is the largest shortfall a pinned slot
                            # leaves, so a new one needs clearly more than that or the two
                            # would take turns. At night all of this is inert: PV is 0.
MAX_SLOT_W = 5000           # above a compressor plus a house, below the EV charger.
                            # (prepos's own ceiling is 6000; this one is lower, and the
                            # export probe is tied to it.)

# --- the energy gate ------------------------------------------------------------------
SOC_MARGIN_PCT = 5.0        # stay this clear of the human-gated reserve floor
RESERVE_MARGIN_FRAC = 0.25  # hold this much more than the forecast peak need
RESERVE_UPLIFT_Z = 0.17
# THE RESERVE NEEDS ITS OWN FORECAST BIAS, NOT THE LP's. Policy.load_forecast_uplift_z is
# 0.88 because the LP's mistake is lopsided (about 4.2:1 on the tariff it was tuned on):
# arriving at the peak short costs the full arbitrage margin, arriving over costs only a
# round trip, which puts the cost-minimising forecast near the 81st percentile. THIS
# decision is much less lopsided. With O the off-peak price and P the peak price:
#   * under-reserve 1 kWh -> spent overnight saving O, re-bought at peak P: a loss of P - O
#   * over-reserve 1 kWh  -> not spent, so that kWh was bought off-peak at O instead, and
#                            the pack it stayed in was reaching 100% and throttling the
#                            array anyway: a forgone O
# On the tariff this was tuned on the ratio of those two costs is about 1.30:1, so the
# cost-minimising forecast is near the 57th percentile, z=0.17. Measured on one
# installation over five days, forecasts made at 10:00 against the peak window that
# actually happened (kWh of net load): z=0.88 predicted 7.8 against an actual 3.0, which
# is 2.6 times too much and would leave a pack that ends the peak at 77-91% almost nothing
# to spend. z=0 predicted 3.8 and z=0.17 predicted 4.4. The base profile was fine; it was
# the borrowed uplift that was wrong. Tuned on one installation; adjust for yours.
# The one day z=0.17 under-called (3.0 forecast, 4.0 actual) is harmless here, because the
# gate only binds at low SoC.
NO_FORECAST_RESERVE_KWH = 8.0
# Deliberately between the typical and the worst case, not at either end. Recent peak
# windows drew a few kWh; the worst logged was about 13 kWh. Reserving 13 would mean the
# follower never runs without a forecast; reserving 3 would mean a forecast outage on a
# hot day could eat the evening. 8 kWh degrades a forecast outage to "do less", which is
# the failure everyone can live with.

# --- write pacing ---------------------------------------------------------------------
SLOT_MAX_S = 900            # slots self-expire: a controller that dies must not leave
                            # the unit discharging on a stale schedule. 15 min at ~600 W
                            # is ~0.15 kWh of stranded discharge -- cheap insurance.
RENEW_MARGIN_S = 120        # renew a slot this long before it would expire
MIN_WRITE_GAP_S = 60        # pacing floor for RESIZES (the device's own limiter is 30 s)
RESIZE_DEADBAND_W = 250.0   # (100 W with the burst options on) leave a slot alone unless the target really moved. NOT
                            # prepos's 700 W, which is sized for compressor steps and
                            # would never fire against a 400-900 W baseline.
# --- burst options (--follow-burst; every constant below is read only when they are on) ---
# Evidence for each figure is a replay of many logged nights from one installation (see
# tools/follow_replay.py). All of them are off unless the Follower is built with
# burst=True, so a Follower without it behaves as it did before.
BURST_RESIZE_DEADBAND_W = 100.0
# Resize deadband with the burst options on. The replay compared 250, 150 and 100 W:
# 100 W gave the best result in both the `held` and `refill` variants, residual import
# fell by 0.02 to 0.03 kWh per night and writes rose by about 3 per night. Below 100 W was
# not tried, because the unit's delivery below 100 W is unmeasured (see MIN_SLOT_W).
BURST_SMOOTH_WINDOW_S = 45
# Smoothing window with the burst options on, instead of SMOOTH_WINDOW_S. In the replay a
# 45 s window alone improved the result in both variants.
BURST_SAMPLES = 3
# The burst target is taken from the lowest of this many newest samples. The lowest of
# three is deliberately a low estimator: a 500 and 1950 W square wave has
# a lowest-of-three near 500 W, so the slot stays at the trough and does not export.
BURST_STEP_W = 400
# A burst is declared when that lowest value, times SIZE_MARGIN, exceeds the slow target
# by at least this many watts. 400 W is half of the 800 W grid level that the replay used
# to define a burst.
BURST_WRITE_GAP_S = 32
# An upward resize in a burst may follow the previous write after this many seconds
# instead of MIN_WRITE_GAP_S. It is the unit's own 30 s write floor
# (solar_follower.drivers.pomcube.protocol.SET_TIMER_MIN_INTERVAL_S) plus 2 s. The gap is measured on the
# logger row timestamps, not on the wall-clock time at which each write is really sent, so
# two writes can still land under 30 s apart. The client's rate limiter then refuses one;
# apply_slot_action treats that as "not sent", counts nothing, and the next sample proposes
# it again. The replay of a 30 s gap had no write refused by the floor, but the replay
# measures time on the same row timestamps and so does not prove the live path never trips.
POST_PEAK_GUARD_S = 600
# The reserve is refreshed on the caller's slow (300 s) tick. For the minutes between a
# peak window ending and the next refresh, the figure in hand is still the TAIL of the
# window that just ended -- a few hundred Wh, a floor around 27% -- not what the pack owes
# tomorrow evening, and a slot could be created against it. So for this long after a peak
# window ends the follower stands down unless the reserve was computed after it ended.
MAX_WRITES_PER_DAY = 200
# A RUNAWAY GUARD, not a budget. A slot renewed every ~13 minutes across a 10-hour night
# is ~46 writes on its own before a single resize, and every one of them is free in
# output terms (measured on one installation). Set clear of a busy night; the per-sub-tick storm this
# exists to stop would be ~2,400 writes overnight at 15 s.

# --- export when full --------------------------------------------
# A full pack throttles the array to the house load. A slot sized just above what the
# array is making releases it: the array runs at its full output, the surplus is exported
# and the pack supplies only the headroom. Measured on one afternoon: array on 100% of
# samples, 3.07 kWh solar, 2.55 kWh exported, 0 imported, 0.25 kWh out of the pack.
# Off unless Policy.export_when_full is set. Every number below is a CONVENTION taken from
# that one afternoon's test unless it says otherwise; none has been tuned.
EXPORT_START_SOC = 99.0     # CONVENTION: "full" for the purpose of STARTING. The throttle
                            # was measured at a reading of 100%.
EXPORT_STOP_SOC = 96.0      # CONVENTION: once exporting, carry on down to here. The
                            # measured run went 100% -> 97% in 69 minutes and the pack does
                            # not refill near the top, so without the
                            # gap between these two the branch would stop within minutes.
EXPORT_MIN_SUN_WM2 = 200.0  # CONVENTION: below this shortwave irradiance the sun is not
                            # "up" for this purpose. Not measured.
EXPORT_STOP_LEAD_S = 1200   # CONVENTION: be out of the way this long before a peak window.
EXPORT_PROBE_W = 5000       # the first slot: above anything the array makes (it peaks
                            # near 3.9 kW AC), so the array can ramp to whatever the sun
                            # gives. Measured on one installation at 5000 W.
EXPORT_PROBE_S = 60         # CONVENTION: the array needs time to ramp, so the probe is
                            # not resized until it has stood this long.
EXPORT_SAMPLES = 5          # the array, the house and the pack are each the median of
                            # the last this-many samples: 60 s at the 15 s cadence.
EXPORT_MIN_SAMPLES = 3      # ...and nothing is decided on fewer (a restart, a gap in the
                            # ticks: one 0 W reading is not "the array is making 0 W").
EXPORT_HIST_S = 300         # ...none of them older than this, so a 60 s logger cadence
                            # still gives the pack backstop its three samples.
EXPORT_PV_WINDOW_S = 60     # how long a write is given to show in those medians.
EXPORT_HEADROOM_W = 250     # the slot sits this far above the array's output.
EXPORT_MIN_W = 1500         # CONVENTION: the smallest export slot. An array too weak for
                            # it ENDS the export; the slot is never clamped up to this (a
                            # 1500 W slot over a 300 W array is the pack exporting 1.2 kW).
EXPORT_COVER_TOL_W = 150    # CONVENTION. Entering needs the array to be covering the
                            # house to within this: a throttled array reads about the
                            # house load. An array well short of the house is short of
                            # sun (or in a cut-out), and a probe would release nothing.
EXPORT_MAX_CHARGE_W = 200   # CONVENTION. Entering needs the pack to have stopped taking the
                            # sun: charging at no more than this, on the median and on
                            # the newest sample. A throttled full pack read between +85
                            # and -128 W; on another day a pack reading 99-100% was
                            # still taking 500-3300 W for an hour and a half. Whatever
                            # charge is given up by entering is a cost on top of the
                            # headroom, so this is kept well under the headroom itself.
EXPORT_MIN_SURPLUS_W = 800  # CONVENTION, from the prices: the pack gives the headroom
                            # (about 250 W of energy valued at the off-peak import price)
                            # to export the array's surplus over the house at the export
                            # credit. Break-even was a surplus of about 700 W on the tariff
                            # this was tuned on; under this the export is left.
EXPORT_MIN_SURPLUS_BINDING_W = 1800     # CONVENTION, same arithmetic at the peak price:
                            # used when the evening is forecast to need the whole pack.
                            # Under it the export would lose money that day.
EXPORT_THIN_S = 900         # CONVENTION: once sized, a thin surplus has to last this
                            # long to end the export. A compressor run or a passing cloud
                            # is shorter, and leaving for one costs the rest of the day
                            # (the pack is under EXPORT_START_SOC by then). What a
                            # compressor start does under a slot is NOT TESTED on the unit.
EXPORT_MAX_WEAK_LEAVES = 2  # CONVENTION: that many probes that found nothing worth
                            # exporting, then no more export today (a weak array under an
                            # optimistic irradiance row would otherwise buy a probe every
                            # EXPORT_WEAK_REENTRY_S). Only what a PROBE found counts: a leave
                            # later on, for a thin surplus that lasted, does not.
EXPORT_PROBE_MIN_SAMPLES = 2    # ...and until this many samples were taken under it.
EXPORT_PROBE_SLOT_S = 180   # a probe is written to end this soon. It is replaced after
                            # EXPORT_PROBE_S; if that follow-up is lost, 5 kW must not
                            # stand for SLOT_MAX_S (0.5-1.1 kWh out of the pack).
EXPORT_SLOT_S = 420         # a sized export slot runs this long, not SLOT_MAX_S: it is
                            # 2-4 kW where a house slot is a few hundred watts, and a
                            # controller that stops ticking leaves it standing.
EXPORT_MAX_BATTERY_W = 600.0    # CONVENTION: a sized slot should cost the pack about the
                            # headroom (0.25 kWh in 55 min, about 270 W, on one installation). A median above
                            # this means the array is not making what the slot assumes.
EXPORT_SETTLE_S = 30        # battery samples this soon after a write are not judged: the
                            # unit re-reads its schedule about every 15 s.
EXPORT_REENTRY_S = 300      # after an export slot goes, for any reason, and after a
                            # controller start, no new probe for this long. It was 1800 s,
                            # a convention never measured; a 90 s cloud once ended the
                            # export through the 600 W backstop and the 30 min wait gave
                            # up an estimated 1.5 kWh of export (30 min at about 3 kW, not
                            # measured) to save a probe that costs the pack about
                            # 0.02-0.05 kWh. Broken cloud is still bounded by
                            # EXPORT_MAX_PROBES a day.
EXPORT_WEAK_REENTRY_S = 1800    # ...except after a probe found nothing worth exporting (a
                            # weak leave): two of those end the day, and with 300 s both
                            # can fall under one cloud bank and lose a clear afternoon.
EXPORT_SATURATED_FRAC = 0.975   # the array is "at" its slot from this fraction of it. The
                            # unit delivered 98.97-100.8% of a setpoint (measured on one installation:
                            # 504/1492/2480/3464 for 500/1500/2500/3500); a slot sized
                            # "pv + 250" leaves the array at 83-95% of it.
EXPORT_SATURATED_TICKS = 2  # ...on this many sub-ticks running, so one noisy median is
                            # not a reason to move the slot.
EXPORT_GROW_STEP_W = 300    # CONVENTION: an array at its slot is first given this much
                            # more. (Ordinary sizing cannot do it: a capped array reads
                            # ~1% under its slot, so "pv + headroom" never clears the
                            # resize deadband.) If it fills that too, the slot is what is
                            # holding it down, and it is probed again.
EXPORT_MAX_PROBES = 5       # CONVENTION: probes a day, the first included -- every one,
                            # whatever caused it. Then no more export today. Broken cloud
                            # is a net loss (simulated, not measured).
# --- ride at the array (Policy.export_ride_array, off by default) ---
# A sized slot at pv + EXPORT_HEADROOM_W costs the pack about 200 W the whole time
# (a median near 200 W over several days on one installation), and on two of those days that
# drained the pack to the 95 % at which the export stops, 25 minutes before it would have
# stopped anyway. Riding sizes the slot on what the PACK gives instead: a pack giving
# nothing means the slot may be holding the array down, so the slot goes up a step;
# a pack giving more than RIDE_HIGH_W means the slot is above what the array
# makes, so it comes down by the excess. Only after the probe; the probe and its first
# sizing are unchanged. None of these numbers has run on the unit.
RIDE_UP_AT_W = 0.0          # step up only when the pack reads this or less. The first
                            # figures, step up under 100 W and down over 150 W, swung up
                            # and down: the pack reading moves in steps of about 42 W and
                            # 127 W was the only reading inside that band, so a replay of
                            # four days reached the 80-write export ceiling by early
                            # afternoon. A step up from a pack reading of 85 W did not
                            # raise the array at all.
RIDE_HIGH_W = 250.0         # over this, step down
RIDE_AIM_W = 125.0          # a step down aims here
RIDE_STEP_W = 100           # CONVENTION: one step up
RIDE_REPROBE_AFTER = 3      # CONVENTION: this many steps up in a row with the pack still
                            # at or under RIDE_UP_AT_W means the array can make far more
                            # than the slot (a cloud has passed): probe again at EXPORT_PROBE_W, as
                            # the pv + headroom sizing does, within EXPORT_MAX_PROBES.
RIDE_UP_RUN_S = 120         # steps up count as "in a row" only when each comes within
                            # RIDE_UP_GAP_S + this of the write before it: a sun rising
                            # slowly over an hour is not a passing cloud. 120 s, so that
                            # at a 60 s logger cadence (first decision ~165 s after a
                            # write) steps can still be in a row.
RIDE_UP_GAP_S = 90          # CONVENTION: at most one step up this often. A step down is
                            # paced by the 30 s settle and three samples, about 60 s at
                            # the 15 s cadence. Each step is a write: 3.5 h at one step
                            # every 90 s would be 140 writes, so the export's write
                            # ceiling below
                            # still ends the day's export if the pack never settles.
EXPORT_MAX_WRITES_PER_DAY = 80  # the export's own share of MAX_WRITES_PER_DAY, so a bad
                            # afternoon cannot use up what the night's house slot needs.
                            # A 3 h export renews ~36 times at EXPORT_SLOT_S.


def _none(reason: str) -> Action:
    return Action("none", None, None, None, None, reason)


def _quantile(values: list[float], q: float) -> float:
    """Nearest-rank quantile. Deliberately not statistics.quantiles: that needs n >= 2
    and interpolates, and this is called with one or two samples right after a restart."""
    if not values:
        raise ValueError("no values")
    s = sorted(values)
    i = int(q * (len(s) - 1))
    return s[i]


def peak_need_kwh(steps, tariff) -> "float | None":
    """peak_reserve_kwh's number, or None when it would have been the fallback. For
    callers that must tell a forecast from the absence of one (the pre-peak top-up
    never grid-charges on a guess)."""
    if not steps or tariff is None:
        return None
    if not any(tariff.is_peak(_dt.datetime.fromtimestamp(s.ts)) for s in steps):
        return None
    return peak_reserve_kwh(steps, tariff, None)[0]


def peak_reserve_kwh(steps, tariff, now: _dt.datetime) -> tuple[float, str]:
    """kWh the pack must still hold to carry the NEXT peak window without the grid.

    `steps` are forecast.Step (ts, dt_h, load_kw, solar_kw) -- the same day-ahead
    forecast the LP plans against, but the caller is expected to have built them with
    RESERVE_UPLIFT_Z rather than the policy's load_forecast_uplift_z. See that constant:
    the LP's 0.88 is tuned to a 4.2:1 asymmetry this decision does not have, and using it
    here over-reserves by 2.6x against the peak windows that actually happened.

    Returns (kwh, why). Sums the net load -- load less solar, floored at zero -- across
    the first peak window found in the horizon, then adds RESERVE_MARGIN_FRAC. With no
    forecast to work from, falls back to NO_FORECAST_RESERVE_KWH and says so.
    """
    if not steps or tariff is None:
        return NO_FORECAST_RESERVE_KWH, "no forecast yet -- holding the fallback reserve"
    total = 0.0
    seen_peak = False
    for s in steps:
        when = _dt.datetime.fromtimestamp(s.ts)
        if tariff.is_peak(when):
            seen_peak = True
            total += max(0.0, s.load_kw - s.solar_kw) * s.dt_h
        elif seen_peak:
            break                       # the first whole peak window is the one we owe
    if not seen_peak:
        return NO_FORECAST_RESERVE_KWH, ("no peak window in the forecast horizon -- "
                                         "holding the fallback reserve")
    kwh = total * (1.0 + RESERVE_MARGIN_FRAC)
    return kwh, (f"next peak window forecast at {total:.1f} kWh net, reserving "
                 f"{kwh:.1f} kWh with a {RESERVE_MARGIN_FRAC:.0%} margin")


class Follower(SlotLedger):
    """One continuous off-peak slot, retargeted as the house load moves.

    Stateful for the same reason prepos is: "do I already hold a slot, and is the
    target far enough from it to be worth a write?" cannot be answered from one sample,
    and that distinction is the whole difference between a controller and a write storm.
    """

    def __init__(self, tariff, reserve_floor_pct: float, capacity_kwh: float,
                 max_writes: int = MAX_WRITES_PER_DAY, export_when_full: bool = False,
                 export_ride_array: bool = False, burst: bool = False):
        self.tariff = tariff
        # The burst options (BURST_*): a 45 s smoothing window, a 100 W resize deadband,
        # and a faster upward resize when the load steps up and stays up. House-slot path
        # only; the export branch never reads them.
        self.burst = bool(burst)
        self._burst_now = False             # the last _size() answer came from a burst
        self.reserve_floor_pct = reserve_floor_pct
        self.capacity_kwh = capacity_kwh
        self.max_writes = max_writes
        # Policy.export_when_full. Off: nothing in the export branch runs.
        self.export_when_full = bool(export_when_full)
        # Policy.export_ride_array: size a settled export slot on the pack (RIDE_*).
        self.export_ride_array = bool(export_ride_array)
        # True while the Action observe() last returned came from the export branch, so
        # note_write() can mark the slot it lands on as an export slot. An Action carries
        # no purpose of its own, and the caller reports a write straight after observe().
        # "probe", "reprobe", "size", "grow" or "ride_up" -- which kind of export write --
        # else None.
        self._proposing_export: "str | None" = None
        self._export_writes = 0             # today's export creates and modifies
        self._export_probes = 0             # today's probes, sent, landed or not
        self._export_weak_leaves = 0        # today's "not worth it" leaves
        self._export_blocked_until = 0.0    # no re-entry before this (epoch seconds)
        self._export_block_why = ""
        self._export_stopped_why: "str | None" = None    # set: no more export today
        # A start knows nothing of today's probes or of a latch the last process held,
        # so it begins latched. Consumed by the first observe().
        self._export_startup_latch = True
        self._now_ts = 0.0                  # the sample observe() is deciding on
        self._daylight_dwell_until = 0.0    # see DAYLIGHT_DWELL_S
        self._export_block_now: "str | None" = None     # observe()'s export_block
        # (ts, load_w, solar_w, battery_w or None), + = discharge; EXPORT_HIST_S of it.
        self._exp_hist: list[tuple] = []
        self._hist: list[tuple[float, float, float]] = []   # (ts, load_w, solar_w)
        self._slot: dict | None = None
        self._writes = 0
        self._day = None
        self._ticks = 0
        self._last_floor_pct: float | None = None
        self._last_stacked_pct: float | None = None
        self._last_reason = "not started"
        # The reserve the gate is stacked on: the policy floor, or the discharge floor
        # the strategy last wrote when that is higher. See observe().
        self._reserve_now = float(reserve_floor_pct)
        self._init_ledger()

    def _held(self):
        if self._slot:
            return self._slot["timer_id"], self._slot.get("end_ts")
        return None

    # -- introspection for the heartbeat -----------------------------------------------
    @property
    def writes_used(self) -> int:
        return self._writes

    @property
    def slot(self) -> dict | None:
        return dict(self._slot) if self._slot else None

    @property
    def ticks_seen(self) -> int:
        return self._ticks

    @property
    def last_reason(self) -> str:
        """Why the last observe() decided what it did (the heartbeat's "last:" text)."""
        return self._last_reason

    def status(self, now: _dt.datetime) -> str:
        """One line for the heartbeat. Exists for the same reason prepos's does: this
        path is silent unless it writes, so a stalled fast loop and a quiet night look
        identical in the log, and overnight is exactly when nobody is watching."""
        where = "peak" if (self.tariff and self.tariff.is_peak(now)) else "off-peak"
        if not self._slot:
            state = "no slot"
        elif self._slot.get("delete_pending"):
            # Not "holding": a delete went out and was not confirmed, so what the unit is
            # doing with this slot is not known.
            state = f"withdrawing a {self._slot['watts']} W slot (delete not confirmed)"
        elif self._slot.get("export"):
            state = f"exporting {self._slot['watts']} W"
        else:
            state = f"holding {self._slot['watts']} W"
        if self._orphans:
            state += f", {len(self._orphans)} unconfirmed slot(s) being withdrawn"
        floor = ("--" if self._last_floor_pct is None
                 else self._floor_text(self._last_floor_pct, self._last_stacked_pct))
        return (f"{where}, {state}, floor {floor}, "
                f"{self._writes}/{self.max_writes} writes today, "
                f"{self._ticks} sub-ticks, last: {self._last_reason}")

    def seed(self, rows) -> None:
        """Backfill the smoothing window from the logger: [(ts, load_w, solar_w)].

        Without this a restart sizes its first slot off one sample, which is exactly the
        noise this module's estimator exists to reject -- and `Restart=always` means
        restarts happen. Seeds only when empty, so it is safe on the hot path.
        """
        if self._hist or not rows:
            return
        self._hist = sorted((float(ts), float(l), float(s or 0.0))
                            for ts, l, s in rows if l is not None)
        if self.export_when_full:
            self._exp_hist = [r + (None,) for r in self._hist]

    def note_write(self, action: Action, ok: bool = True) -> None:
        """Record what the caller actually did, so the budget counts real device writes.

        A failed write still counts: the packet went out, and retrying for free on every
        failure would leave no ceiling at all on a bad night.

        SHADOW CALLS THIS TOO, with ok=True -- the question a shadow run exists to answer
        is how many writes a real night would produce, and a shadow that did not advance
        its own state would re-propose the same create on every sub-tick.
        """
        if not action.is_write:
            return
        self._writes += 1
        exp = self._proposing_export if action.kind != "delete" else None
        was_export = self._slot is not None and bool(self._slot.get("export"))
        if exp:
            self._export_writes += 1
            if exp in ("probe", "reprobe"):
                self._export_probes += 1    # sent is spent: a probe that failed counts
        if action.kind == "create":
            if ok:
                self._slot = {"timer_id": action.timer_id, "watts": action.watts,
                              "end_ts": action.end_ts, "last_write_ts": action.start_ts}
                if exp:
                    # An export slot, and when its probe was written. A house-load slot
                    # carries none of these keys. held_ids() reads only timer_id and
                    # end_ts, so what is persisted for a restart is unchanged.
                    self._slot.update({"export": True, "probing": True,
                                       "probe_ts": action.start_ts})
            else:
                self._slot = None
                if exp:
                    self._latch_export("a probe could not be confirmed")
                # Not verified -- but if the transport handed back an id, packets went
                # out and the slot may be live with nobody managing it. Hand it to the
                # ledger so the caller withdraws it.
                self.add_orphan(action.timer_id, action.end_ts)
        elif action.kind == "modify":
            if ok:
                self._slot.update({"watts": action.watts, "end_ts": action.end_ts,
                                   "last_write_ts": action.start_ts})
                if exp in ("probe", "reprobe"):
                    # A house-load slot retargeted to the probe, or an export slot
                    # probing again: an export slot, probing, from this write on.
                    self._slot.update({"export": True, "probing": True, "sat_n": 0,
                                       "probe_ts": action.start_ts, "ride_ups": 0})
                    # A slot this module just rewrote is not one it is withdrawing.
                    self._slot.pop("delete_pending", None)
                elif exp in ("size", "grow", "ride_up"):
                    # "grew": the last write was a step up for an array at its slot.
                    # "ride_ups": steps up in a row while riding (RIDE_REPROBE_AFTER).
                    self._slot.update({"probing": False, "sat_n": 0,
                                       "grew": exp == "grow",
                                       "ride_ups": ((self._slot.get("ride_ups") or 0) + 1
                                                    if exp == "ride_up" else 0)})
            elif self._slot is not None:
                # A Modify that cannot be verified means the slot is no longer known to
                # be what the state says: it may have vanished (expired while the loop
                # was blocked, removed in the app, unit reboot) or be holding either
                # setpoint. Keeping it in state re-sent the Modify every sub-tick until
                # the daily ceiling while the heartbeat said "holding". Stop tracking it,
                # have it withdrawn, and let the next sub-tick start clean.
                ends = [e for e in (self._slot.get("end_ts"), action.end_ts)
                        if e is not None]
                self.add_orphan(self._slot["timer_id"], max(ends) if ends else None)
                self._slot = None
                if exp or was_export:
                    self._latch_export("an export slot's rewrite could not be confirmed")
        elif action.kind == "delete":
            if ok:
                self._slot = None
                if was_export:
                    # However it went -- a hold, the peak, prepos, the energy floor or
                    # the export's own leave -- the next one is a fresh 5 kW probe.
                    self._latch_export("the export slot was withdrawn "
                                       f"({action.reason[:80]})")
            elif self._slot is not None:
                # A delete that did NOT land keeps the slot in state, so the next
                # sub-tick asks again rather than forgetting a slot that is still
                # discharging the pack. Deletes are exempt from the write ceiling for
                # the same reason.
                self._slot["delete_pending"] = True

    def _latch_export(self, why: str) -> None:
        """No new probe for EXPORT_REENTRY_S from the sample in hand. A latch already
        running keeps its own reason and is not shortened."""
        until = self._now_ts + EXPORT_REENTRY_S
        if self._now_ts >= self._export_blocked_until:
            self._export_block_why = why
        self._export_blocked_until = max(self._export_blocked_until, until)

    def note_unsent(self, action: Action) -> None:
        """The caller could not send `action` at all (rate-limited): no packet left, so
        nothing is counted and nothing changes -- the next sample proposes it again."""
        if action.kind == "delete" and self._slot is not None:
            # ...including the ONE delete a ran-out export slot is owed (see _export).
            self._slot.pop("ran_out", None)

    # -- the decision ------------------------------------------------------------------
    def observe(self, now: _dt.datetime, load_w: float, solar_w: float, soc_pct: float,
                reserve_kwh: float, prepos_busy: bool = False,
                hold: str | None = None, live_floor_pct: float | None = None,
                reserve_ts: float | None = None,
                sun_wm2: float | None = None,
                battery_w: float | None = None,
                hold_allows_export: bool = False,
                export_block: str | None = None) -> Action:
        """`live_floor_pct` is the discharge floor the strategy tick last WROTE to the
        unit (OnGridLoadStopDSGSOC, in percent). A slot discharges regardless of that
        floor, so the gate has to honour it itself; the higher of it and the policy
        reserve is what the margin and the peak reserve are stacked on.

        `reserve_ts` is when `reserve_kwh` was computed (epoch seconds). None means the
        caller does not track it and the post-peak guard is off (replays, older tests);
        the live controller always passes it. See POST_PEAK_GUARD_S.

        `sun_wm2` is the latest FRESH shortwave irradiance in W/m2, None when unknown.
        Only the export branch reads it, and with None that branch does not run.

        `battery_w` is the pack's measured power in W, + = discharge, None when the
        sample has none. Only the export branch reads it, and it does not run on None.

        `hold_allows_export`: this `hold` stops house-load slots but not an export slot
        (the caller sets it for "the top-up is finished" and for nothing else).

        `export_block`: why the export branch must not run at all right now, or None.
        """
        if load_w is None or soc_pct is None:
            # A row with no house load or no state of charge cannot be sized or gated.
            # Decide nothing, write nothing, and leave the window untouched.
            self._last_reason = "no load or SoC reading in the sample -- deciding nothing"
            return _none(self._last_reason)
        ts = now.timestamp()
        self._proposing_export = None
        self._ticks += 1
        self._record(ts, load_w, solar_w)
        self._now_ts = ts
        self._burst_now = False             # set again only by _size() on the house path
        self._export_block_now = export_block
        if self.export_when_full:
            if self._export_startup_latch:
                self._export_startup_latch = False
                self._latch_export("the controller started in the last "
                                   f"{EXPORT_REENTRY_S // 60} min")
            self._exp_hist.append((ts, float(load_w), float(solar_w or 0.0),
                                   None if battery_w is None else float(battery_w)))
            self._exp_hist = [r for r in self._exp_hist if r[0] >= ts - EXPORT_HIST_S]
        if self._day != now.date():
            self._day, self._writes = now.date(), 0
            self._export_writes = self._export_probes = self._export_weak_leaves = 0
            self._export_stopped_why = None
        reserve = float(self.reserve_floor_pct)
        if live_floor_pct is not None:
            reserve = max(reserve, float(live_floor_pct))
        self._reserve_now = reserve

        act = self._decide(ts, now, soc_pct, reserve_kwh, prepos_busy, hold, reserve_ts,
                           sun_wm2, battery_w, hold_allows_export)
        self._last_reason = act.reason
        return act

    def _decide(self, ts, now, soc_pct, reserve_kwh, prepos_busy, hold=None,
                reserve_ts=None, sun_wm2=None, battery_w=None,
                hold_allows_export=False) -> Action:
        # 0. The strategy tick is holding or charging the pack (top-up, FILL, EV hold).
        #    A discharge slot against a grid charge is a round trip paid for nothing.
        #    One hold does not stop the EXPORT branch: "the top-up is finished, keep it
        #    for the peak". A full pack under that hold throttles the array like any
        #    other full pack, and an export slot keeps the pack within a few points of
        #    full, which is what the hold is for.
        export_through_hold = bool(hold and hold_allows_export and self.export_when_full)
        if hold and not export_through_hold:
            return self._stand_down(hold)
        # 1. The peak window is not ours. The unit's own dispatch load-follows there at
        #    ~91% coverage and prepos covers the ramp-in; a fixed setpoint on top could
        #    only overshoot into an export.
        if self.tariff is not None and self.tariff.is_peak(now):
            return self._stand_down("inside the peak window -- the unit's own dispatch "
                                    "and prepos have it")
        # 2. prepos owns the lever whenever it is mid-cycle. Two slots discharging at
        #    once double-count straight into an export.
        if prepos_busy:
            return self._stand_down("pre-positioning is covering a cycle -- it has "
                                    "priority on the slot")

        # 3a. Export when full. BEFORE the energy gate, on purpose: if the array can charge
        #     the pack enough, the rest is sold to the grid. The gate below exists so a slot does not SPEND what the peak
        #     needs; an export slot holds the pack at EXPORT_STOP_SOC or above, so there
        #     is nothing left for the gate to protect -- and on a hot day, when the
        #     reserve alone is the whole pack, the gate used to mean a full pack sat
        #     throttling the array all afternoon (on one installation, 5.2 kWh not
        #     generated and 4.7 kWh bought while full and sunny on such a day). None means "not exporting": carry on.
        if self.export_when_full:
            # (The floor is worked out here as well only so the heartbeat shows it
            # while exporting; with the switch off this block does not exist.)
            stacked = self._stacked_floor_pct(reserve_kwh)
            self._last_floor_pct, self._last_stacked_pct = min(100.0, stacked), stacked
            act = self._export(ts, now, soc_pct, sun_wm2, reserve_kwh, battery_w)
            if act is not None:
                return act
            if hold:
                return self._stand_down(hold)

        # 3. The energy gate. What the pack owes the next peak window is reserved before
        #    a house-load slot is allowed to spend a watt-hour of it.
        if reserve_ts is not None and self._reserve_predates_peak_end(now, reserve_ts):
            return self._stand_down(
                f"a peak window ended in the last {POST_PEAK_GUARD_S // 60} min and the "
                f"{reserve_kwh:.1f} kWh reserve was computed before it did -- waiting "
                f"for the next refresh")
        stacked = self._stacked_floor_pct(reserve_kwh)
        floor_pct = min(100.0, stacked)
        self._last_floor_pct, self._last_stacked_pct = floor_pct, stacked
        if soc_pct <= floor_pct:
            what = ("discharge floor the strategy set"
                    if self._reserve_now > self.reserve_floor_pct else "reserve")
            return self._stand_down(
                f"SoC {soc_pct:.0f}% is at or below the "
                f"{self._floor_text(floor_pct, stacked)} floor "
                f"({self._reserve_now:.0f}% {what} + {SOC_MARGIN_PCT:.0f}% margin "
                f"+ {reserve_kwh:.1f} kWh held for the next peak)")

        # 4. What would it take to cover the house right now, PV first?
        want, why = self._size()
        if want is None:
            return _none(why)
        pv = statistics.median(max(0.0, s) for _, _, s in self._hist)
        if want < MIN_SLOT_W:
            if self._slot is not None and pv > DAYLIGHT_PV_W:
                self._daylight_dwell_until = ts + DAYLIGHT_DWELL_S
            return self._stand_down(f"only {want} W would fall to the grid -- "
                                    f"under the {MIN_SLOT_W} W floor ({why})")
        if self._slot is not None and (self._slot["watts"] or 0) > 0:
            if pv >= PINNED_FRAC * self._slot["watts"]:
                self._daylight_dwell_until = ts + DAYLIGHT_DWELL_S
                return self._stand_down(
                    f"the array alone ({pv:.0f} W) is filling the "
                    f"{self._slot['watts']} W slot -- the pack adds nothing and the "
                    f"slot may be what is holding the array down")

        if self._slot is None:
            if self._orphans:
                return _none(f"{len(self._orphans)} slot(s) written but never confirmed "
                             f"are still being withdrawn -- not stacking a new one on top")
            if not self._budget_left():
                return _none(f"write ceiling reached ({self._writes}/{self.max_writes} "
                             f"today) -- leaving the house on the grid")
            start = int(ts)
            return Action("create", want, None, start, start + SLOT_MAX_S,
                          f"covering {want} W of house off the pack ({why}); "
                          f"SoC {soc_pct:.0f}% over a {floor_pct:.0f}% floor")
        return self._maybe_resize(ts, want, why, house=True)

    # -- internals ---------------------------------------------------------------------
    def _stand_down(self, reason: str) -> Action:
        """Give the lever back. Deletes first if we are holding a slot, so the pack is
        never left discharging to a schedule this module has stopped managing."""
        if self._slot is not None:
            return Action("delete", None, self._slot["timer_id"], None, None, reason)
        return _none(reason)

    def _record(self, ts: float, load_w: float, solar_w: float) -> None:
        self._hist.append((ts, float(load_w), float(solar_w or 0.0)))
        cutoff = ts - (BURST_SMOOTH_WINDOW_S if self.burst else SMOOTH_WINDOW_S)
        self._hist = [r for r in self._hist if r[0] >= cutoff]

    def _stacked_floor_pct(self, reserve_kwh: float) -> float:
        """The three things stacked, UNCAPPED: the reserve (the human-gated policy floor,
        or the discharge floor the strategy wrote when that is higher), a margin so a
        slot cannot walk the pack down onto it, and the energy the next peak window is
        forecast to need. Can exceed 100."""
        cap = max(1e-6, self.capacity_kwh)
        need_pct = 100.0 * max(0.0, reserve_kwh) / cap
        return self._reserve_now + SOC_MARGIN_PCT + need_pct

    def _floor_pct(self, reserve_kwh: float) -> float:
        """The SoC this module may not spend below, as a percentage: the stack above,
        capped at 100 so a huge forecast reads as "do nothing", never as a negative
        headroom that would let a slot through.
        """
        return min(100.0, self._stacked_floor_pct(reserve_kwh))

    @staticmethod
    def _floor_text(floor_pct: float, stacked_pct: "float | None") -> str:
        """"39%", or "100% (stack adds up to 127%, capped)" when the cap is hiding how
        far out of reach the gate really is."""
        if stacked_pct is not None and stacked_pct > 100.0:
            return f"{floor_pct:.0f}% (stack adds up to {stacked_pct:.0f}%, capped)"
        return f"{floor_pct:.0f}%"

    def _reserve_predates_peak_end(self, now: _dt.datetime, reserve_ts: float) -> bool:
        """True when a peak window ended within POST_PEAK_GUARD_S and `reserve_ts` is
        not after that end.

        Walks back a minute at a time, like modes.minutes_until_peak, so the window is
        whatever the tariff says rather than a hard-coded end hour. The first minute found
        inside a peak brackets the end; the reserve is fresh only if it was computed at
        or after that minute AND outside the peak.
        """
        if self.tariff is None or self.tariff.is_peak(now):
            return False
        for m in range(1, POST_PEAK_GUARD_S // 60 + 1):
            past = now - _dt.timedelta(minutes=m)
            if self.tariff.is_peak(past):
                when = _dt.datetime.fromtimestamp(reserve_ts)
                return when < past or self.tariff.is_peak(when)
        return False

    def _size(self) -> tuple[int | None, str]:
        """AC watts to ask for: the low quantile of the recent HOUSE LOAD -- once the low
        quantile of (load - PV) says the grid is carrying something worth a slot.

        A SLOT IS THE TOTAL, NOT A TOP-UP. The unit makes "battery plus solar" deliver the
        slot's watts (817 daytime samples on one installation: solar + battery within a
        median 14-107 W of the slot at every state of charge). An earlier version asked for
        (load - PV), as if the pack came on top of the array. In daylight that settled with
        the array held to about half the house and the grid carrying the rest: for example
        a house load of 4668 W, a slot of 2296 W, solar of 2184 W and grid import of
        2427 W. At night the two sizings are the same number.

        Whether a slot is wanted at all is still decided on (load - PV), netted INSIDE the
        quantile -- the two move together at dawn and dusk, and quantiling them separately
        would mix a load trough with a PV peak. With the array covering the house there is
        nothing for a slot to do and the unit is left alone.
        """
        if not self._hist:
            return None, "no samples yet"
        net = [max(0.0, l - max(0.0, s)) for _, l, s in self._hist]
        qn = _quantile(net, SIZE_QUANTILE)
        need = int(round(min(MAX_SLOT_W, max(0.0, qn * SIZE_MARGIN))))
        said = (f"p{int(SIZE_QUANTILE * 100)} of {len(net)} samples of "
                f"load-less-PV = {qn:.0f} W")
        burst_load = None       # lowest house load of the newest samples, when a burst fires
        if self.burst and len(net) >= BURST_SAMPLES:
            # A load that has stepped up and stayed up. The TRIGGER is on load-less-PV, the
            # same basis as `need`: even the lowest of the newest net samples is far above
            # the slow net target. Everything the burst then decides is on the same
            # lowest-of-the-newest basis but on the HOUSE LOAD, because a slot is battery
            # plus solar (see the docstring above). A single spike or a square wave still
            # leaves the lowest sample at its trough, so the slot stays there.
            lowest = min(net[-BURST_SAMPLES:])
            fast = int(round(min(MAX_SLOT_W, lowest * SIZE_MARGIN)))
            if fast - need >= BURST_STEP_W:
                self._burst_now = True
                burst_load = min(l for _, l, _ in self._hist[-BURST_SAMPLES:])
                need = fast
                qn = lowest
                said += (f"; burst: lowest of the newest {BURST_SAMPLES} = "
                         f"{lowest:.0f} W")
        if need < MIN_SLOT_W:
            return need, said
        ql = _quantile([l for _, l, _ in self._hist], SIZE_QUANTILE)
        ql_create = ql if burst_load is None else burst_load
        if self._slot is None:
            dwell = self._now_ts < self._daylight_dwell_until
            frac = DWELL_MIN_FRAC if dwell else CREATE_MIN_FRAC
            if qn < frac * ql_create:
                # Too small a share of the house to start a slot for (see PINNED_FRAC).
                # Reported as under the floor, which is how the caller reads "no slot".
                return 0, (f"{said}, under {frac:.0%} of the {ql_create:.0f} W house"
                           + (" (a slot was withdrawn in daylight in the last "
                              f"{DAYLIGHT_DWELL_S // 60} min)" if dwell else "")
                           + " -- the array has it")
        want = int(round(min(MAX_SLOT_W, max(0.0, ql * SIZE_MARGIN))))
        if burst_load is not None:
            # Never below what the slow code would have asked for: with the sun up a
            # burst must not shrink a slot while the house load rises.
            want = max(want, int(round(min(MAX_SLOT_W, burst_load * SIZE_MARGIN))))
        if want == need:
            return want, said           # no PV: the same number, said the same way
        return want, f"{said}, of load = {ql:.0f} W; a slot is battery plus solar"

    def _budget_left(self) -> bool:
        return self._writes < self.max_writes

    # -- export when full --------------------------------------------------------------
    def _seconds_to_peak(self, now: _dt.datetime) -> "int | None":
        """Seconds until the next peak window starts, when that is within
        EXPORT_STOP_LEAD_S; otherwise None. Scans forward in 60 s steps with
        tariff.is_peak, so the window is whatever the tariff says, and is therefore good
        to the minute, not the second."""
        if self.tariff is None:
            return None
        for s in range(60, EXPORT_STOP_LEAD_S + 1, 60):
            if self.tariff.is_peak(now + _dt.timedelta(seconds=s)):
                return s
        return None

    def _export_budget_left(self) -> bool:
        return self._budget_left() and self._export_writes < EXPORT_MAX_WRITES_PER_DAY

    def _export_blocker(self, now, soc_pct, sun_wm2, reserve_kwh, battery_w,
                        exporting: bool) -> "str | None":
        """Why the export branch may not run right now, or None when it may. The holds
        that stop it, the peak window and prepos are checked before this is reached; the
        peak-reserve energy floor deliberately is not (see _decide 3a)."""
        if self._export_block_now:
            return self._export_block_now
        if sun_wm2 is None:
            return "no fresh irradiance reading"
        if sun_wm2 < EXPORT_MIN_SUN_WM2:
            return (f"sun {sun_wm2:.0f} W/m2 is under the "
                    f"{EXPORT_MIN_SUN_WM2:.0f} W/m2 minimum")
        if battery_w is None:
            return "no battery power reading"
        need = EXPORT_STOP_SOC if exporting else EXPORT_START_SOC
        if soc_pct < need:
            return (f"SoC {soc_pct:.0f}% is under the {need:.0f}% needed to "
                    f"{'keep exporting' if exporting else 'start exporting'}")
        to_peak = self._seconds_to_peak(now)
        if to_peak is not None:
            return (f"the peak window starts within {to_peak} s "
                    f"(lead {EXPORT_STOP_LEAD_S} s)")
        return None

    def _leave_export(self, ts, why: str, for_the_day: bool = False) -> Action:
        """Delete the export slot and latch: no re-entry for EXPORT_REENTRY_S, or until
        tomorrow. The latch is set HERE, at the decision, so a delete that does not land
        is asked again on the next sub-tick whatever the readings then say."""
        self._export_blocked_until = ts + EXPORT_REENTRY_S
        self._export_block_why = why
        if for_the_day:
            self._export_stopped_why = why
        return self._stand_down(f"export slot: leaving export -- {why}")

    def _leave_not_worth_it(self, ts, why: str) -> Action:
        self._export_weak_leaves += 1
        last = self._export_weak_leaves >= EXPORT_MAX_WEAK_LEAVES
        if last:
            why += f" ({self._export_weak_leaves} such leaves today -- no more export today)"
        act = self._leave_export(ts, why, for_the_day=last)
        self._export_blocked_until = ts + EXPORT_WEAK_REENTRY_S     # see that constant
        return act

    def _export(self, ts, now, soc_pct, sun_wm2, reserve_kwh, battery_w) -> "Action | None":
        """The export branch. Returns the Action to take, or None when this module is
        not exporting and the house-load logic should decide instead.

        "Exporting" IS holding a slot marked as an export slot. Anything that takes the
        slot away -- a stand-down above, a failed Modify -- also ends the export, and it
        starts again only from EXPORT_START_SOC, after the latch note_write() sets on
        every such exit, and within the day's EXPORT_MAX_PROBES.
        """
        exporting = self._slot is not None and bool(self._slot.get("export"))
        if exporting and self._slot.get("end_ts") is not None \
                and ts >= self._slot["end_ts"] + ORPHAN_GRACE_S:
            # The ticks stopped for longer than the slot ran: by this clock it has ended
            # on the unit and the array is throttled again. That is not the array being
            # weak. Latch, ask for it to be deleted ONCE (the unit's clock is not this
            # one; a slot still standing must not be forgotten unasked), and forget it
            # whether or not that lands. NOT the orphan ledger: in shadow nobody
            # withdraws orphans, and one outstanding blocks every later slot.
            self._latch_export("the export slot ran out before it was renewed")
            if not self._slot.get("ran_out"):
                self._slot["ran_out"] = True
                return self._stand_down("export slot: ran out before it was renewed -- "
                                        "no longer exporting")
            self._slot = None
            return _none("export slot: ran out before it was renewed, and its delete "
                         "was not confirmed -- forgotten")
        latched = self._export_stopped_why or (
            self._export_block_why if ts < self._export_blocked_until else None)
        if latched:
            if exporting:               # the delete has not landed yet: ask again
                return self._stand_down(f"export slot: leaving export -- {latched}")
            return None
        blocker = self._export_blocker(now, soc_pct, sun_wm2, reserve_kwh, battery_w,
                                       exporting)
        if blocker is not None:
            if exporting:
                # Leaving. Delete only; the house-load logic takes over on a later
                # sub-tick, once the slot is gone.
                return self._leave_export(ts, blocker)
            return None
        rows = self._exp_hist[-EXPORT_SAMPLES:]
        if len(rows) < EXPORT_MIN_SAMPLES:
            if exporting:
                return _none(f"export slot: only {len(rows)} sample(s) in the last "
                             f"{EXPORT_HIST_S} s -- deciding nothing on that")
            return None
        pv_median = statistics.median(r[2] for r in rows)
        load_median = statistics.median(r[1] for r in rows)
        probe = min(MAX_SLOT_W, EXPORT_PROBE_W)
        if not exporting:
            # Entering: the first slot is a probe, well above the array, so the array
            # can ramp to whatever the sun gives before the slot is sized to it. It is
            # written with a short end: a probe whose follow-up is lost must not stand.
            if max(load_median - pv_median, rows[-1][1] - rows[-1][2]) > EXPORT_COVER_TOL_W:
                # The array is short of the house -- on the median, or on the newest
                # sample (a compressor that has just started): nothing to free.
                return None
            # The pack is still TAKING the sun. A reading of 99% is not a full pack: on the
            # first live run it was charging at 3.3 kW with the array already
            # running free, so the probe released nothing -- it took 2 kWh that was going
            # into the pack and sold it. Only a pack that has stopped taking charge is
            # throttling the array, and only then is there something to sell.
            charge = [-r[3] for r in rows if r[3] is not None]
            if charge and max(statistics.median(charge), charge[-1]) > EXPORT_MAX_CHARGE_W:
                return None
            if self._export_probes >= EXPORT_MAX_PROBES:
                self._export_stopped_why = (f"{self._export_probes} probes today, the "
                                            f"most allowed")
                return None
            if not self._export_budget_left():
                if self._slot is None and not self._budget_left():
                    return _none(f"export slot: write ceiling reached ({self._writes}/"
                                 f"{self.max_writes} today) -- not exporting")
                return None
            why = (f"export slot: probe to release the array -- pv median "
                   f"{pv_median:.0f} W over a {load_median:.0f} W house, want {probe} W, "
                   f"SoC {soc_pct:.0f}%, sun {sun_wm2:.0f} W/m2")
            if self._slot is not None:
                # A house-load slot is held: retarget it, under the same pacing and
                # ceiling as any other resize -- but not the deadband: a house slot
                # already near the probe's size still has to become a probe.
                act = self._maybe_resize(ts, probe, why, end_s=EXPORT_PROBE_SLOT_S,
                                         force=True)
                self._proposing_export = "probe" if act.is_write else None
                return act
            if self._orphans:
                return _none(f"export slot: {len(self._orphans)} slot(s) written but "
                             f"never confirmed are still being withdrawn -- not stacking "
                             f"a new one on top")
            self._proposing_export = "probe"
            start = int(ts)
            return Action("create", probe, None, start, start + EXPORT_PROBE_SLOT_S, why)

        s = self._slot
        if not self._export_budget_left():
            # Deletes are exempt from the ceiling, so this is always possible. Holding on
            # instead would leave a slot nobody can renew or shrink.
            return self._leave_export(
                ts, f"write ceiling reached ({self._export_writes}/"
                    f"{EXPORT_MAX_WRITES_PER_DAY} export, {self._writes}/"
                    f"{self.max_writes} all, today)", for_the_day=True)
        if s.get("probing"):
            # What the probe released is judged only on samples taken under it: at a
            # 60 s cadence the last five reach back before the probe was written.
            stood = ts - (s.get("probe_ts") or 0)
            under = [r for r in rows if r[0] > (s.get("probe_ts") or 0)]
            if stood < EXPORT_PROBE_S or len(under) < EXPORT_PROBE_MIN_SAMPLES:
                return _none(f"export slot: probe at {s['watts']} W written "
                             f"{stood:.0f}s ago -- waiting {EXPORT_PROBE_S}s and "
                             f"{EXPORT_PROBE_MIN_SAMPLES} samples for the array to ramp "
                             f"({len(under)} so far, pv median {pv_median:.0f} W, "
                             f"SoC {soc_pct:.0f}%)")
            pv_median = statistics.median(r[2] for r in under)
            load_median = statistics.median(r[1] for r in under)
        # "The probe found nothing" is said only of a probe still standing: one past its
        # own end shows a throttled array whatever the sun is doing.
        found_by_probe = bool(s.get("probing")) and (
            s.get("end_ts") is None or ts < s["end_ts"])
        raw = pv_median + EXPORT_HEADROOM_W
        want = int(min(MAX_SLOT_W, int((raw + 50) // 100) * 100))   # nearest 100 W
        if want < EXPORT_MIN_W:
            # NOT clamped up to the minimum: a slot above a weak array is the pack
            # exporting, which is the one thing this branch must never do. Left at once
            # either way; counted towards the day's limit only when a probe found it.
            weak = (f"the array is making {pv_median:.0f} W, too little for the "
                    f"{EXPORT_MIN_W} W smallest export slot")
            if found_by_probe:
                return self._leave_not_worth_it(ts, weak)
            return self._leave_export(ts, weak)
        # What the headroom costs depends on the evening. When the peak is forecast to
        # need the whole pack (the house-load floor reads 100%), the ~250 W the pack
        # gives is energy the peak will buy back at its price, not the off-peak one.
        binding = (self._last_stacked_pct or 0.0) >= 100.0
        min_surplus = EXPORT_MIN_SURPLUS_BINDING_W if binding else EXPORT_MIN_SURPLUS_W
        if pv_median - load_median >= min_surplus:
            s["thin_since"] = None
        else:
            thin = (f"the array's {pv_median:.0f} W is only "
                    f"{pv_median - load_median:.0f} W over the {load_median:.0f} W house, "
                    f"under the {min_surplus} W that pays for the headroom"
                    + (" on an evening forecast to need the whole pack" if binding else ""))
            if found_by_probe:
                return self._leave_not_worth_it(ts, thin)
            if s.get("probing"):
                return self._leave_export(ts, thin)
            if s.get("thin_since") is None:
                s["thin_since"] = ts
            if ts - s["thin_since"] >= EXPORT_THIN_S:
                # Not counted towards EXPORT_MAX_WEAK_LEAVES: the probe found a real
                # surplus, and it may come back.
                return self._leave_export(
                    ts, f"{thin}, for {(ts - s['thin_since']) / 60:.0f} min")

        # The backstop. A sized slot should cost the pack only the headroom. If the pack
        # is supplying much more than that, the array is not making what this module
        # thinks -- stop spending the pack.
        batt, over, over_all = [], False, False
        if not s.get("probing"):
            since = (s["last_write_ts"] or 0) + EXPORT_SETTLE_S
            batt = [r[3] for r in rows if r[0] >= since and r[3] is not None]
            over = (len(batt) >= EXPORT_MIN_SAMPLES
                    and statistics.median(batt) > EXPORT_MAX_BATTERY_W)
            over_all = len(batt) >= EXPORT_SAMPLES and min(batt) > EXPORT_MAX_BATTERY_W
        pack_why = (f"the pack is supplying {statistics.median(batt):.0f} W (median of "
                    f"{len(batt)} samples), over the {EXPORT_MAX_BATTERY_W:.0f} W an "
                    f"export slot may cost it") if over else ""

        if self.export_ride_array and not s.get("probing"):
            return self._ride(ts, s, batt, over, pack_why, soc_pct, probe)

        at_slot = (not s.get("probing") and (s["watts"] or 0) < probe
                   and pv_median >= EXPORT_SATURATED_FRAC * (s["watts"] or 0))
        s["sat_n"] = (s.get("sat_n") or 0) + 1 if at_slot else 0
        if 0 < s["sat_n"] < EXPORT_SATURATED_TICKS:
            # Not sized on a reading that says the slot is in the way: confirm it first.
            return _none(f"export slot: pv median {pv_median:.0f} W is at the "
                         f"{s['watts']} W slot -- confirming on the next sample")
        if s["sat_n"] >= EXPORT_SATURATED_TICKS:
            # The array is AT its slot: the slot, not the sun, is what limits it (after a
            # cloud passes, the slot shrunk under the dip is still there). One step up
            # first; if the array fills that as well, probe again.
            if not s.get("grew"):
                grow = int(min(probe, s["watts"] + EXPORT_GROW_STEP_W))
                why = (f"export slot: pv median {pv_median:.0f} W is at the "
                       f"{s['watts']} W slot -- one step up to {grow} W, "
                       f"SoC {soc_pct:.0f}%")
                act = self._maybe_resize(ts, grow, why, end_s=EXPORT_SLOT_S, force=True)
                kind = "grow"
            elif self._export_probes >= EXPORT_MAX_PROBES:
                return self._leave_export(
                    ts, f"the array has outgrown its slot again after "
                        f"{self._export_probes} probes today (broken cloud) -- not "
                        f"probing again", for_the_day=True)
            else:
                why = (f"export slot: pv median {pv_median:.0f} W filled the step up to "
                       f"{s['watts']} W -- probing again at {probe} W (probe "
                       f"{self._export_probes + 1} of {EXPORT_MAX_PROBES} today), "
                       f"SoC {soc_pct:.0f}%")
                act = self._maybe_resize(ts, probe, why, end_s=EXPORT_PROBE_SLOT_S,
                                         force=True)
                kind = "reprobe"
            if act.kind == "none":
                return act._replace(reason=f"export slot: {act.reason}")
            self._proposing_export = kind
            return act
        if s.get("grew") and ts - (s["last_write_ts"] or 0) >= \
                EXPORT_PV_WINDOW_S + EXPORT_SETTLE_S:
            s["grew"] = False           # the step up was not filled: the sun is the limit
        why = (f"export slot: pv median {pv_median:.0f} W + {EXPORT_HEADROOM_W} W "
               f"headroom, want {want} W, SoC {soc_pct:.0f}%")
        act = self._maybe_resize(ts, want, why, end_s=EXPORT_SLOT_S)
        if act.is_write:
            if over_all:
                # A resize has been "on its way" for a whole window of samples and the
                # pack is still paying (the write is not getting out): stop instead.
                return self._leave_export(ts, pack_why)
            self._proposing_export = "size"
            return act
        if over:
            return self._leave_export(ts, pack_why)
        return act._replace(reason=f"export slot: {act.reason}")

    def _ride(self, ts, s, batt, over, pack_why, soc_pct, probe) -> Action:
        """Size a settled export slot on what the pack gives (RIDE_*). `batt` holds the
        pack samples taken since the last write settled; `over` is the backstop."""
        if over:
            return self._leave_export(ts, pack_why)
        watts = s["watts"] or 0
        if len(batt) < EXPORT_MIN_SAMPLES:
            act = self._maybe_resize(ts, watts, "export slot (riding): renewing",
                                     end_s=EXPORT_SLOT_S)
            if act.is_write:
                self._proposing_export = "size"
                return act
            return _none(f"export slot (riding): {len(batt)} pack sample(s) since the "
                         f"last write settled -- waiting for {EXPORT_MIN_SAMPLES}")
        pack = statistics.median(batt)
        gives = (f"the pack gives {pack:.0f} W" if pack >= 0
                 else f"the pack is taking {-pack:.0f} W")
        if pack > RIDE_UP_AT_W or watts >= probe:
            s["ride_ups"] = 0           # only steps up with nothing from the pack count
        elif ts - (s["last_write_ts"] or 0) > RIDE_UP_GAP_S + RIDE_UP_RUN_S:
            s["ride_ups"] = 0           # ...and only steps close together
        if pack > RIDE_HIGH_W:
            want = int(watts - (pack - RIDE_AIM_W))
            if want < EXPORT_MIN_W:
                return self._leave_export(
                    ts, f"riding the array down to {want} W, under the {EXPORT_MIN_W} W "
                        f"smallest export slot")
            why = (f"export slot (riding): {gives}, over "
                   f"{RIDE_HIGH_W:.0f} W -- down {watts - want} W to {want} W, "
                   f"SoC {soc_pct:.0f}%")
            act = self._maybe_resize(ts, want, why, end_s=EXPORT_SLOT_S, force=True)
        elif pack <= RIDE_UP_AT_W and watts < probe:
            if (s.get("ride_ups") or 0) >= RIDE_REPROBE_AFTER:
                if self._export_probes >= EXPORT_MAX_PROBES:
                    return self._leave_export(
                        ts, f"the array has outgrown its slot again after "
                            f"{self._export_probes} probes today -- not probing again",
                        for_the_day=True)
                why = (f"export slot (riding): {gives} after "
                       f"{s['ride_ups']} steps up to {watts} W -- probing again at "
                       f"{probe} W (probe {self._export_probes + 1} of "
                       f"{EXPORT_MAX_PROBES} today), SoC {soc_pct:.0f}%")
                if ts - (s["last_write_ts"] or 0) < RIDE_UP_GAP_S:
                    return _none(f"{why} -- not before {RIDE_UP_GAP_S}s after the last "
                                 f"write")
                act = self._maybe_resize(ts, probe, why, end_s=EXPORT_PROBE_SLOT_S,
                                         force=True)
                if act.is_write:
                    self._proposing_export = "reprobe"
                    return act
                return act._replace(reason=f"export slot (riding): {act.reason}")
            # A pack that is CHARGING under the slot shows the array making at least
            # that much more than the slot: step up by that, not only by one step.
            want = int(min(probe, watts + max(RIDE_STEP_W, -pack)))
            why = (f"export slot (riding): {gives}, at or under "
                   f"{RIDE_UP_AT_W:.0f} W -- up {want - watts} W to {want} W, "
                   f"SoC {soc_pct:.0f}%")
            if ts - (s["last_write_ts"] or 0) < RIDE_UP_GAP_S:
                return _none(f"{why} -- not before {RIDE_UP_GAP_S}s after the last write")
            act = self._maybe_resize(ts, want, why, end_s=EXPORT_SLOT_S, force=True)
            if act.is_write:
                self._proposing_export = "ride_up"
                return act
        else:
            where = (f"at the {probe} W top" if pack <= RIDE_UP_AT_W
                     else f"inside {RIDE_UP_AT_W:.0f}-{RIDE_HIGH_W:.0f} W")
            hold = (f"export slot (riding): {gives}, {where} -- "
                    f"holding {watts} W")
            act = self._maybe_resize(ts, watts, hold, end_s=EXPORT_SLOT_S)
            if not act.is_write:
                return _none(hold)
        if act.is_write:
            self._proposing_export = "size"
            return act
        return act._replace(reason=f"export slot (riding): {act.reason}")

    def _maybe_resize(self, ts, want: int, why: str, end_s: int = SLOT_MAX_S,
                      force: bool = False, house: bool = False) -> Action:
        """`end_s` is how long the rewritten slot runs. `force` skips the deadband (the
        slot must be rewritten even at the same size); pacing and the ceiling still hold.
        `house` is True only for the house-load slot, the one path the burst options
        change; the export branch leaves it False and so keeps the 250 W deadband and the
        60 s pacing whatever `burst` is."""
        s = self._slot
        burst = self.burst and house
        deadband = BURST_RESIZE_DEADBAND_W if burst else RESIZE_DEADBAND_W
        expiring = s["end_ts"] is not None and ts >= s["end_ts"] - RENEW_MARGIN_S
        moved = force or abs(want - (s["watts"] or 0)) >= deadband
        if not (expiring or moved):
            return _none(f"slot at {s['watts']} W is within {deadband:.0f} W of "
                         f"the {want} W target -- leaving it alone")
        since = ts - (s["last_write_ts"] or 0)
        # A SHRINK NEVER WAITS. The pacing floor exists to stop a write storm, and a storm
        # is made of writes that chase a target UPWARD. Downward is the direction that
        # costs money to delay: measured on one installation, three compressor cycles
        # ended while the slot still held a few kW into a house back at ~300 W, and the
        # 60 s wait is most of why 0.15 of the night's 0.18 kWh of export happened in the
        # three ten-minute buckets right after those cycles. The deadband and the daily
        # ceiling still bound how often this can fire.
        shrinking = want < (s["watts"] or 0) - deadband
        # An upward resize in a burst waits only BURST_WRITE_GAP_S, not MIN_WRITE_GAP_S.
        gap = (BURST_WRITE_GAP_S
               if burst and self._burst_now and want > (s["watts"] or 0)
               else MIN_WRITE_GAP_S)
        if since < gap and not expiring and not shrinking:
            return _none(f"target moved to {want} W but the last write was {since:.0f}s "
                         f"ago (min {gap}s)")
        if not self._budget_left():
            return _none(f"write ceiling reached ({self._writes}/{self.max_writes}) -- "
                         f"holding the slot at {s['watts']} W")
        reason = ("renewing before it expires" if expiring and not moved
                  else f"rewriting the {want} W slot" if want == s["watts"]
                  else f"target moved {s['watts']} -> {want} W")
        return Action("modify", want, s["timer_id"], int(ts), int(ts) + end_s,
                      f"{reason} ({why})")

    def wants_fast_cadence(self, now: _dt.datetime) -> bool:
        """Should the caller be deciding every few seconds right now?

        Outside the peak window, always: this module's whole job lives there, the house
        load steps without warning, and a 300 s loop would hold a stale setpoint for five
        minutes -- which is the exact failure (a fixed setpoint against a moved load) it
        exists to remove. Inside the peak window it has nothing to do, so it does not ask.
        """
        return not (self.tariff is not None and self.tariff.is_peak(now))
