#!/usr/bin/env python3
"""HVAC pre-positioning: cover the compressor's ramp-in lag with a timer slot.

THE LEAK. Inside the peak window the battery is already the right supply -- Self
Sufficiency covers most of an HVAC cycle at minute 0 and more as the cycle goes on -- but
it gets there by ramping, and for the first few minutes some power flows in from the grid at
peak price. That ramp-in is a fraction of a kWh per cycle and it is the residual the mode
choice cannot reach. A timer slot (Cmd 0x87) is a fixed setpoint the unit honours
immediately, so putting one in at the start of a cycle skips the ramp.

WHAT THE LEVER COSTS, as measured on one installation against the live unit at about 2 s
sampling:
  * A timer write costs NO output. A Modify that changed EndTime but not Power held the
    battery at +252 W across 35 consecutive samples, grid flat at 21-53 W. The 10-20 s
    dropout that setDeviceConfig causes is not a property of this command. So the write
    itself is affordable -- which is the only reason this module is allowed to exist.
  * The setpoint is delivered AC-side to ~1%: asked 500/1500/2500/3500 W, the unit put
    504/1492/2480/3464 W out of its terminals. Size a slot to the AC watts to be covered;
    no calibration factor. (The battery reading is DC and runs ~3% higher at kW scale.)
  * A Modify RETARGETS a live slot. Resizing mid-cycle is one write, not a delete plus a
    create -- which is what makes tracking a cycle affordable rather than a write storm.
  * The unit re-reads its schedule about every 15 s, so a slot takes effect ~15 s after
    its start time. Nothing here can respond faster than that, and there is no point
    sampling faster either.

WHY THE BUDGET IS THE POINT. The first shadow implementation proposed a fresh slot every
single tick through a cycle, with a new slot every few minutes for as long as the cycles
lasted. That is the shape to avoid even when each write is cheap, because it is unbounded:
nothing in it says how many writes a bad day can produce. So this module is a state
machine over CYCLES, not a function of the current sample: one create when a cycle
starts, a resize only when the load has really moved, one delete when it ends, and a hard
ceiling per peak window after which it refuses and says so.

SIZING AIMS JUST OVER THE HOUSE. An earlier version erred low on the belief that an
undershoot costs nothing because the unit's own dispatch covers the remainder. It does
not: under a slot the grid carries the house load above the slot. On one installation, on
hot days, most of the peak import came while one of these slots was live and sized several
hundred watts under the house load. An undershoot is bought at the peak import price. An
overshoot is exported at the (lower) export credit and costs the pack that energy, which
only matters on a day the pack would have run out. tools/prepos_replay.py replays logged
peak windows with different sizing constants. On one installation it showed that sizing at
1.03 x the mean and growing past 200 W imported clearly less than sizing at 0.95 x a p25
and growing only past 700 W, and that 1.05 did no better and exported more. The cap stays
well under the compressor-plus-house worst case.

NOT EVERY BIG STEP IS A COMPRESSOR. An EV charger draws ~7 kW on the same feed and
would read as a very large "cycle"; pre-positioning for it would empty the pack into the
car. Steps above MAX_STEP_W are therefore declined by name rather than served.

OFF-PEAK, WITH A FULL PACK, THE SAME LEVER IS WORTH MORE. The unit will not discharge
outside its plan window at all, whatever its SoC, so a compressor that runs shortly before
the window is carried by the grid while the pack sits at 100% doing nothing. Above
OFFPEAK_MIN_SOC_PCT and in daylight, this module covers those cycles too. The order it
produces is the one that was wanted all along: PV first (with a full pack the array
follows the load, so it makes far more into a large load than into a quiet house at the
same irradiance), the pack for whatever PV cannot reach, and the grid only for what is
left. See the OFF-PEAK block below for why this does not rob the
evening.

EVERYTHING HERE IS ADVISORY. `observe()` returns an Action; it never touches the device.
The caller decides whether to log it or apply it.
"""
from __future__ import annotations
import datetime as _dt
import statistics
from typing import NamedTuple

# --- cycle detection ------------------------------------------------------------------
START_STEP_W = 2500.0       # a compressor start is a step of a few kW over a small base load
MAX_STEP_W = 5500.0         # above this it is not a compressor (EV charger is ~7 kW)
END_STEP_W = 1200.0         # back within this of baseline = the cycle is over
END_CONFIRM = 2             # consecutive sub-ticks below END_STEP_W before we believe it

# --- noise rejection while a cycle is running -----------------------------------------
# WHY THE TRACKING SIDE IS SMOOTHED AND THE START SIDE IS NOT. On one installation the
# house load once alternated between about 500 W and about 1950 W on every 15 s sample (a
# real oscillation: load and grid move together and the unit's own energy balance is
# consistent across the swing). Tracking on the raw sample, the odd ones kept resetting
# END_CONFIRM, so a cycle that had ended was not called over for four and a half minutes,
# during which a fixed setpoint of about 1.7 kW went into a 500 W load and the surplus was
# exported at the low export credit instead of being used. The same raw sample also sized
# a resize off a 1943 W blip.
#
# So the TRACKING side (is the cycle over, how big should the slot be now) reads a low
# quantile of the recent window instead of the latest sample. A low quantile and not a
# median because the costs were believed to be lopsided: an overshoot loses the difference
# between the import price and the export credit while an undershoot was thought to cost
# nothing, because the unit's own dispatch covers the remainder. Against a square wave the
# p25 that covers the trough then beats the median that straddles it. On a steady load the
# two are the same number. That cost argument is wrong for SIZING (see the module
# docstring), so the resize now reads SIZE_QUANTILE. The END test keeps the low quantile,
# because it is what stops the oscillation problem described above.
#
# The START side stays on the raw sample. The whole prize is the first six minutes of a
# cycle, a compressor step is unambiguous at +3.4 kW, and a quantile over a window that
# is still full of pre-start samples would both delay the create and size it at the
# baseline. Speed there, noise rejection here.
TRACK_WINDOW_S = 90         # six 15 s samples
TRACK_QUANTILE = 0.25       # the END test reads this low quantile
SIZE_QUANTILE = None        # the RESIZE reads the window's TRIMMED MEAN (None); a number = that
                            # quantile.
                            # Not the median: a load alternating every sample flips the 7-
                            # sample median between its two levels and bought a resize every
                            # 90 s, about 35 writes an hour. The mean of it barely moves.
BASELINE_WINDOW_S = 420     # how much quiet history the baseline is taken from
BASELINE_LOOKBACK_S = 45    # ignore the most recent samples: the step may already be in them
MIN_BASELINE_SAMPLES = 3
REBASELINE_S = 1200         # a HIGH level holding this long IS the new normal, not a cycle
DROP_REBASELINE_S = 120     # a LOW one needs far less proof; see _record_idle

# --- slot sizing ----------------------------------------------------------------------
SIZE_MARGIN = 1.03          # PEAK: just over the house; an undershoot is bought at the peak price
OFFPEAK_SIZE_MARGIN = 0.95  # OFF-PEAK (only when the follower is not live): an overshoot
                            # exports a full pack's energy that the evening needs
MIN_SLOT_W = 800.0          # below this the slot is not worth having
MAX_SLOT_W = 6000.0         # the most a slot may ask for in all: under an EV charger (~7 kW)
PACK_CAP_SLACK_W = 150.0    # a held slot is resized once the pack's share is this far over
MAX_PACK_W = 6000.0         # The most the pack itself is asked to deliver, chosen for
                            # long-term battery health: sustained high discharge rates
                            # warm the cells. 6 kW is about 0.3 C on a pack of roughly
                            # 20 kWh. Adjust for your pack. A slot is the TOTAL of battery
                            # plus solar, so the pack's share is the slot less what the
                            # array is making, and a slot is never sized above
                            # (solar + this). With MAX_SLOT_W also 6000 that term cannot
                            # bind by default; it is kept so that raising the slot ceiling
                            # one day does not quietly raise the pack's.
SOC_MARGIN_PCT = 5.0        # keep this clear of the reserve floor

# --- write budget ---------------------------------------------------------------------
SLOT_MAX_S = 900            # slots self-expire: a controller that dies must not leave
                            # the unit discharging on a stale schedule
RENEW_MARGIN_S = 120        # extend a slot this long before it would expire mid-cycle
MIN_WRITE_GAP_S = 90        # pacing floor for RESIZES, far above the 30 s device limiter
RESIZE_DEADBAND_W = 400.0   # shrink a slot only when the target has fallen this far...
SHRINK_HOLD_S = 120         # ...and stayed down this long. One low sample pulls the 90 s
                            # mean down for 90 s; it must not buy a shrink and a regrow.
RESIZE_UP_DEADBAND_W = 200.0  # grow it once the target has risen this far: every watt under
                              # the house is grid at the peak price (from replays)
# Hard ceiling per DAY (the counter resets with the date); refuse and log past it.
# 24 was first set from "~5.5 cycles a window at 2 writes each" and proved too tight the
# moment it met a hot day. Replaying logged days with the ceiling removed, real demand ran
# from about ten to a few dozen writes a day on one installation. Since a timer write costs no output, this is a
# RUNAWAY GUARD, not a budget to economise against: set it clear of the worst real day,
# not at the median one. For scale, the per-tick storm it exists to stop would be ~1,200
# writes across a 5-hour window at 15 s.
MAX_WRITES_PER_DAY = 72

# --- off-peak coverage ----------------------------------------------------------------
# The unit will not discharge outside its own plan window, at all, whatever its SoC. On
# one installation several compressor cycles ran just before the window with the pack at
# 100% and the battery at 0 W while the grid carried 3.6-3.8 kW. Over ten days that was
# about 12 kWh of off-peak import taken with a FULL pack.
#
# WHY THIS IS NOT ROBBING THE EVENING. Energy spent off-peak has to come back, and if the
# pack would otherwise have run out at peak, spending it now at the off-peak price to
# re-import at the peak price is a loss. On the installation this was tuned on, the pack
# was nowhere near binding: peak windows drew a fraction of the pack and finished high.
# OFFPEAK_MIN_SOC_PCT makes that structural rather than hopeful: the energy held back at
# 90% is compared with the largest peak draw seen. Below the floor this rule simply
# stops, so it can never eat the evening. Check the margin against your own pack size and
# peak draw.
#
# AND IT BUYS PV. At 100% SoC the MPPT is throttled and the array makes only what the
# house asks for: at the same irradiance the array made 3,607 W into a 4,763 W load and
# 2 W into a 516 W load. Discharging makes room, which lets the array run.
OFFPEAK_MIN_SOC_PCT = 90.0
DAYLIGHT_PV_W = 150.0       # PV seen recently => the sun is up and will refill the pack
DAYLIGHT_LOOKBACK_S = 1800  # judged on a rolling MAX: at a full pack, instantaneous PV
                            # follows house load, so a single quiet sample reads as night


class Action(NamedTuple):
    kind: str               # "none" | "create" | "modify" | "delete"
    watts: int | None       # AC watts to cover, POSITIVE (the device wants it negative)
    timer_id: str | None
    start_ts: int | None
    end_ts: int | None
    reason: str

    @property
    def is_write(self) -> bool:
        return self.kind != "none"


def _none(reason: str) -> Action:
    return Action("none", None, None, None, None, reason)


ORPHAN_GRACE_S = 60         # keep asking for a delete this long past a slot's own EndTime


class SlotLedger:
    """Slot ids that MAY be live on the unit and that the state machine no longer manages.

    Three ways one gets here, all of them a slot nobody would otherwise withdraw: a Create
    whose packets went out but could not be verified, a Modify that failed (the slot may
    have vanished, or may be sitting there with either the old or the new setpoint), and
    an id left on disk by a process that died holding it. The CALLER deletes them -- this
    class only remembers them, so the decision logic never has to reason about a slot it
    is not tracking -- and the owning module declines to create a new slot while any are
    outstanding, so two slots are never stacked into an export.

    An orphan is dropped when its delete is verified, or once its own EndTime (plus
    ORPHAN_GRACE_S) has passed and at least one delete has been tried: past EndTime a
    one-shot slot no longer discharges, and retrying forever against a unit that is not
    answering would block the loop for nothing.
    """

    def _init_ledger(self) -> None:
        self._orphans: dict[str, dict] = {}
        self.last_row_ts = None     # the caller's: which logger row it last fed in

    @property
    def orphans(self) -> dict:
        """{timer_id: end_ts or None} still to be withdrawn."""
        return {tid: o["end_ts"] for tid, o in self._orphans.items()}

    def add_orphan(self, timer_id, end_ts=None) -> None:
        if timer_id is None:
            return
        self._orphans.setdefault(str(timer_id), {"end_ts": end_ts, "tries": 0})

    def adopt_orphans(self, ids) -> None:
        """Take over ids a previous process left behind: {timer_id: end_ts or None}."""
        for tid, end_ts in dict(ids or {}).items():
            try:
                end_ts = None if end_ts is None else float(end_ts)
            except (TypeError, ValueError):
                end_ts = None
            self.add_orphan(tid, end_ts)

    def note_orphan_delete(self, timer_id, ok: bool, now_ts: float) -> str:
        """Record one delete attempt. Returns "deleted", "expired" or "pending"."""
        o = self._orphans.get(str(timer_id))
        if o is None:
            return "deleted"
        o["tries"] += 1
        if ok:
            del self._orphans[str(timer_id)]
            return "deleted"
        if o["end_ts"] is None or now_ts > o["end_ts"] + ORPHAN_GRACE_S:
            del self._orphans[str(timer_id)]
            return "expired"
        return "pending"

    def _held(self) -> "tuple | None":
        """(timer_id, end_ts) of the slot the state machine itself holds, or None."""
        raise NotImplementedError

    def held_ids(self) -> dict:
        """Every id this module is responsible for -- the held slot and the orphans -- as
        {timer_id: end_ts or None}. This is what the caller persists across a restart."""
        out = self.orphans
        held = self._held()
        if held and held[0] is not None:
            out[str(held[0])] = held[1]
        return out


class Prepositioner(SlotLedger):
    """One peak window's worth of cycle tracking. Feed it samples, get Actions.

    Deliberately stateful. The decision "is this a new cycle or the one I am already
    covering?" cannot be made from a single sample, and that distinction is the entire
    difference between one write per cycle and one write per tick.
    """

    def __init__(self, tariff, reserve_floor_pct: float,
                 max_writes: int = MAX_WRITES_PER_DAY, offpeak: bool = True):
        self.tariff = tariff
        self.reserve_floor_pct = reserve_floor_pct
        self.max_writes = max_writes
        # Off-peak coverage is switched OFF by the caller when `follow` is running live:
        # a continuous follower already covers the compressor this branch was placed for,
        # plus the baseline underneath it that this module ignores by design, and two
        # modules writing slots at once would double-count into an export.
        self.offpeak = offpeak
        self._hist: list[tuple[float, float]] = []   # (ts, load_w), idle samples only
        self._recent: list[tuple[float, float, float]] = []  # (ts, load_w, solar_w)
        self._solar: list[tuple[float, float]] = []  # (ts, solar_w), for the daylight test
        self._cycle: dict | None = None
        self._below_end = 0
        self._elevated_since: float | None = None
        self._writes = 0
        self._window_day = None
        self._ticks = 0
        # The reserve the guards are measured from: the policy floor, or the discharge
        # floor the strategy last wrote when that is higher. See observe().
        self._reserve_now = float(reserve_floor_pct)
        self._margin_now = SIZE_MARGIN
        self._init_ledger()

    def _held(self):
        if self._cycle and self._cycle.get("timer_id"):
            return self._cycle["timer_id"], self._cycle.get("slot_end")
        return None

    # -- introspection for the log line ------------------------------------------------
    @property
    def writes_used(self) -> int:
        return self._writes

    @property
    def has_history(self) -> bool:
        return bool(self._hist)

    @property
    def busy(self) -> bool:
        """Mid-cycle, whether or not a slot actually landed. The load follower asks this
        and stands down when it is True: two modules writing slots at once would
        double-count straight into an export. True even with no slot, because a create
        may be one sub-tick away."""
        return self._cycle is not None

    @property
    def ticks_seen(self) -> int:
        return self._ticks

    def status(self, now: _dt.datetime) -> str:
        """One line saying what the fast path can see. For the heartbeat.

        Exists because the sub-tick is deliberately silent unless it writes, which makes
        'no compressor ran' and 'the fast loop has stalled' look identical in the log --
        and on a quiet evening the second one could hide for days.
        """
        base = self._baseline(now.timestamp())
        where = "peak" if (self.tariff and self.tariff.is_peak(now)) else "off-peak"
        if self._cycle:
            if not self._cycle.get("timer_id"):
                state = "cycle running, no slot"
            elif self._cycle.get("delete_pending"):
                state = (f"cycle running, withdrawing its {self._cycle.get('slot_w')} W "
                         f"slot (delete not confirmed)")
            else:
                state = f"cycle running, slot {self._cycle.get('slot_w')} W"
        else:
            state = "idle"
        if self._orphans:
            state += f", {len(self._orphans)} unconfirmed slot(s) being withdrawn"
        return (f"{where}, {state}, baseline "
                f"{'--' if base is None else f'{base:.0f} W'}, "
                f"{self._writes}/{self.max_writes} writes today, "
                f"{self._ticks} sub-ticks")

    def seed(self, rows) -> None:
        """Backfill baseline history from the logger's own rows: [(ts, load_w)].

        Without this a restart is BLIND. The baseline is built only from samples this
        process has seen, so a freshly started controller cannot tell quiet from loaded
        for the first minute or two -- and `Restart=always` means restarts happen. Worse,
        a restart landing mid-cycle absorbs the compressor as its idea of normal, misses
        that cycle entirely, and then has to wait out REBASELINE_S to recover. The logger
        has been sampling all along; there is no reason to start from nothing.

        Seeds only when empty, so it can be called freely on the hot path.
        """
        if self._hist or not rows:
            return
        self._hist = sorted((float(ts), float(w)) for ts, w in rows if w is not None)

    @property
    def slot(self) -> dict | None:
        return dict(self._cycle) if self._cycle else None

    def note_write(self, action: Action, ok: bool = True) -> None:
        """Record what the caller actually did, so the budget counts real device writes.

        A failed write still counts: the packet went out, and a controller that retried
        for free on every failure would have no ceiling at all on a bad day.

        SHADOW CALLS THIS TOO, with ok=True. The whole question a shadow run exists to
        answer is how many writes a real day would produce, and a shadow that did not
        advance its own state would re-propose the same create on every sub-tick and
        report a storm the live path would never make.
        """
        if not action.is_write:
            return
        self._writes += 1
        if action.kind == "create":
            if ok:
                self._cycle["timer_id"] = action.timer_id
                self._cycle["slot_w"] = action.watts
                self._cycle["slot_end"] = action.end_ts
                self._cycle["last_write_ts"] = action.start_ts
            else:                       # not VERIFIED: forget the slot, keep the cycle
                self._cycle["timer_id"] = None
                # ...but if the transport handed back an id, packets went out and the
                # slot may be live with nobody managing it. Hand it to the ledger.
                self.add_orphan(action.timer_id, action.end_ts)
        elif action.kind == "modify":
            if ok:
                self._cycle["slot_w"] = action.watts
                self._cycle["slot_end"] = action.end_ts
                self._cycle["last_write_ts"] = action.start_ts
            elif self._cycle is not None and self._cycle.get("timer_id"):
                # A Modify that cannot be verified means the slot is no longer known to
                # be what the state says: it may have vanished (expired while the loop
                # was blocked, removed in the app, unit reboot) or be holding either
                # setpoint. Re-sending the Modify every sub-tick got nowhere until the
                # daily ceiling. Stop tracking it, have it withdrawn, and leave the rest
                # of this cycle to the unit's own dispatch.
                ends = [e for e in (self._cycle.get("slot_end"), action.end_ts)
                        if e is not None]
                self.add_orphan(self._cycle["timer_id"], max(ends) if ends else None)
                self._cycle.update(timer_id=None, slot_w=None, slot_end=None)
        elif action.kind == "delete":
            if ok:
                self._cycle = None
                self._below_end = 0
            elif self._cycle is not None:
                # A delete that did NOT land keeps the cycle, so the next sub-tick asks
                # again: the alternative is forgetting a slot that is still discharging
                # the pack and waiting out its expiry. Deletes are exempt from the write
                # ceiling for the same reason.
                self._cycle["delete_pending"] = True

    def note_unsent(self, action: Action) -> None:
        """The caller could not send `action` at all (rate-limited): no packet left, so
        nothing is counted. A create has already opened its cycle in _maybe_start; close
        it again so the next sample re-detects the start instead of sitting out the whole
        cycle as "running, no slot"."""
        if action.kind == "create" and self._cycle is not None \
                and not self._cycle.get("timer_id"):
            self._cycle = None
            self._below_end = 0

    # -- the decision ------------------------------------------------------------------
    def observe(self, now: _dt.datetime, load_w: float, solar_w: float,
                soc_pct: float, live_floor_pct: float | None = None,
                hold: str | None = None) -> Action:
        """`live_floor_pct` is the discharge floor the strategy tick last WROTE to the
        unit (OnGridLoadStopDSGSOC, in percent). A slot discharges regardless of that
        floor, so the guard here has to honour it itself: once a slot ran the
        pack from 31% to 25% under a 30% floor because this compared against the static
        policy reserve. The higher of the two is used.

        `hold` is why the strategy tick is charging or holding the pack (top-up, FILL,
        EV hold), or None. It stops the OFF-PEAK branch only; inside the peak window
        pre-positioning carries on.
        """
        ts = now.timestamp()
        in_peak = bool(self.tariff and self.tariff.is_peak(now))
        self._ticks += 1
        self._record_solar(ts, solar_w)
        self._record_recent(ts, load_w, solar_w)

        # One peak window per day, so the day rolling over is the window rolling over.
        if self._window_day != now.date():
            self._window_day, self._writes = now.date(), 0

        # Which SoC floor applies right now. At peak the job is to cover the load down to
        # the reserve; off-peak it is only to use a pack that is too full to be doing
        # anything else, so the floor is far higher and the rule stops on its own.
        reserve = float(self.reserve_floor_pct)
        if live_floor_pct is not None:
            reserve = max(reserve, float(live_floor_pct))
        self._reserve_now = reserve
        # Judged per decision, not per cycle: a cycle that starts at 15:58 is a peak
        # cycle from the peak start.
        self._margin_now = SIZE_MARGIN if in_peak else OFFPEAK_SIZE_MARGIN
        if in_peak:
            floor_pct = reserve + SOC_MARGIN_PCT
        else:
            ok, why = self._offpeak_ok(ts)
            if ok and hold:
                ok, why = False, hold
            if not ok:
                if self._cycle and self._cycle.get("timer_id"):
                    return self._delete(f"off-peak and {why} -- handing the load back")
                self._cycle = None
                self._record_idle(ts, load_w)
                return _none(f"off-peak: {why}")
            floor_pct = max(OFFPEAK_MIN_SOC_PCT, reserve + SOC_MARGIN_PCT)

        if self._cycle is None:
            self._record_idle(ts, load_w)
            return self._maybe_start(ts, load_w, solar_w, soc_pct, floor_pct, in_peak)
        return self._track(ts, load_w, solar_w, soc_pct, floor_pct)

    # -- internals ---------------------------------------------------------------------
    def _record_idle(self, ts: float, load_w: float) -> None:
        """Baseline history is kept only while NO cycle is running, and only while the
        load is actually near the baseline.

        Two ways this goes wrong if written naively. If history kept filling DURING a
        cycle, the baseline would climb to meet the compressor within a few minutes, the
        step would read as zero, and the cycle would be declared over while the
        compressor was still running.

        The subtler one, and a real bug caught by the EV test: if history keeps filling
        while the load sits at some elevated level we have declined to serve -- the car
        charging at ~7 kW -- then the median spends several minutes PART WAY up, and the
        apparent step passes down through the compressor range on its way. A 7 kW car
        then reads as a 3.5 kW compressor and buys a slot. So an elevated sample is not
        folded in at all; instead, a level that HOLDS for REBASELINE_S is accepted as the
        new normal and the history is restarted around it. Twenty minutes is comfortably
        longer than the 9-minute median cycle, so a compressor can never earn it.
        """
        base = self._baseline(ts)
        if base is not None and abs(load_w - base) >= START_STEP_W:
            # ASYMMETRIC, and the asymmetry is the point. A level far ABOVE the baseline
            # is exactly what we must not absorb -- it is a compressor or the car -- so it
            # has to hold for REBASELINE_S, comfortably longer than any cycle, before we
            # believe it. A level far BELOW the baseline is the opposite: nothing about an
            # appliance makes the house quieter, so a sustained drop means the BASELINE is
            # wrong, not the sample. That happens for real -- a controller restarting
            # mid-cycle seeds itself from history dominated by the running compressor, and
            # would otherwise stay blind to the next several cycles waiting out a 20-minute
            # timer. Let it correct downward in two minutes.
            hold = REBASELINE_S if load_w > base else DROP_REBASELINE_S
            if self._elevated_since is None:
                self._elevated_since = ts
                return                          # the FIRST off-baseline sample is held
                                                # out too -- falling through to the append
                                                # here put one compressor reading into
                                                # every baseline, which is harmless in a
                                                # long history and decisive in a short one
            if ts - self._elevated_since < hold:
                return                          # not ours to average in yet
            self._hist = []                     # this IS the house now; start again here
            self._elevated_since = None
        else:
            self._elevated_since = None
        self._hist.append((ts, load_w))
        cutoff = ts - BASELINE_WINDOW_S
        self._hist = [r for r in self._hist if r[0] >= cutoff]

    def _record_recent(self, ts: float, load_w: float, solar_w: float) -> None:
        """Short rolling window used by the TRACKING side only. Unlike `_hist` this is
        kept during a cycle -- it is what the cycle is judged against."""
        self._recent.append((ts, float(load_w), float(solar_w or 0.0)))
        cutoff = ts - TRACK_WINDOW_S
        self._recent = [r for r in self._recent if r[0] >= cutoff]

    def _tracked(self, load_w: float, solar_w: float,
                 q: "float | None" = TRACK_QUANTILE) -> tuple[float, float]:
        """(load, solar) the tracking side should reason about: quantile `q` of the
        recent window (its trimmed mean when q is None), falling back to the raw sample
        before the window has filled.

        Netting is left to the caller, but both series are quantiled over the SAME
        window so a load trough is never paired with a PV peak from a different minute.
        """
        if len(self._recent) < 2:
            return load_w, (solar_w or 0.0)
        if q is None:
            # Trimmed mean: with five or more samples the highest and lowest are dropped,
            # so one spike does not grow the slot for the rest of its life.
            def tmean(v):
                v = sorted(v)
                if len(v) >= 5:
                    v = v[1:-1]
                return sum(v) / len(v)
            return (tmean(r[1] for r in self._recent), tmean(r[2] for r in self._recent))
        idx = lambda n: int(q * (n - 1))
        loads = sorted(r[1] for r in self._recent)
        solars = sorted(r[2] for r in self._recent)
        return loads[idx(len(loads))], solars[idx(len(solars))]

    def _record_solar(self, ts: float, solar_w: float) -> None:
        self._solar.append((ts, float(solar_w or 0.0)))
        cutoff = ts - DAYLIGHT_LOOKBACK_S
        self._solar = [r for r in self._solar if r[0] >= cutoff]

    def _daylight(self) -> bool:
        """Is the sun up? Judged on the rolling MAX, never the latest sample.

        With the pack full the array makes only what the house is asking for, so PV can
        read almost zero in the afternoon under strong sun (seen on one installation). An instantaneous test would
        call that nightfall and switch the rule off exactly when it is most useful.
        """
        return any(w >= DAYLIGHT_PV_W for _, w in self._solar)

    def _offpeak_ok(self, ts: float) -> tuple[bool, str]:
        if not self.offpeak:
            return False, "off-peak coverage is handed to the load follower"
        if not self._daylight():
            return False, "the sun is down, so nothing would refill the pack"
        return True, "daylight and the pack is full enough to lend"

    def wants_fast_cadence(self, now: _dt.datetime, soc_pct: float) -> bool:
        """Should the caller be sampling and deciding every few seconds right now?

        Inside the peak window: always. Outside it: only when the off-peak rule could
        actually fire, i.e. daylight and a pack above the floor. This is not an
        optimisation -- off-peak compressor cycles measured 3 to 13 minutes on one installation,
        so a 300 s loop would see one sample of a cycle, or none, and the rule would
        quietly never fire. The caller is expected to slow back down when this is False,
        which keeps the extra sampling to the hours where it buys something.
        """
        if self.tariff is not None and self.tariff.is_peak(now):
            return True
        if not self.offpeak:
            return False            # the follower asks for its own cadence instead
        return self._daylight() and soc_pct >= OFFPEAK_MIN_SOC_PCT

    def _baseline(self, ts: float) -> float | None:
        rows = [w for t, w in self._hist if t <= ts - BASELINE_LOOKBACK_S]
        if len(rows) < MIN_BASELINE_SAMPLES:
            return None
        return statistics.median(rows)

    def _size(self, load_w: float, solar_w: float, margin: "float | None" = None,
              cap_solar_w: "float | None" = None) -> int:
        """AC watts to ask for. A SLOT IS THE TOTAL of battery plus solar, not the pack
        on top of the array (observed on one installation in the peak window too: with
        sun under a slot of this module's, solar plus battery stayed within a few tens of
        watts of the slot and the grid carried about the solar amount).
        So what is asked for is the house. Whether a slot is worth having is still
        judged on house-less-PV: under MIN_SLOT_W of that, this returns it unchanged and
        the callers decline, exactly as before.

        And never more than the array's output plus MAX_PACK_W: the pack is not asked
        for more than that, whatever the house is drawing. The grid carries the rest.
        `cap_solar_w` is the array figure for that cap when it differs from the one the
        house is netted against (the resize nets on the mean but caps on the p25, the
        same figure the over-the-limit test reads).
        """
        # Worth having is judged on the bare shortfall: with SIZE_MARGIN over 1 the margin
        # would otherwise lift a 777 W shortfall over the 800 W floor.
        short = load_w - max(0.0, solar_w or 0.0)
        if short < MIN_SLOT_W:
            return int(max(0.0, short))     # floored, so it stays under MIN_SLOT_W
        margin = SIZE_MARGIN if margin is None else margin     # read at call time
        cap_sun = solar_w if cap_solar_w is None else cap_solar_w
        pack_cap = max(0.0, cap_sun or 0.0) + MAX_PACK_W    # the pack's share <= MAX_PACK_W
        return int(round(min(MAX_SLOT_W, pack_cap, max(0.0, load_w * margin))))

    def _budget_left(self) -> bool:
        return self._writes < self.max_writes

    def _delete(self, reason: str) -> Action:
        tid = self._cycle.get("timer_id") if self._cycle else None
        # A delete is ALWAYS allowed through the budget. Refusing one would mean leaving
        # the unit discharging to a schedule nobody is watching, which is the one failure
        # this module must not have.
        return Action("delete", None, tid, None, None, reason)

    def _maybe_start(self, ts, load_w, solar_w, soc_pct, floor_pct, in_peak) -> Action:
        base = self._baseline(ts)
        if base is None:
            return _none("no baseline yet (needs quiet history before a step is readable)")
        step = load_w - base
        if step < START_STEP_W:
            return _none(f"no compressor start: load is {step:+.0f} W off a {base:.0f} W "
                         f"baseline")
        if step > MAX_STEP_W:
            return _none(f"step {step:.0f} W is too big for a compressor (EV charger is "
                         f"~7 kW) -- not pre-positioning for it")
        if soc_pct <= floor_pct:
            if in_peak:
                what = ("discharge floor the strategy set"
                        if self._reserve_now > self.reserve_floor_pct else "reserve floor")
                return _none(f"SoC {soc_pct:.0f}% is within {SOC_MARGIN_PCT:.0f}% of the "
                             f"{self._reserve_now:.0f}% {what}")
            return _none(f"SoC {soc_pct:.0f}% is below the {floor_pct:.0f}% off-peak "
                         f"floor -- the rest of the pack belongs to the peak window")
        watts = self._size(load_w, solar_w, self._margin_now)
        if watts < MIN_SLOT_W:
            return _none(f"only {watts} W would fall to the grid ({solar_w:.0f} W of sun)")
        if not self._budget_left():
            return _none(f"write ceiling reached ({self._writes}/{self.max_writes} this "
                         f"today) -- declining to cover this cycle")
        if self._orphans:
            return _none(f"{len(self._orphans)} slot(s) written but never confirmed are "
                         f"still being withdrawn -- not stacking a new one on top")
        # The cycle exists from here whether or not the write lands; note_write() fills in
        # the slot. Its baseline is frozen now, while we still have a clean one.
        self._cycle = {"started_ts": ts, "baseline_w": base, "timer_id": None,
                       "slot_w": None, "slot_end": None, "last_write_ts": ts}
        self._below_end = 0
        # The tracking window is about THIS cycle, so it starts here. Left carrying the
        # quiet samples from before the compressor, its low quantile would still read as
        # the baseline for the first few sub-ticks and the cycle would be declared over
        # 30 seconds after it began -- create, delete, create, which is the write storm
        # with extra steps.
        self._recent = [(ts, load_w, float(solar_w or 0.0))]
        start = int(ts)
        where = "" if in_peak else " (OFF-PEAK: full pack, sun up -- PV first, pack for "\
                                  "the rest, grid last)"
        return Action("create", watts, None, start, start + SLOT_MAX_S,
                      f"compressor start: {step:+.0f} W over a {base:.0f} W baseline, "
                      f"covering {watts} W{where}")

    def _track(self, ts, load_w, solar_w, soc_pct, floor_pct) -> Action:
        c = self._cycle
        # Both the end test and the resize read the smoothed window, never the latest
        # sample -- see TRACK_WINDOW_S for the oscillating load that once cost four and a half
        # minutes of exporting.
        raw_load, raw_solar = load_w, solar_w
        load_w, solar_w = self._tracked(raw_load, raw_solar)
        step = load_w - c["baseline_w"]

        if step <= END_STEP_W:
            self._below_end += 1
            if self._below_end >= END_CONFIRM:
                if not c.get("timer_id"):
                    self._cycle = None
                    self._below_end = 0
                    return _none("cycle ended (no slot is held)")
                return self._delete(f"cycle over: load back within {step:+.0f} W of its "
                                    f"{c['baseline_w']:.0f} W baseline")
            return _none(f"load dropped ({step:+.0f} W) -- waiting for {END_CONFIRM} "
                         f"samples before calling the cycle over")
        self._below_end = 0

        if soc_pct <= floor_pct and c.get("timer_id"):
            return self._delete(f"SoC {soc_pct:.0f}% hit the {floor_pct:.0f}% guard "
                                f"mid-cycle")

        if not c.get("timer_id"):
            return _none("cycle running but no slot held (a slot write did not land); "
                         "the unit's own dispatch has it")

        size_load, size_solar = self._tracked(raw_load, raw_solar, SIZE_QUANTILE)
        want = self._size(size_load, size_solar, self._margin_now, cap_solar_w=solar_w)
        expiring = c["slot_end"] is not None and ts >= c["slot_end"] - RENEW_MARGIN_S
        held_w = c["slot_w"] or 0
        moved = want - held_w >= RESIZE_UP_DEADBAND_W or held_w - want >= RESIZE_DEADBAND_W
        # The sun has fallen under a slot sized when there was more of it: the pack is
        # now making up the difference, past MAX_PACK_W. The resize deadband is for the
        # house moving; it must not hold the pack over its limit.
        over_w = (c["slot_w"] or 0) - max(0.0, solar_w) - MAX_PACK_W
        over_cap = over_w > PACK_CAP_SLACK_W and want < (c["slot_w"] or 0)
        if over_cap:
            moved = True
        # The compressor has just stopped: the latest sample is back near the baseline
        # while the window mean is still on its way down. The END test deletes the slot
        # within END_CONFIRM samples, so a shrink now is a write that buys nothing.
        shrinking = moved and not over_cap and not expiring and want < held_w
        if shrinking and raw_load - c["baseline_w"] <= END_STEP_W:
            return _none(f"load is back near its {c['baseline_w']:.0f} W baseline -- "
                         f"waiting for the end test rather than shrinking the slot")
        if shrinking:
            since_low = c.setdefault("shrink_since", ts)
            if ts - since_low < SHRINK_HOLD_S:
                return _none(f"target fell to {want} W; holding {c['slot_w']} W until it "
                             f"has stayed down {SHRINK_HOLD_S} s")
        else:
            c.pop("shrink_since", None)
        if not (expiring or moved):
            band = RESIZE_UP_DEADBAND_W if want > held_w else RESIZE_DEADBAND_W
            return _none(f"slot at {c['slot_w']} W is within {band:.0f} W of "
                         f"the {want} W target -- leaving it alone")
        since = ts - (c["last_write_ts"] or 0)
        # ...nor may the pacing floor: a cloud 30 s after the create used to leave the
        # pack over its limit for the rest of the 90 s. (The client's own 30 s limiter
        # still applies.)
        if since < MIN_WRITE_GAP_S and not expiring and not over_cap:
            return _none(f"target moved to {want} W but the last write was {since:.0f}s "
                         f"ago (min {MIN_WRITE_GAP_S}s)")
        if want < MIN_SLOT_W:
            return self._delete(f"target fell to {want} W -- not worth holding a slot")
        if not self._budget_left():
            return _none(f"write ceiling reached ({self._writes}/{self.max_writes}) -- "
                         f"holding the slot at {c['slot_w']} W")
        why = "slot about to expire mid-cycle" if expiring else \
              f"target moved {c['slot_w']} -> {want} W"
        return Action("modify", want, c["timer_id"], int(ts), int(ts) + SLOT_MAX_S, why)
