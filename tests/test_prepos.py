"""HVAC pre-positioning: does it cover a cycle, and does it stay inside its write budget?

The first shadow implementation proposed a fresh slot on EVERY tick through a compressor
cycle. These tests exist mainly to pin down that it does not -- the behaviour being
bought here is "one create, maybe a resize, one delete, per cycle", and everything else
is a guard around that.
"""
import datetime as _dt
import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.adaptive import prepos
from solar_follower.adaptive.prepos import Prepositioner


class FakeTariff:
    """Peak 17:00-20:00, which is this site's real window."""
    name = "fake"

    def is_peak(self, now):
        return 17 <= now.hour < 20


BASE_LOAD = 400.0
COMPRESSOR = 3600.0
RESERVE = 30.0


class Harness:
    """Drives a Prepositioner the way the controller does, at a fixed cadence.

    Crucially it also does what the controller does after each decision: tell the
    pre-positioner the action was taken. Without that the state machine never advances
    and every test would trivially see a create per sample.
    """

    def __init__(self, start=_dt.datetime(2026, 9, 20, 17, 0, 0), step_s=15,
                 reserve=RESERVE, max_writes=prepos.MAX_WRITES_PER_DAY):
        self.now = start
        self.step_s = step_s
        self.pp = Prepositioner(FakeTariff(), reserve, max_writes=max_writes)
        self.actions = []

    def run(self, seconds, load_w, solar_w=0.0, soc_pct=80.0, apply_ok=True):
        out = []
        for _ in range(int(seconds // self.step_s)):
            a = self.pp.observe(self.now, load_w, solar_w, soc_pct)
            if a.is_write:
                if a.kind == "create" and apply_ok:
                    a = a._replace(timer_id=str(a.start_ts))
                self.pp.note_write(a, ok=apply_ok)
                out.append(a)
                self.actions.append(a)
            self.now += _dt.timedelta(seconds=self.step_s)
        return out


class OneSlotPerCycle(unittest.TestCase):
    def test_a_whole_cycle_costs_one_create_and_one_delete(self):
        h = Harness()
        h.run(300, BASE_LOAD)                       # quiet: builds the baseline
        h.run(540, BASE_LOAD + COMPRESSOR)          # a 9-minute compressor cycle
        h.run(120, BASE_LOAD)                       # back to quiet
        kinds = [a.kind for a in h.actions]
        self.assertEqual(kinds, ["create", "delete"], f"got {kinds}")
        self.assertEqual(h.pp.writes_used, 2)

    def test_the_create_is_the_house_with_a_margin_under_sun_or_no_sun(self):
        # A slot is what battery PLUS solar deliver. An earlier version asked for the
        # house load less the sun, and with the sun up the grid then carried about the
        # solar amount at the peak price.
        for sun in (0.0, 1000.0):
            h = Harness()
            h.run(300, BASE_LOAD)
            a = h.run(60, BASE_LOAD + COMPRESSOR, solar_w=sun)[0]
            self.assertEqual(a.kind, "create")
            # Deliberately just OVER: under a slot the grid carries the house load above
            # it at the peak price, while an overshoot is exported at the lower export
            # credit.
            self.assertEqual(a.watts, int(round((BASE_LOAD + COMPRESSOR) * prepos.SIZE_MARGIN)))
            self.assertGreater(a.watts, BASE_LOAD + COMPRESSOR)

    def test_whether_a_slot_is_worth_having_is_still_judged_on_house_less_sun(self):
        pp = prepos.Prepositioner.__new__(prepos.Prepositioner)
        self.assertEqual(pp._size(4000.0, 3201.0), 799)         # 799 short: under the floor
        self.assertLess(pp._size(4000.0, 3201.0), prepos.MIN_SLOT_W)
        self.assertEqual(pp._size(4000.0, 3200.1), 799)         # 799.9: never rounded up
        # The margin does not lift a shortfall over the floor: 777 W x 1.03 would be 800.
        self.assertEqual(pp._size(4000.0, 3223.0), 777)
        self.assertEqual(pp._size(4000.0, 3200.0), 4120)        # 800 short: 1.03 x the house
        self.assertEqual(pp._size(9000.0, 2000.0), prepos.MAX_SLOT_W)
        self.assertEqual(prepos.MAX_SLOT_W, 6000.0)
        # Still under the car: a step this module accepts as a compressor (MAX_STEP_W)
        # on top of a 0.8 kW house cannot ask for the whole of an EV charger.
        self.assertLess(prepos.MAX_SLOT_W, 7000.0)
        self.assertEqual(pp._size(500.0, 900.0), 0)

    def test_the_pack_is_never_asked_for_more_than_6000_w(self):
        # Heat from a high discharge rate shortens the life of the pack, so the pack's
        # share of a slot is capped at 6 kW (a value chosen for one pack; adjust yours).
        # A slot is battery PLUS solar, so the pack's share is slot - solar.
        pp = prepos.Prepositioner.__new__(prepos.Prepositioner)
        self.assertEqual(prepos.MAX_PACK_W, 6000.0)
        for house, sun in ((5700.0, 0.0), (5700.0, 300.0), (5700.0, 1080.0), (9000.0, 0.0),
                           (9000.0, 700.0), (6400.0, 2500.0), (4000.0, 0.0), (5700.0, -40.0)):
            slot = pp._size(house, sun)
            self.assertLessEqual(slot - max(0.0, sun), prepos.MAX_PACK_W, (house, sun))
            self.assertLessEqual(slot, prepos.MAX_SLOT_W, (house, sun))
        # A 5.7 kW house is covered with or without sun (a 5.4 kW slot was observed to
        # draw 5315 W from the pack: inside the limit)...
        self.assertEqual(pp._size(5700.0, 0.0), 5871)
        self.assertEqual(pp._size(5656.0, 1080.0), 5826)
        # ...and a house past the limit is not: 6000 W, never more, sun or no sun.
        self.assertEqual(pp._size(9000.0, 0.0), 6000)
        self.assertEqual(pp._size(9000.0, 2500.0), 6000)
        # The pack term itself, with the slot ceiling out of the way.
        with mock.patch.object(prepos, "MAX_SLOT_W", 9000.0):
            self.assertEqual(pp._size(9000.0, 0.0), 6000)
            self.assertEqual(pp._size(9000.0, 700.0), 6700)
        # A house the cap does not reach is untouched.
        self.assertEqual(pp._size(4000.0, 0.0), 4120)

    def test_a_slot_sized_in_sunlight_comes_down_when_the_sun_goes(self):
        # Dusk inside a cycle: the 700 W resize deadband is for the house moving, and
        # must not leave the pack making up for the missing sun past its limit.
        # (Shown with a 5000 W pack limit: at today's 6000 W, equal to the slot ceiling,
        # no slot can put the pack over it.)
        with mock.patch.object(prepos, "MAX_PACK_W", 5000.0):
            h = Harness()
            h.run(300, 700.0, solar_w=900.0)
            house = 6000.0                              # a 5.3 kW step: still a compressor
            a = h.run(60, house, solar_w=900.0)[0]
            self.assertEqual((a.kind, a.watts), ("create", 5900))   # held to sun + 5000 W
            self.assertLessEqual(a.watts - 900.0, prepos.MAX_PACK_W)    # pack 4800 W
            # 500 W less sun: the pack would be at 5300 W. A 300 W move, under the 700 W
            # deadband, and made anyway.
            new = h.run(300, house, solar_w=400.0)
            self.assertEqual([(x.kind, x.watts) for x in new], [("modify", 5400)])
            self.assertLessEqual(new[0].watts - 400.0, prepos.MAX_PACK_W)
            # ...and a wobble inside the slack (pack at 5100 W) buys no write.
            self.assertEqual(h.run(120, house, solar_w=300.0), [])

    def test_and_it_does_not_wait_out_the_90_s_pacing_floor_to_do_it(self):
        # A cloud half a minute after the create: the pack was over its limit for the
        # rest of the pacing floor.
        with mock.patch.object(prepos, "MAX_PACK_W", 5000.0):
            h = Harness()
            h.run(300, 700.0, solar_w=900.0)
            made = h.run(30, 6000.0, solar_w=900.0)
            self.assertEqual([(x.kind, x.watts) for x in made], [("create", 5900)])
            t0 = h.now
            new = h.run(240, 6000.0, solar_w=0.0)
            self.assertEqual([(x.kind, x.watts) for x in new], [("modify", 5000)])
            # As soon as the smoothed sun says so, well inside the 90 s floor.
            gap = (_dt.datetime.fromtimestamp(new[0].start_ts) - t0).total_seconds() + 15
            self.assertLess(gap, prepos.MIN_WRITE_GAP_S)
            # A negative solar reading is no sun, not a reason to ask the pack for less.
            pp = prepos.Prepositioner.__new__(prepos.Prepositioner)
            self.assertEqual(pp._size(5700.0, -300.0), 5000)

    def test_three_cycles_cost_six_writes_not_one_per_tick(self):
        h = Harness()
        for _ in range(3):
            h.run(300, BASE_LOAD)
            h.run(540, BASE_LOAD + COMPRESSOR)
        h.run(120, BASE_LOAD)
        self.assertEqual([a.kind for a in h.actions],
                         ["create", "delete"] * 3)
        # 36 sub-ticks of compressor per cycle; a per-tick implementation would be >100.
        self.assertEqual(h.pp.writes_used, 6)

    def test_the_slot_self_expires_so_a_dead_controller_cannot_strand_it(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        a = h.run(60, BASE_LOAD + COMPRESSOR)[0]
        self.assertEqual(a.end_ts - a.start_ts, prepos.SLOT_MAX_S)


class Resizing(unittest.TestCase):
    def test_a_small_drift_does_not_buy_a_write(self):
        for drift in (prepos.RESIZE_UP_DEADBAND_W / 3, -prepos.RESIZE_DEADBAND_W / 2):
            h = Harness()
            h.run(300, BASE_LOAD)
            h.run(120, BASE_LOAD + COMPRESSOR)
            h.run(300, BASE_LOAD + COMPRESSOR + drift)
            self.assertEqual([a.kind for a in h.actions], ["create"], drift)

    def test_a_slot_grows_sooner_than_it_shrinks(self):
        # Every watt under the house load is grid at the peak price, so a rise
        # past RESIZE_UP_DEADBAND_W is followed; a fall must reach RESIZE_DEADBAND_W.
        self.assertLess(prepos.RESIZE_UP_DEADBAND_W, prepos.RESIZE_DEADBAND_W)
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(120, BASE_LOAD + COMPRESSOR)
        new = h.run(300, BASE_LOAD + COMPRESSOR + 400.0)
        self.assertTrue(new and all(a.kind == "modify" for a in new), new)
        # It settles within the grow band of the target: closer is not worth a write.
        target = int(round((BASE_LOAD + COMPRESSOR + 400.0) * prepos.SIZE_MARGIN))
        self.assertLess(target - new[-1].watts, prepos.RESIZE_UP_DEADBAND_W)
        self.assertGreater(new[-1].watts, int(round((BASE_LOAD + COMPRESSOR) * prepos.SIZE_MARGIN)))
        # The same 400 W back down is under the shrink band (400 x 1.03 > 400, so use 350).
        self.assertEqual(h.run(300, BASE_LOAD + COMPRESSOR + 400.0 - 350.0), [])

    def test_an_alternating_load_does_not_end_the_cycle(self):
        # The resize reads the median now, but the END test still reads the low quantile
        # against the baseline: a load alternating 3.2 / 4.2 kW over it stays one cycle.
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(15, BASE_LOAD + 3200.0)
        for _ in range(12):
            h.run(15, BASE_LOAD + 3200.0)
            h.run(15, BASE_LOAD + 4200.0)
        kinds = [a.kind for a in h.actions]
        self.assertNotIn("delete", kinds)
        self.assertEqual(kinds[0], "create")

    def test_a_real_move_resizes_in_place_rather_than_rebuilding(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(180, BASE_LOAD + COMPRESSOR)
        h.run(180, BASE_LOAD + COMPRESSOR + 2000.0)   # e.g. the sun going behind cloud
        kinds = [a.kind for a in h.actions]
        # The 90 s mean climbs over two windows, so the slot may follow it in two paced
        # steps; it is never rebuilt.
        self.assertEqual(kinds[0], "create")
        self.assertTrue(1 <= kinds.count("modify") <= 2 and len(kinds) == 1 + kinds.count("modify"),
                        f"got {kinds}")
        self.assertEqual(h.actions[-1].watts,
                         min(int(prepos.MAX_SLOT_W),
                             int(round((BASE_LOAD + COMPRESSOR + 2000.0) * prepos.SIZE_MARGIN))))


class SizingReview(unittest.TestCase):
    """Sizing just over the house load: growth, shrink and write counts."""

    def _writes(self, h):
        return [a for a in h.actions if a.is_write]

    def test_an_hour_of_in_cycle_swing_costs_few_writes(self):
        # Review: on a median the 7-sample window flipped between the two levels and
        # bought a resize every 90 s (35 an hour). On the mean it must not.
        for swing in (700.0, 1000.0, 1450.0):
            h = Harness()
            h.run(300, BASE_LOAD)
            lo = BASE_LOAD + 3200.0
            for _ in range(120):                     # an hour, alternating every sample
                h.run(15, lo)
                h.run(15, lo + swing)
            self.assertLessEqual(len(self._writes(h)), 10, swing)

    def test_the_resize_follows_the_window_mean(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        lo = BASE_LOAD + 3200.0
        for _ in range(20):
            h.run(15, lo)
            h.run(15, lo + 1000.0)
        held = h.pp.slot["slot_w"]
        self.assertAlmostEqual(held, (lo + 500.0) * prepos.SIZE_MARGIN, delta=200)

    def test_a_rise_right_after_the_create_waits_for_the_pacing_floor(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        made = h.run(15, BASE_LOAD + COMPRESSOR)
        self.assertEqual([a.kind for a in made], ["create"])
        t0 = h.now
        new = h.run(150, BASE_LOAD + COMPRESSOR + 600.0)
        self.assertTrue(new)
        gap = (_dt.datetime.fromtimestamp(new[0].start_ts) - t0).total_seconds() + 15
        self.assertGreaterEqual(gap, prepos.MIN_WRITE_GAP_S)

    def test_a_small_fall_waits_for_the_renewal_which_shrinks_it(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(120, BASE_LOAD + COMPRESSOR)
        held = h.pp.slot["slot_w"]
        fallen = BASE_LOAD + COMPRESSOR - 300.0     # 309 W of target: under the band
        new = h.run(prepos.SLOT_MAX_S - prepos.RENEW_MARGIN_S - 120 - 60, fallen)
        self.assertEqual(new, [])
        renew = h.run(120, fallen)
        self.assertEqual([a.kind for a in renew], ["modify"])
        self.assertLess(renew[0].watts, held)
        self.assertEqual(renew[0].watts, int(round(fallen * prepos.SIZE_MARGIN)))

    def test_a_real_fall_shrinks_after_the_hold(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(180, BASE_LOAD + COMPRESSOR + 1500.0)
        new = h.run(300, BASE_LOAD + COMPRESSOR)
        self.assertEqual([a.kind for a in new], ["modify"])
        self.assertEqual(new[0].watts, int(round((BASE_LOAD + COMPRESSOR) * prepos.SIZE_MARGIN)))

    def test_a_single_spike_does_not_grow_the_slot(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(120, BASE_LOAD + COMPRESSOR)
        for _ in range(10):                          # a +2500 W sample every 5 minutes
            h.run(15, BASE_LOAD + COMPRESSOR + 2500.0)
            h.run(285, BASE_LOAD + COMPRESSOR)
        kinds = [a.kind for a in self._writes(h)]
        # One create and the renewals only (a 900 s slot renewed over ~52 minutes).
        self.assertEqual(kinds.count("create"), 1)
        self.assertLessEqual(kinds.count("modify"), 4, kinds)

    def test_a_cycle_that_starts_off_peak_grows_to_the_peak_margin_at_17(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 16, 52, 0))
        h.run(300, BASE_LOAD, solar_w=600.0, soc_pct=100.0)
        made = h.run(30, BASE_LOAD + COMPRESSOR, solar_w=600.0, soc_pct=100.0)
        self.assertEqual(made[0].watts,
                         int(round((BASE_LOAD + COMPRESSOR) * prepos.OFFPEAK_SIZE_MARGIN)))
        new = h.run(300, BASE_LOAD + COMPRESSOR, solar_w=600.0, soc_pct=100.0)
        self.assertEqual([a.kind for a in new], ["modify"])
        self.assertEqual(new[0].watts, int(round((BASE_LOAD + COMPRESSOR) * prepos.SIZE_MARGIN)))
        self.assertGreaterEqual(_dt.datetime.fromtimestamp(new[0].start_ts).hour, 17)

    def test_a_compressor_stop_is_a_delete_with_no_shrink_before_it(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(300, BASE_LOAD + COMPRESSOR)
        end = h.run(120, BASE_LOAD)
        self.assertEqual([a.kind for a in end], ["delete"])

    def test_a_second_fall_soon_after_a_shrink_is_followed(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(180, BASE_LOAD + COMPRESSOR + 1600.0)
        first = h.run(300, BASE_LOAD + COMPRESSOR + 800.0)
        second = h.run(300, BASE_LOAD + COMPRESSOR)
        self.assertEqual([a.kind for a in first], ["modify"])
        self.assertEqual([a.kind for a in second], ["modify"])
        self.assertEqual(second[0].watts, int(round((BASE_LOAD + COMPRESSOR) * prepos.SIZE_MARGIN)))

    def test_a_busy_noisy_day_stays_clear_of_the_ceiling(self):
        import random
        rnd = random.Random(1001)
        h = Harness(start=_dt.datetime(2026, 9, 20, 16, 0, 0))
        for _ in range(21):                          # 21 cycles in five hours
            for _ in range(int(420 // 15)):
                h.run(15, BASE_LOAD + rnd.uniform(-150, 150))
            for _ in range(int(420 // 15)):
                h.run(15, BASE_LOAD + COMPRESSOR + rnd.uniform(-500, 500))
        self.assertLessEqual(h.pp.writes_used, 63)
        self.assertLess(h.pp.writes_used, prepos.MAX_WRITES_PER_DAY)

    def test_under_a_lower_pack_limit_a_noisy_sun_is_not_a_write_storm(self):
        import random
        rnd = random.Random(7)
        with mock.patch.object(prepos, "MAX_PACK_W", 4000.0):
            h = Harness()
            h.run(300, 700.0, solar_w=1500.0)
            sun = 1500.0
            for _ in range(240):                     # an hour of falling, noisy sun
                sun = max(0.0, sun - 6.0)
                h.run(15, 6000.0, solar_w=max(0.0, sun + rnd.uniform(-300, 300)))
            w = self._writes(h)
            gaps = [(b.start_ts - a.start_ts) for a, b in zip(w, w[1:])
                    if a.start_ts and b.start_ts]
            fast = sum(1 for g in gaps if g < prepos.MIN_WRITE_GAP_S)
            # Pulling the pack back under its limit skips the 90 s pacing on purpose, so a
            # few fast writes are expected.
            self.assertLessEqual(len(w), 12, len(w))
            self.assertLessEqual(fast, 5, gaps)

    def test_resizes_are_paced(self):
        """Even a load walking steadily upward must not buy a write per sub-tick."""
        h = Harness()
        h.run(300, BASE_LOAD)
        load = BASE_LOAD + COMPRESSOR
        for _ in range(12):                 # 12 x 15 s = 3 minutes of rising load
            load += prepos.RESIZE_DEADBAND_W
            h.run(15, load)
        mods = [a for a in h.actions if a.kind == "modify"]
        elapsed = 12 * 15
        self.assertLessEqual(len(mods), elapsed // prepos.MIN_WRITE_GAP_S + 1)


class OffPeakFullPack(unittest.TestCase):
    """Above the off-peak floor and in daylight, cover the compressor from the pack.

    The unit will not discharge outside its own plan window whatever its SoC, so without
    this a compressor that runs shortly before the window is carried by the grid while
    the pack sits at 100%. Measured on one installation: several such cycles, grid at
    3.6-3.8 kW, battery at 0 W, SoC 100%.
    """
    SUN = 900.0

    def test_a_full_pack_in_daylight_covers_an_off_peak_cycle(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 15, 0, 0))
        h.run(300, BASE_LOAD, solar_w=self.SUN, soc_pct=100.0)
        h.run(300, BASE_LOAD + COMPRESSOR, solar_w=self.SUN, soc_pct=100.0)
        h.run(120, BASE_LOAD, solar_w=self.SUN, soc_pct=100.0)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        # A slot is battery PLUS solar: it is the house load, and the
        # sun is spent first inside it.
        # Off-peak keeps the old under-margin: an overshoot there exports a full pack.
        self.assertEqual(h.actions[0].watts,
                         int(round((BASE_LOAD + COMPRESSOR) * prepos.OFFPEAK_SIZE_MARGIN)))

    def test_below_the_off_peak_floor_the_evening_keeps_the_pack(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 15, 0, 0))
        soc = prepos.OFFPEAK_MIN_SOC_PCT - 1
        h.run(300, BASE_LOAD, solar_w=self.SUN, soc_pct=soc)
        h.run(300, BASE_LOAD + COMPRESSOR, solar_w=self.SUN, soc_pct=soc)
        self.assertEqual(h.actions, [])

    def test_it_stops_when_the_pack_falls_to_the_floor_mid_cycle(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 15, 0, 0))
        h.run(300, BASE_LOAD, solar_w=self.SUN, soc_pct=100.0)
        h.run(120, BASE_LOAD + COMPRESSOR, solar_w=self.SUN, soc_pct=100.0)
        h.run(120, BASE_LOAD + COMPRESSOR, solar_w=self.SUN,
              soc_pct=prepos.OFFPEAK_MIN_SOC_PCT - 0.5)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])

    def test_after_dark_it_does_nothing_however_full_the_pack(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 22, 0, 0))
        h.run(300, BASE_LOAD, solar_w=0.0, soc_pct=100.0)
        h.run(300, BASE_LOAD + COMPRESSOR, solar_w=0.0, soc_pct=100.0)
        self.assertEqual(h.actions, [])

    def test_daylight_survives_the_array_idling_at_a_full_pack(self):
        """At 100% SoC the array makes only what the house asks for, so PV read 2 W under
        636 W/m2 of sun. An instantaneous daylight test would call that night."""
        h = Harness(start=_dt.datetime(2026, 9, 20, 15, 0, 0))
        h.run(120, BASE_LOAD, solar_w=self.SUN, soc_pct=100.0)   # sun clearly up
        h.run(180, BASE_LOAD, solar_w=2.0, soc_pct=100.0)        # array idles: 2 W
        h.run(300, BASE_LOAD + COMPRESSOR, solar_w=2.0, soc_pct=100.0)
        self.assertEqual([a.kind for a in h.actions], ["create"],
                         "a throttled array must not read as nightfall")

    def test_a_slot_started_off_peak_survives_into_the_peak_window(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 16, 55, 0))
        h.run(300, BASE_LOAD, solar_w=self.SUN, soc_pct=100.0)
        h.run(300, BASE_LOAD + COMPRESSOR, solar_w=self.SUN, soc_pct=100.0)
        self.assertEqual([a.kind for a in h.actions], ["create"],
                         "crossing 17:00 mid-cycle must not tear the slot down")


class Guards(unittest.TestCase):
    def test_nothing_happens_outside_the_peak_window_after_dark(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 22, 0, 0))
        h.run(300, BASE_LOAD)
        h.run(540, BASE_LOAD + COMPRESSOR)
        self.assertEqual(h.actions, [])

    def test_peak_still_uses_the_reserve_floor_not_the_off_peak_one(self):
        """Inside peak the whole pack above the reserve is fair game -- the 90% off-peak
        floor must not leak into the window it exists to protect."""
        h = Harness()
        soc = prepos.OFFPEAK_MIN_SOC_PCT - 30
        h.run(300, BASE_LOAD, soc_pct=soc)
        h.run(300, BASE_LOAD + COMPRESSOR, soc_pct=soc)
        self.assertEqual([a.kind for a in h.actions], ["create"])

    def test_a_slot_does_not_outlive_the_peak_window(self):
        h = Harness(start=_dt.datetime(2026, 9, 20, 19, 52, 0))
        h.run(300, BASE_LOAD)
        h.run(240, BASE_LOAD + COMPRESSOR)      # runs through 20:00
        kinds = [a.kind for a in h.actions]
        self.assertEqual(kinds, ["create", "delete"], f"got {kinds}")

    def test_the_ev_charger_is_not_mistaken_for_a_compressor(self):
        """~7 kW on the house feed is the car. Covering it would empty the pack into it."""
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(300, BASE_LOAD + 7000.0)
        self.assertEqual(h.actions, [])

    def test_never_pre_positions_into_the_reserve(self):
        h = Harness()
        h.run(300, BASE_LOAD, soc_pct=RESERVE + 2)
        h.run(300, BASE_LOAD + COMPRESSOR, soc_pct=RESERVE + 2)
        self.assertEqual(h.actions, [])

    def test_a_pack_falling_to_the_reserve_mid_cycle_gives_the_slot_back(self):
        h = Harness()
        h.run(300, BASE_LOAD, soc_pct=80.0)
        h.run(120, BASE_LOAD + COMPRESSOR, soc_pct=80.0)
        h.run(120, BASE_LOAD + COMPRESSOR, soc_pct=RESERVE + 1)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])

    def test_sun_covering_the_whole_step_is_not_worth_a_slot(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(300, BASE_LOAD + COMPRESSOR, solar_w=BASE_LOAD + COMPRESSOR)
        self.assertEqual(h.actions, [])

    def test_no_baseline_no_decision(self):
        """Starting mid-cycle, the pre-positioner has no idea what quiet looks like."""
        h = Harness()
        h.run(60, BASE_LOAD + COMPRESSOR)
        self.assertEqual(h.actions, [])

    def test_a_brief_dip_does_not_end_the_cycle(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(120, BASE_LOAD + COMPRESSOR)
        h.run(15, BASE_LOAD)                     # one sample low: not yet believed
        h.run(120, BASE_LOAD + COMPRESSOR)
        self.assertEqual([a.kind for a in h.actions], ["create"])


class WriteCeiling(unittest.TestCase):
    def test_the_ceiling_stops_new_cycles(self):
        h = Harness(max_writes=2)
        h.run(300, BASE_LOAD)
        h.run(540, BASE_LOAD + COMPRESSOR)       # cycle 1: create + delete = budget gone
        h.run(300, BASE_LOAD)
        h.run(540, BASE_LOAD + COMPRESSOR)       # cycle 2: refused
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        self.assertEqual(h.pp.writes_used, 2)

    def test_a_delete_is_never_refused_by_the_ceiling(self):
        """The one failure this must not have: a slot left discharging because the
        budget ran out before it could be removed."""
        h = Harness(max_writes=1)
        h.run(300, BASE_LOAD)
        h.run(180, BASE_LOAD + COMPRESSOR)       # create spends the entire budget
        h.run(120, BASE_LOAD)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])

    def test_the_budget_resets_with_the_window(self):
        h = Harness(max_writes=2)
        h.run(300, BASE_LOAD)
        h.run(540, BASE_LOAD + COMPRESSOR)
        h.now += _dt.timedelta(days=1)
        h.run(300, BASE_LOAD)
        h.run(540, BASE_LOAD + COMPRESSOR)
        h.run(120, BASE_LOAD)
        self.assertEqual([a.kind for a in h.actions],
                         ["create", "delete", "create", "delete"])


class WritesThatDoNotLand(unittest.TestCase):
    def test_a_lost_create_is_not_retried_into_a_storm(self):
        """The unit's own dispatch still covers the cycle; do not thrash after it."""
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(300, BASE_LOAD + COMPRESSOR, apply_ok=False)
        self.assertEqual([a.kind for a in h.actions], ["create"])

    def test_a_lost_delete_is_asked_again(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(180, BASE_LOAD + COMPRESSOR)
        h.run(60, BASE_LOAD, apply_ok=False)      # deletes fail
        kinds = [a.kind for a in h.actions]
        self.assertEqual(kinds[0], "create")
        self.assertGreater(kinds.count("delete"), 1, "a failed delete must be re-asked")


if __name__ == "__main__":
    unittest.main()
