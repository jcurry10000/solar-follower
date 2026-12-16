"""Export when full: off-peak, pack full, sun up -- hold the follower's one slot just
above the array's output so the array runs free.

What has to be true, in order:
  1. OFF MEANS OFF. With the switch off nothing here runs.
  2. IT NEVER SPENDS THE EVENING. Every stand-down the house-load path has ends an export
     slot too, and the energy floor outranks the export's own SoC band.
  3. IT IS ONE SLOT, WRITTEN RARELY. A probe, then a size that follows the array, under
     the same deadband, pacing and ceiling as the house-load slot.

  4. THE PACK IS NOT WHAT GETS EXPORTED. A weak array, a pack supplying more than the
     headroom, a probe whose follow-up is lost, broken cloud and a big evening ahead all
     end it, and it does not come straight back.

The harness is a clock and a ledger, not a model of the unit: solar_w and battery_w are
whatever the test says they are. `capped()` is the one exception, for the tests about an
array held down by its own slot.
"""
import datetime as _dt
import os, sqlite3, sys, time, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller, follow
from solar_follower.adaptive.follow import Follower

from test_follow import FakeTariff, CAPACITY, RESERVE_FLOOR, PEAK_RESERVE

NOON = _dt.datetime(2026, 10, 4, 12, 0, 0)
HOUSE = 800.0               # a house between compressor runs
ARRAY = 3850.0              # an array running free
SUN = 780.0                 # W/m2, clear sky
PACK = 270.0                # W out of the pack under a sized slot (0.25 kWh in 55 min)
PACK_PROBE = 1050.0         # ...and under the 5000 W probe


def capped(potential_w):
    """solar_w for an array that could make `potential_w` but is held to the slot's
    watts by the slot, or to the house with no slot."""
    def solar(h):
        slot = h.fw.slot
        return min(potential_w, slot["watts"] if slot and slot.get("export") else HOUSE)
    return solar


class Harness:
    """tests/test_follow.py's Harness, plus the sun, the hold and a choice of which
    writes fail. Keeps the time of every action so pacing can be asserted."""

    def __init__(self, start=NOON, step_s=15, soc=100.0, export=True,
                 max_writes=follow.MAX_WRITES_PER_DAY, just_started=False, seed=True,
                 ride=False):
        """`just_started` leaves the follower's start-up latch on (off by default: most
        tests are about a controller that has been running). `seed` backfills a minute
        of a throttled array -- 800 W over an 800 W house -- as the controller does."""
        self.now = start
        self.step_s = step_s
        self.soc = soc
        self.fw = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY, max_writes=max_writes,
                           export_when_full=export, export_ride_array=ride)
        if not just_started:
            self.fw._export_startup_latch = False
        if seed:
            t0 = start.timestamp()
            self.fw.seed([(t0 - k * step_s, HOUSE, HOUSE) for k in (4, 3, 2, 1)])
        self.actions = []
        self.times = []
        self.unsent = []

    def run(self, seconds, load_w=HOUSE, solar_w=capped(ARRAY), soc_pct=None,
            reserve=PEAK_RESERVE, prepos_busy=False, hold=None, sun=SUN, fail=(),
            fail_id=None, battery_w=PACK, unsent=()):
        """`fail` names the kinds of write that fail ("create", "modify", "delete").
        `fail_id` is the id a failed create comes back with (None: no packet's id).
        `unsent` names the kinds the rate limiter refuses: no packet, nothing recorded.
        `solar_w` and `battery_w` may be functions of the harness (see capped())."""
        out = []
        for _ in range(int(seconds // self.step_s)):
            a = self.fw.observe(self.now, load_w,
                                solar_w(self) if callable(solar_w) else solar_w,
                                self.soc if soc_pct is None else soc_pct, reserve,
                                prepos_busy=prepos_busy, hold=hold, sun_wm2=sun,
                                battery_w=battery_w(self) if callable(battery_w)
                                else battery_w)
            if a.is_write and a.kind in unsent:
                self.fw.note_unsent(a)
                self.unsent.append(a)
            elif a.is_write:
                ok = a.kind not in fail
                if a.kind == "create":
                    a = a._replace(timer_id=str(a.start_ts) if ok else fail_id)
                self.fw.note_write(a, ok=ok)
                out.append(a)
                self.actions.append(a)
                self.times.append(self.now)
            self.now += _dt.timedelta(seconds=self.step_s)
        return out

    def kinds(self):
        return [a.kind for a in self.actions]


def exporting(**kw):
    """A harness that has probed, waited and settled on the array's output."""
    h = Harness(**kw)
    h.run(300)                  # probe at 0 s, sized at 60 s; the first renewal is at 360 s
    assert h.fw.slot and h.fw.slot.get("export"), h.fw.status(h.now)
    assert [a.kind for a in h.actions] == ["create", "modify"], h.actions
    return h


class OffMeansOff(unittest.TestCase):
    def _pair(self, seconds, load_w=HOUSE, solar_w=ARRAY):
        """The same samples through a switched-off follower WITH a sun and a battery
        reading, and through one built and driven exactly as before this feature
        existed."""
        off = Harness(export=False, seed=False)
        off.run(seconds, load_w=load_w, solar_w=solar_w)
        old = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY)
        acts, now = [], NOON
        for _ in range(seconds // 15):
            a = old.observe(now, load_w, solar_w, 100.0, PEAK_RESERVE)
            if a.is_write:
                if a.kind == "create":
                    a = a._replace(timer_id=str(a.start_ts))
                old.note_write(a, ok=True)
                acts.append(a)
            now += _dt.timedelta(seconds=15)
        return off, old, acts, now

    def test_a_full_sunny_pack_still_stands_down(self):
        off, old, acts, now = self._pair(1800)
        self.assertEqual(off.actions, [])
        self.assertEqual(off.actions, acts)
        self.assertEqual(off.fw.status(now), old.status(now))

    def test_a_house_bigger_than_the_array_gets_the_same_slot_as_before(self):
        off, old, acts, now = self._pair(3600, load_w=2500.0, solar_w=500.0)
        self.assertTrue(acts)
        self.assertEqual(off.actions, acts)
        self.assertEqual(off.fw.slot, old.slot)
        self.assertNotIn("export", off.fw.slot)
        self.assertEqual(off.fw.status(now), old.status(now))

    def test_switched_off_it_keeps_no_export_history(self):
        off = Harness(export=False)
        off.run(300)
        self.assertEqual(off.fw._exp_hist, [])
        self.assertEqual(off.fw._export_blocked_until, 0.0)

    def test_the_policy_default_is_off(self):
        from solar_follower.adaptive.policy import Policy
        self.assertIs(Policy().export_when_full, False)
        self.assertIs(Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY).export_when_full,
                      False)

    def test_the_controller_hands_the_policy_switch_to_the_follower(self):
        import inspect
        self.assertIn("export_when_full=pol.export_when_full",
                      inspect.getsource(controller.main))


class TheNumbers(unittest.TestCase):
    """Every one of these is a convention or a single afternoon's measurement. Pinned so
    that changing one is a decision, not a slip."""

    def test_they_are_the_chosen_values(self):
        want = dict(EXPORT_START_SOC=99.0, EXPORT_STOP_SOC=96.0, EXPORT_MIN_SUN_WM2=200.0,
                    EXPORT_STOP_LEAD_S=1200, EXPORT_PROBE_W=5000, EXPORT_PROBE_S=60,
                    EXPORT_PROBE_SLOT_S=180, EXPORT_SLOT_S=420, EXPORT_HEADROOM_W=250,
                    EXPORT_MIN_W=1500, EXPORT_COVER_TOL_W=150, EXPORT_MIN_SURPLUS_W=800,
                    EXPORT_MAX_CHARGE_W=200,
                    EXPORT_MIN_SURPLUS_BINDING_W=1800,
                    EXPORT_MAX_WEAK_LEAVES=2, EXPORT_MAX_BATTERY_W=600.0,
                    EXPORT_SETTLE_S=30, EXPORT_REENTRY_S=300, EXPORT_WEAK_REENTRY_S=1800,
                    EXPORT_SATURATED_FRAC=0.975, EXPORT_SATURATED_TICKS=2, EXPORT_THIN_S=900,
                    EXPORT_GROW_STEP_W=300, EXPORT_MAX_PROBES=5,
                    EXPORT_MAX_WRITES_PER_DAY=80,
                    EXPORT_SAMPLES=5, EXPORT_MIN_SAMPLES=3, EXPORT_HIST_S=300,
                    EXPORT_PROBE_MIN_SAMPLES=2)
        self.assertEqual({k: getattr(follow, k) for k in want}, want)

    def test_a_probe_is_replaced_before_it_would_be_renewed_or_run_out(self):
        self.assertLessEqual(follow.EXPORT_PROBE_S,
                             follow.EXPORT_PROBE_SLOT_S - follow.RENEW_MARGIN_S)
        self.assertLess(follow.EXPORT_SLOT_S, follow.SLOT_MAX_S)
        self.assertLess(follow.EXPORT_MAX_WRITES_PER_DAY, follow.MAX_WRITES_PER_DAY)


class ProbeThenSize(unittest.TestCase):
    def test_it_enters_with_a_probe_at_5000_w(self):
        h = Harness()
        a = h.run(15)[0]                        # throttled: the array makes the house
        self.assertEqual((a.kind, a.watts), ("create", 5000))
        # A probe ends itself in 3 minutes: if its follow-up is lost, 5 kW does not stand.
        self.assertEqual(a.end_ts - a.start_ts, 180)
        for said in ("export slot", "pv median 800 W over a 800 W house", "want 5000 W",
                     "SoC 100%", "sun 780 W/m2"):
            self.assertIn(said, a.reason)
        self.assertTrue(h.fw.slot["export"])
        self.assertTrue(h.fw.slot["probing"])
        self.assertEqual(h.fw._export_probes, 1)

    def test_the_probe_is_capped_at_the_modules_slot_ceiling(self):
        with mock.patch.object(follow, "MAX_SLOT_W", 4200):
            self.assertEqual(Harness().run(15)[0].watts, 4200)

    def test_the_probe_is_not_resized_for_60_s(self):
        h = Harness()
        h.run(60)                               # samples at 0, 15, 30 and 45 s
        self.assertEqual(h.kinds(), ["create"])
        self.assertIn("waiting 60s", h.fw.status(h.now))

    def test_then_it_settles_on_the_pv_median_plus_250(self):
        h = Harness()
        h.run(345)
        self.assertEqual(h.kinds(), ["create", "modify"])
        a = h.actions[1]
        self.assertEqual(a.watts, 4100)                         # 3850 + 250
        self.assertEqual((h.times[1] - h.times[0]).total_seconds(), follow.EXPORT_PROBE_S)
        for said in ("export slot", "pv median 3850 W", "want 4100 W", "SoC 100%"):
            self.assertIn(said, a.reason)
        # A sized export slot is several kW: it runs 7 minutes, not a house slot's 15.
        self.assertEqual(a.end_ts - a.start_ts, 420)
        self.assertFalse(h.fw.slot["probing"])

    def test_the_size_is_rounded_to_the_nearest_100_w(self):
        for pv, want in ((3070.0, 3300), (3100.0, 3400), (3149.0, 3400), (3151.0, 3400),
                         (2930.0, 3200)):
            h = Harness()
            h.run(300, solar_w=capped(pv))
            self.assertEqual(h.actions[-1].watts, want, pv)

    def test_the_size_is_capped_at_the_modules_slot_ceiling(self):
        h = Harness()
        h.run(300, solar_w=capped(4900.0))      # 4900 + 250 is over the 5000 W ceiling
        self.assertEqual([a.watts for a in h.actions], [5000, 5000])
        self.assertIn("renewing before it expires", h.actions[1].reason)
        # A slot AT the ceiling has nowhere to step up to, and is not "at its slot".
        n = len(h.actions)
        h.run(240, solar_w=4990.0)
        self.assertEqual(len(h.actions), n + 1)                 # its renewal, at 360 s
        self.assertIn("renewing before it expires", h.actions[-1].reason)

    def test_the_median_ignores_one_sample_of_a_cut_out(self):
        h = exporting()
        h.run(15, solar_w=0.0)
        h.run(30)
        self.assertEqual(len(h.actions), 2)

    def test_nothing_is_decided_on_fewer_than_three_samples(self):
        h = Harness(seed=False)
        h.run(30)
        self.assertEqual(h.actions, [])
        h.run(15)
        self.assertEqual(h.kinds(), ["create"])

    def test_after_a_gap_in_the_ticks_one_reading_decides_nothing(self):
        # It used to read one 0 W sample as "the array is making 0 W" and leave.
        h = exporting()
        h.run(75)                               # renewed at 360 s, good until 780 s
        self.assertEqual(len(h.actions), 3)
        h.now += _dt.timedelta(seconds=follow.EXPORT_HIST_S + 10)
        h.run(15, solar_w=0.0)
        self.assertEqual(len(h.actions), 3)
        self.assertIn("only 1 sample(s)", h.fw.status(h.now))
        self.assertTrue(h.fw.slot["export"])

    def test_a_gap_longer_than_the_slot_is_the_slot_running_out_not_a_weak_array(self):
        # Review finding: the slot has ended on the unit and the array is throttled
        # to the house again. That used to be charged as one of the day's two "the
        # probe found nothing" leaves.
        h = exporting()
        h.now += _dt.timedelta(seconds=600)
        h.run(60, solar_w=HOUSE)
        # One delete, in case the unit's clock is behind this one -- and nothing else.
        self.assertEqual(h.kinds()[2:], ["delete"])
        self.assertIn("ran out before it was renewed", h.actions[2].reason)
        self.assertIsNone(h.fw.slot)
        # Not an orphan: in shadow nobody withdraws those, and one outstanding stops
        # every later slot.
        self.assertEqual(h.fw.orphans, {})
        self.assertEqual(h.fw._export_weak_leaves, 0)
        self.assertIn("ran out before it was renewed", h.fw._export_block_why)
        self.assertEqual(h.fw._export_blocked_until,          # from the first tick back
                         (NOON + _dt.timedelta(seconds=900)).timestamp()
                         + follow.EXPORT_REENTRY_S)
        a = h.run(120, load_w=2500.0, solar_w=500.0, soc_pct=90.0)[0]
        self.assertTrue(a.reason.startswith("covering"), a.reason)

    def test_a_ran_out_slot_whose_delete_does_not_land_is_asked_once_then_forgotten(self):
        # How the unit answers a delete of a slot that has ended is not known. Asking
        # for ever would hold the house-load slot off for the rest of the day.
        h = exporting()
        h.now += _dt.timedelta(seconds=600)
        h.run(300, load_w=2500.0, solar_w=500.0, soc_pct=90.0, fail=("delete",))
        self.assertEqual(h.kinds()[2:4], ["delete", "create"])
        self.assertEqual(h.kinds().count("delete"), 1)
        self.assertEqual(h.fw.orphans, {})
        self.assertTrue(h.actions[3].reason.startswith("covering"), h.actions[3].reason)

    def test_a_ran_out_slot_whose_one_delete_was_rate_limited_is_still_owed_it(self):
        h = exporting()
        h.now += _dt.timedelta(seconds=600)
        h.run(30, solar_w=HOUSE, unsent=("delete",))
        self.assertEqual(len(h.unsent), 2)                      # asked, and asked again
        self.assertIsNotNone(h.fw.slot)
        h.run(15, solar_w=HOUSE)
        self.assertEqual(h.kinds()[2:], ["delete"])
        self.assertIsNone(h.fw.slot)

    def test_a_probe_past_its_own_end_is_not_a_probe_that_found_nothing(self):
        # Review finding: the ticks stop for 200 s right after a probe. It ended on
        # the unit at 180 s; the samples after that show a throttled array.
        h = Harness()
        h.run(15)
        h.now += _dt.timedelta(seconds=200)
        h.run(60, solar_w=HOUSE)
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertEqual(h.fw._export_weak_leaves, 0)

    def test_ran_out_means_a_minute_past_its_end(self):
        # exporting(): sized at 60 s, so the slot ends at 480 s. The ledger's own grace.
        for late, gone in ((follow.ORPHAN_GRACE_S - 15, False), (follow.ORPHAN_GRACE_S, True)):
            h = exporting()
            h.now = NOON + _dt.timedelta(seconds=480 + late)
            h.fw._exp_hist = [(h.now.timestamp() - k, HOUSE, HOUSE, PACK) for k in (45, 30, 15)]
            h.run(15, solar_w=HOUSE, fail=("modify", "delete"))
            self.assertEqual("ran out" in h.fw._export_block_why, gone, late)

    def test_a_house_load_slot_past_its_end_is_not_this_branchs_business(self):
        h = Harness(soc=98.0)
        h.run(300, load_w=940.0)
        tid = h.fw.slot["timer_id"]
        h.now += _dt.timedelta(seconds=1800)
        h.run(60, load_w=940.0, soc_pct=100.0, sun=None)
        self.assertEqual(h.fw._export_blocked_until, 0.0)
        self.assertEqual(h.fw.slot["timer_id"], tid)            # renewed, as before

    def test_what_the_probe_released_is_judged_on_the_house_under_the_probe_too(self):
        # 60 s cadence: the last five samples reach back to an 800 W house.
        h = Harness(step_s=60)
        h.run(60)
        h.run(120, load_w=3600.0)
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertIn("only 250 W over the 3600 W house", h.actions[1].reason)

    def test_a_house_load_slot_is_retargeted_to_the_probe_not_rebuilt(self):
        # Under 99% the export does not start, so the house gets its ordinary slot: a
        # 940 W house over a throttled 800 W array.
        h = Harness(soc=98.0)
        h.run(300, load_w=940.0)
        self.assertEqual(h.kinds(), ["create"])
        self.assertEqual(h.actions[0].watts, 893)               # 940 x 0.95
        self.assertNotIn("export", h.fw.slot)
        self.assertIn("holding", h.fw.status(h.now))
        h.run(15, load_w=940.0, soc_pct=100.0)
        self.assertEqual(h.kinds(), ["create", "modify"])
        probe = h.actions[1]
        self.assertEqual(probe.watts, 5000)
        self.assertIn("export slot", probe.reason)
        self.assertEqual(probe.end_ts - probe.start_ts, 180)
        self.assertTrue(h.fw.slot["export"])
        self.assertEqual(h.fw._export_probes, 1)                # counted once, not twice
        self.assertEqual(h.fw._export_writes, 1)
        # ...and 60 s later it is sized like any other export slot.
        h.run(60, load_w=940.0, soc_pct=100.0)
        self.assertEqual([(a.kind, a.watts) for a in h.actions[2:]], [("modify", 4100)])

    def test_a_house_load_slot_already_near_5000_w_still_becomes_a_probe(self):
        # Inside the 250 W deadband of the probe: it used to be left as a house-load
        # slot, unmarked, with the export logic never managing it. (The cover rule now
        # keeps a house this big out of the export; it is lifted here to reach the path.)
        for load, held, said in ((5200.0, 4940, "target moved 4940 -> 5000 W"),
                                 (9000.0, 5000, "rewriting the 5000 W slot")):
            with mock.patch.object(follow, "EXPORT_COVER_TOL_W", 10 ** 6):
                h = Harness(soc=98.0)
                h.run(300, load_w=load, solar_w=0.0)
                self.assertEqual([(a.kind, a.watts) for a in h.actions],
                                 [("create", held)])
                h.run(15, load_w=load, solar_w=0.0, soc_pct=100.0)
            a = h.actions[1]
            self.assertEqual((a.kind, a.watts), ("modify", 5000))
            self.assertEqual(a.end_ts - a.start_ts, 180)
            self.assertIn(said, a.reason)
            self.assertIn("export slot", a.reason)
            self.assertTrue(h.fw.slot["export"])

    def test_a_slot_it_rewrote_as_a_probe_is_no_longer_being_withdrawn(self):
        h = Harness(soc=98.0)
        h.run(300, load_w=940.0)
        h.fw._slot["delete_pending"] = True     # an earlier delete that did not land
        h.run(15, load_w=940.0, soc_pct=100.0)
        self.assertEqual(h.kinds(), ["create", "modify"])
        self.assertNotIn("delete_pending", h.fw.slot)
        self.assertIn("exporting 5000 W", h.fw.status(h.now))


class TracksTheArray(unittest.TestCase):
    def test_a_falling_sun_is_followed_down_without_waiting(self):
        h = Harness()
        h.run(75)                               # probe at 0 s, sized to 4100 W at 60 s
        self.assertEqual(h.kinds(), ["create", "modify"])
        h.run(240, solar_w=capped(3000.0))
        self.assertEqual(h.kinds(), ["create", "modify", "modify"])
        self.assertEqual(h.actions[2].watts, 3300)
        # The median of five samples turns over on the third new one, 45 s after the
        # last write. A shrink never waits out the pacing floor.
        gap = (h.times[2] - h.times[1]).total_seconds()
        self.assertEqual(gap, 45)
        self.assertLess(gap, follow.MIN_WRITE_GAP_S)
        self.assertIn("export slot", h.actions[2].reason)
        self.assertIn("pv median 3000 W", h.actions[2].reason)
        self.assertEqual(h.actions[2].end_ts - h.actions[2].start_ts, 420)

    def test_a_small_drift_does_not_buy_a_write(self):
        h = exporting()
        h.run(45, solar_w=capped(ARRAY - 200.0))    # want 3900 against a 4100 W slot
        self.assertEqual(len(h.actions), 2)

    def test_it_renews_every_five_minutes(self):
        h = exporting()
        h.run(2 * 3600)
        self.assertEqual(h.kinds().count("create"), 1)
        self.assertNotIn("delete", h.kinds())
        self.assertTrue(h.fw.slot["export"])
        renewals = h.actions[2:]
        self.assertEqual(len(renewals), 24)
        for a in renewals:
            self.assertEqual((a.kind, a.watts), ("modify", 4100))
            self.assertIn("renewing before it expires", a.reason)
            self.assertIn("export slot", a.reason)
            self.assertEqual(a.end_ts - a.start_ts, 420)
        # Every write lands before the slot it replaces would have run out.
        for prev, when in zip(h.actions[1:], h.times[2:]):
            self.assertLess(when.timestamp(), prev.end_ts)
        self.assertEqual(h.fw._export_writes, 26)
        self.assertEqual(h.fw._export_probes, 1)

    def test_a_compressor_run_under_the_slot_does_not_end_the_export(self):
        # NOT TESTED on the unit. Review finding: leaving for
        # every compressor run ended the export for the day on any day the AC cycles.
        h = exporting()
        h.run(600, load_w=5900.0)               # ten minutes
        h.run(1200)
        h.run(600, load_w=5900.0)
        self.assertEqual([(a.kind, a.watts) for a in h.actions[2:]],
                         [("modify", 4100)] * 8)                # renewals only
        self.assertEqual(h.fw._export_weak_leaves, 0)

    def test_a_house_over_the_array_for_15_minutes_does(self):
        h = exporting()
        t0 = h.now
        h.run(30 + follow.EXPORT_THIN_S, load_w=5900.0)
        self.assertNotIn("delete", h.kinds())
        h.run(15, load_w=5900.0)
        self.assertEqual(h.kinds()[-1], "delete")
        # Thin from the third sample (the median), then EXPORT_THIN_S.
        self.assertEqual((h.times[-1] - t0).total_seconds(), 30 + follow.EXPORT_THIN_S)
        self.assertIn("only -2050 W over the 5900 W house, under the 800 W that pays for "
                      "the headroom, for 15 min", h.actions[-1].reason)
        # The probe had found a real surplus: this is not one of the day's two.
        self.assertEqual(h.fw._export_weak_leaves, 0)
        self.assertIsNone(h.fw._export_stopped_why)

    def test_the_15_minutes_start_again_when_the_surplus_comes_back(self):
        h = exporting()
        for _ in range(4):
            h.run(840, load_w=5900.0)
            h.run(60)
        self.assertNotIn("delete", h.kinds())

    def test_a_deep_cloud_ends_it_at_once_but_is_not_one_of_the_days_two(self):
        # Staying would have the pack make up ~3 kW. But the probe HAD found a surplus.
        h = exporting()
        h.run(120, solar_w=capped(1000.0))
        self.assertEqual(h.kinds()[2:], ["delete"])
        self.assertEqual((h.times[2] - NOON).total_seconds(), 330)
        self.assertIn("the array is making 1000 W, too little", h.actions[2].reason)
        self.assertEqual(h.fw._export_weak_leaves, 0)
        self.assertIsNone(h.fw._export_stopped_why)

    def test_a_passing_cloud_shrinks_the_slot_and_the_export_carries_on(self):
        h = exporting()
        h.run(120, solar_w=capped(1500.0))      # 700 W over the house: thin, but brief
        self.assertEqual([(a.kind, a.watts) for a in h.actions[2:]], [("modify", 1800)])
        self.assertTrue(h.fw.slot["export"])


class Leaves(unittest.TestCase):
    """One delete, then quiet."""

    def _leaves(self, h, said, **kw):
        n = len(h.actions)
        h.run(600, **kw)
        self.assertEqual(h.kinds()[n:], ["delete"])
        self.assertIsNone(h.fw.slot)
        self.assertIn(said, h.actions[-1].reason)
        return h

    def test_twenty_minutes_before_the_peak(self):
        h = exporting(start=_dt.datetime(2026, 10, 4, 16, 30, 0))
        h.run(25 * 60 - 15)                     # up to 16:59:45
        self.assertEqual(h.kinds()[2:], ["modify", "delete"])   # one renewal, at 16:36
        self.assertEqual(h.times[-1], _dt.datetime(2026, 10, 4, 16, 40, 0))
        self.assertIn("export slot: leaving export", h.actions[-1].reason)
        self.assertIn("peak window starts within 1200 s", h.actions[-1].reason)

    def test_it_does_not_start_inside_the_lead(self):
        h = Harness(start=_dt.datetime(2026, 10, 4, 16, 40, 0))
        self.assertEqual(h.run(20 * 60), [])

    def test_the_lead_is_measured_from_the_tariff(self):
        fw = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY, export_when_full=True)
        day = _dt.datetime(2026, 10, 4)
        self.assertIsNone(fw._seconds_to_peak(day.replace(hour=16, minute=39, second=45)))
        self.assertEqual(fw._seconds_to_peak(day.replace(hour=16, minute=40)), 1200)
        self.assertEqual(fw._seconds_to_peak(day.replace(hour=16, minute=59)), 60)
        self.assertIsNone(fw._seconds_to_peak(day.replace(hour=20)))

    def test_the_peak_window_itself(self):
        # With the lead taken away, the peak window's own stand-down is what ends it.
        with mock.patch.object(follow, "EXPORT_STOP_LEAD_S", 0):
            h = exporting(start=_dt.datetime(2026, 10, 4, 16, 50, 0))
            h.run(15 * 60)
        self.assertEqual(h.kinds()[2:], ["modify", "delete"])
        self.assertEqual(h.times[-1], _dt.datetime(2026, 10, 4, 17, 0, 0))
        self.assertIn("inside the peak window", h.actions[-1].reason)

    def test_soc_under_96(self):
        self._leaves(exporting(), "SoC 96% is under the 96% needed to keep exporting",
                     soc_pct=95.9)

    def test_a_hold(self):
        self._leaves(exporting(), "the EV is charging", hold="the EV is charging")

    def test_prepos_busy(self):
        self._leaves(exporting(), "pre-positioning is covering a cycle", prepos_busy=True)

    def test_the_sun_under_200(self):
        self._leaves(exporting(), "sun 199 W/m2 is under the 200 W/m2 minimum", sun=199.0)

    def test_no_sun_reading(self):
        self._leaves(exporting(), "no fresh irradiance reading", sun=None)

    def test_a_lost_delete_is_asked_again(self):
        h = exporting()
        h.run(30, sun=None, fail=("delete",))
        self.assertEqual(h.kinds()[2:], ["delete", "delete"])
        self.assertIn("withdrawing", h.fw.status(h.now))
        h.run(30, sun=None)
        self.assertEqual(h.kinds()[2:], ["delete", "delete", "delete"])
        self.assertIsNone(h.fw.slot)


class EveryExitLatches(unittest.TestCase):
    """Review finding: a hold, a failed write or a restart each used to buy a fresh
    5 kW probe at once, and the day's probe limit never saw them."""

    def _no_probe_for_30_min(self, h, left_at):
        n = len(h.actions)
        until = left_at + _dt.timedelta(seconds=follow.EXPORT_REENTRY_S)
        h.run((until - h.now).total_seconds())
        self.assertEqual(h.actions[n:], [], h.fw.status(h.now))
        h.run(15)
        self.assertEqual([(a.kind, a.watts) for a in h.actions[n:]], [("create", 5000)])
        self.assertEqual(h.times[-1], until)

    def test_a_hold(self):
        h = exporting()
        h.run(15, hold="the EV is charging")
        self.assertEqual(h.kinds()[2:], ["delete"])
        self._no_probe_for_30_min(h, h.times[-1])

    def test_prepos(self):
        h = exporting()
        h.run(15, prepos_busy=True)
        self._no_probe_for_30_min(h, h.times[-1])

    def test_a_leave_of_its_own(self):
        for kw in (dict(sun=None), dict(sun=100.0), dict(battery_w=None),
                   dict(soc_pct=95.0)):
            h = exporting()
            h.run(15, **kw)
            self.assertEqual(h.kinds()[2:], ["delete"], kw)
            self._no_probe_for_30_min(h, h.times[-1])

    def test_a_modify_that_could_not_be_confirmed(self):
        h = Harness()
        h.run(60)
        tid = h.fw.slot["timer_id"]
        h.run(15, fail=("modify",))
        self.assertEqual(h.kinds(), ["create", "modify"])
        self.assertIsNone(h.fw.slot)
        h.fw.note_orphan_delete(tid, True, h.now.timestamp())
        self._no_probe_for_30_min(h, h.times[-1])
        self.assertEqual(h.fw._export_probes, 2)

    def test_a_house_slot_whose_rewrite_as_a_probe_could_not_be_confirmed(self):
        h = Harness(soc=98.0)
        h.run(300, load_w=940.0)
        tid = h.fw.slot["timer_id"]
        h.run(15, load_w=940.0, soc_pct=100.0, fail=("modify",))
        self.assertEqual(h.kinds(), ["create", "modify"])
        self.assertIsNone(h.fw.slot)
        h.fw.note_orphan_delete(tid, True, h.now.timestamp())
        h.run(follow.EXPORT_REENTRY_S - 30, load_w=940.0, soc_pct=100.0)
        self.assertEqual(h.fw._export_probes, 1)
        self.assertFalse([a for a in h.actions[2:] if "export" in a.reason])

    def test_withdrawing_a_house_load_slot_is_not_an_export_exit(self):
        h = Harness(soc=98.0)
        h.run(300, load_w=940.0)
        h.run(15, load_w=940.0, hold="the EV is charging")
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertEqual(h.fw._export_blocked_until, 0.0)
        a = h.run(15, soc_pct=100.0)[0]
        self.assertEqual((a.kind, a.watts), ("create", 5000))

    def test_a_probe_that_could_not_be_confirmed(self):
        h = Harness()
        h.run(15, fail=("create",))
        self.assertEqual(h.kinds(), ["create"])
        self.assertEqual(h.fw._export_probes, 1)                # sent is spent
        self._no_probe_for_30_min(h, h.times[-1])

    def test_a_controller_start(self):
        h = Harness(just_started=True)
        self._no_probe_for_30_min(h, NOON)

    def test_a_running_latch_is_not_shortened_and_keeps_its_reason(self):
        h = exporting()
        h.run(15, sun=None)
        until, why = h.fw._export_blocked_until, h.fw._export_block_why
        self.assertIn("no fresh irradiance reading", why)
        h.fw._now_ts -= 600
        h.fw._latch_export("something else")
        self.assertEqual((h.fw._export_blocked_until, h.fw._export_block_why),
                         (until, why))

    def test_while_latched_with_the_delete_not_landed_it_only_ever_deletes(self):
        # A house bigger than the array: the house-load logic would resize the slot.
        h = exporting()
        h.run(15, sun=None, fail=("delete",))
        h.run(60, load_w=6000.0, solar_w=500.0, fail=("delete",))
        self.assertEqual(h.kinds()[2:], ["delete"] * 5)
        self.assertTrue(all("leaving export" in a.reason for a in h.actions[2:]))

    def test_five_probes_a_day_whatever_caused_them(self):
        with mock.patch.object(follow, "EXPORT_REENTRY_S", 0):
            h = Harness()
            for _ in range(8):
                h.run(120)
                h.run(30, hold="the EV is charging")
            self.assertEqual(h.kinds().count("create"), 5)
            self.assertEqual(h.fw._export_probes, 5)
            self.assertEqual(h.run(3 * 3600), [])
            self.assertIn("5 probes today", h.fw._export_stopped_why)
            h.now = NOON + _dt.timedelta(days=1)
            self.assertEqual(h.run(45)[0].kind, "create")
            self.assertEqual(h.fw._export_probes, 1)


class TheArrayNotThePack(unittest.TestCase):
    """Review finding: under an optimistic irradiance row a weak array used to get a
    1500 W slot, and the pack made up 1.2 kW of it for as long as it lasted."""

    def test_a_weak_array_ends_the_export_instead_of_a_1500_w_slot(self):
        h = Harness()
        h.run(300, load_w=200.0, solar_w=300.0)
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertEqual((h.times[1] - h.times[0]).total_seconds(), follow.EXPORT_PROBE_S)
        self.assertIn("the array is making 300 W, too little", h.actions[1].reason)

    def test_and_the_house_gets_its_ordinary_slot_back(self):
        h = Harness()
        h.run(15)                               # throttled at 800 W: probed
        h.run(285, solar_w=300.0)               # ...and 300 W is all there was
        self.assertEqual(h.kinds(), ["create", "delete", "create"])
        self.assertIn("the array is making 300 W, too little", h.actions[1].reason)
        back = h.actions[2]
        self.assertTrue(back.reason.startswith("covering"), back.reason)
        self.assertEqual(back.watts, 760)                       # 800 x 0.95
        self.assertNotIn("export", h.fw.slot)

    def test_the_smallest_slot_ever_written_is_the_minimum(self):
        # 1199 + 250 rounds to 1400, under the 1500 W minimum; 1200 + 250 rounds to 1500.
        h = Harness()
        h.run(300, load_w=200.0, solar_w=1199.0)
        self.assertEqual(h.kinds(), ["create", "delete"])
        h = Harness()
        h.run(300, load_w=200.0, solar_w=1200.0)
        self.assertEqual([(a.kind, a.watts) for a in h.actions],
                         [("create", 5000), ("modify", 1500)])

    def test_an_array_with_too_little_over_the_house_ends_it(self):
        # Review finding: 250 W of the pack at the off-peak import price is not worth
        # exporting 700 W at the export credit.
        h = Harness()
        h.run(300, solar_w=capped(1599.0))
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertIn("only 799 W over the 800 W house, under the 800 W",
                      h.actions[1].reason)
        self.assertEqual(h.fw._export_weak_leaves, 1)           # what a probe found counts

    def test_two_probes_that_find_a_thin_surplus_end_it_for_the_day(self):
        h = Harness()
        h.run(75, solar_w=capped(1500.0))
        h.run(follow.EXPORT_WEAK_REENTRY_S + 75, solar_w=capped(1500.0))
        self.assertEqual(h.kinds(), ["create", "delete"] * 2)
        self.assertIn("no more export today", h.actions[3].reason)
        self.assertEqual(h.run(4 * 3600), [])
        h = Harness()
        h.run(300, solar_w=capped(1600.0))
        self.assertEqual([(a.kind, a.watts) for a in h.actions],
                         [("create", 5000), ("modify", 1900)])

    def test_the_second_such_leave_is_for_the_day(self):
        h = Harness()
        h.run(75, load_w=200.0, solar_w=300.0)
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertIsNone(h.fw._export_stopped_why)
        h.run(follow.EXPORT_WEAK_REENTRY_S + 75, load_w=200.0, solar_w=300.0)
        self.assertEqual(h.kinds(), ["create", "delete"] * 2)
        self.assertIn("2 such leaves today -- no more export today", h.actions[3].reason)
        self.assertEqual(h.run(4 * 3600), [])   # a clear sky, and still no third probe
        h.now = NOON + _dt.timedelta(days=1)
        self.assertEqual(h.run(45)[0].kind, "create")
        self.assertEqual(h.fw._export_weak_leaves, 0)

    def test_a_pack_supplying_more_than_the_headroom_ends_it(self):
        h = exporting()
        t0 = h.now
        h.run(60, battery_w=1200.0)
        self.assertEqual(h.kinds()[2:], ["delete"])
        # Three samples: the median of the last five turns over on the third.
        self.assertEqual((h.times[-1] - t0).total_seconds(), 30)
        self.assertIn("the pack is supplying 1200 W (median of 5 samples), over the "
                      "600 W", h.actions[-1].reason)

    def test_exactly_the_limit_is_allowed_and_a_watt_over_is_not(self):
        h = exporting()
        h.run(45, battery_w=600.0)
        self.assertEqual(len(h.actions), 2)
        h = exporting()
        h.run(45, battery_w=601.0)
        self.assertEqual(h.kinds()[2:], ["delete"])

    def test_two_samples_of_a_spike_do_not_end_it(self):
        h = exporting()
        h.run(30, battery_w=3000.0)
        h.run(15)
        self.assertEqual(len(h.actions), 2)

    def test_the_probe_itself_is_not_judged(self):
        # Under the 5000 W probe the pack supplies ~1 kW. That is the probe.
        h = Harness()
        h.run(75, battery_w=PACK_PROBE)
        self.assertEqual(h.kinds(), ["create", "modify"])
        # ...nor are the samples straight after a write, while the unit takes it up.
        h.run(30, battery_w=PACK_PROBE)
        self.assertEqual(h.kinds(), ["create", "modify"])
        h.run(240)
        self.assertEqual(h.kinds(), ["create", "modify"])

    def test_a_pack_still_at_probe_power_after_the_slot_was_sized_ends_it(self):
        h = Harness()
        h.run(300, battery_w=PACK_PROBE)
        self.assertEqual(h.kinds(), ["create", "modify", "delete"])
        # Sized at 60 s; judged from 30 s after that; three samples later.
        self.assertEqual((h.times[2] - h.times[1]).total_seconds(),
                         follow.EXPORT_SETTLE_S + 30)

    def test_it_still_works_at_a_60_s_sample_cadence(self):
        # Review finding: three samples inside 60 s never arrive at one a minute.
        h = Harness(step_s=60)
        h.run(600)
        # Sized on the second sample under the probe (120 s), then renewed.
        self.assertEqual([(a.kind, a.watts) for a in h.actions],
                         [("create", 5000), ("modify", 4100), ("modify", 4100)])
        self.assertEqual((h.times[1] - h.times[0]).total_seconds(), 120)
        n = len(h.actions)
        h.run(600, battery_w=2500.0)
        # The first write after the pack starts paying is the leave. (With a 5 min wait
        # the export may then probe again inside the same 600 s.)
        self.assertEqual(h.actions[n].kind, "delete")
        self.assertIn("the pack is supplying", h.actions[n].reason)
        self.assertLessEqual((h.times[n] - NOON).total_seconds(), 600 + 240)

    def test_a_resize_that_is_not_getting_out_does_not_blind_it(self):
        # Review finding: a shrink proposed every sub-tick and refused by the rate
        # limiter used to skip the backstop for as long as that went on.
        h = exporting()
        t0 = h.now
        h.run(300, solar_w=capped(2000.0), battery_w=2100.0, unsent=("modify",))
        self.assertEqual(h.kinds()[2:], ["delete"])
        self.assertEqual({a.watts for a in h.unsent}, {2300})
        self.assertEqual((h.times[-1] - t0).total_seconds(), 60)       # five samples
        self.assertIn("the pack is supplying 2100 W", h.actions[-1].reason)

    def test_that_takes_five_samples_all_over_the_limit_not_three(self):
        h = exporting()
        h.run(75)                               # renewed at 360 s: judged from 390 s
        t0 = h.times[2]
        h.run(300, solar_w=capped(2000.0), battery_w=2100.0, unsent=("modify",))
        self.assertEqual(h.kinds()[3:], ["delete"])
        self.assertEqual((h.times[3] - t0).total_seconds(), follow.EXPORT_SETTLE_S + 60)

    def test_a_shrink_that_does_get_out_is_not_pre_empted(self):
        h = exporting()
        for _ in range(3):                      # the cloud: the pack makes up 2.1 kW
            h.run(15, solar_w=capped(2000.0), battery_w=2100.0)
        self.assertEqual([(a.kind, a.watts) for a in h.actions[2:]], [("modify", 2300)])
        h.run(240, solar_w=capped(2000.0), battery_w=300.0)
        self.assertEqual(len(h.actions), 3)

    def test_without_a_battery_reading_it_does_not_start(self):
        h = Harness()
        self.assertEqual(h.run(900, battery_w=None), [])

    def test_losing_the_battery_reading_ends_it(self):
        h = exporting()
        h.run(60, battery_w=None)
        self.assertEqual(h.kinds()[2:], ["delete"])
        self.assertIn("no battery power reading", h.actions[-1].reason)

    def test_a_lost_delete_is_asked_again_even_if_the_readings_recover(self):
        h = exporting()
        h.run(45, battery_w=1200.0, fail=("delete",))
        self.assertEqual(h.kinds()[2:], ["delete"])
        h.run(30, fail=("delete",))             # the pack reads 270 W again
        self.assertEqual(h.kinds()[2:], ["delete"] * 3)
        h.run(15)
        self.assertEqual(h.kinds()[2:], ["delete"] * 4)
        self.assertIsNone(h.fw.slot)


class RegrowsAfterACloud(unittest.TestCase):
    """Review finding: a slot shrunk under a cloud is what holds the array down when
    the cloud has gone."""

    def _dipped(self):
        h = exporting()
        h.run(240, solar_w=capped(2000.0))      # the cloud
        self.assertEqual([a.watts for a in h.actions], [5000, 4100, 2300])
        return h

    def test_one_step_up_then_a_probe_then_the_real_size(self):
        h = self._dipped()
        t0 = h.now
        h.run(300)                              # the cloud has gone
        new = h.actions[3:]
        self.assertEqual([(a.kind, a.watts) for a in new],
                         [("modify", 2600), ("modify", 5000), ("modify", 4100)])
        self.assertIn("is at the 2300 W slot -- one step up to 2600 W", new[0].reason)
        self.assertIn("filled the step up to 2600 W -- probing again at 5000 W "
                      "(probe 2 of 5 today)", new[1].reason)
        self.assertEqual([a.end_ts - a.start_ts for a in new], [420, 180, 420])
        # The re-probe waits out the pacing floor after the step up.
        self.assertEqual((h.times[4] - h.times[3]).total_seconds(),
                         follow.MIN_WRITE_GAP_S)
        # Back at full output three minutes after the sun returned.
        self.assertEqual((h.times[5] - t0).total_seconds(), 165)
        self.assertEqual(h.fw._export_probes, 2)

    def test_a_step_up_the_array_does_not_fill_is_not_followed_by_a_probe(self):
        h = self._dipped()
        h.run(300, solar_w=capped(2400.0))      # a little more sun, not a clear sky
        self.assertEqual([(a.kind, a.watts) for a in h.actions[3:]], [("modify", 2600)])
        self.assertEqual(h.fw._export_probes, 1)
        self.assertFalse(h.fw.slot["grew"])     # the next catch-up starts with a step

    def test_a_steady_array_250_w_under_its_slot_is_left_alone(self):
        h = Harness()
        h.run(345)
        self.assertEqual([a.watts for a in h.actions], [5000, 4100])

    def _latest_sample_decides(self):
        """Medians of one sample, so a test can say exactly what each sub-tick sees."""
        for name in ("EXPORT_SAMPLES", "EXPORT_MIN_SAMPLES"):
            p = mock.patch.object(follow, name, 1)
            p.start()
            self.addCleanup(p.stop)

    def test_at_its_slot_has_to_be_seen_twice_RUNNING(self):
        h, h2 = self._dipped(), self._dipped()
        self._latest_sample_decides()
        for _ in range(3):                      # at the slot, not, at the slot, not...
            h.run(15, solar_w=2300.0)
            self.assertIn("confirming on the next sample", h.fw.status(h.now))
            h.run(15, solar_w=2000.0)
        self.assertEqual(len(h.actions), 3)
        h2.run(30, solar_w=2300.0)
        self.assertEqual([a.watts for a in h2.actions[3:]], [2600])

    def test_a_step_up_waits_out_the_pacing_floor_like_any_other_rise(self):
        h = exporting()
        self._latest_sample_decides()
        h.run(15, solar_w=2000.0)               # shrunk at once...
        self.assertEqual([a.watts for a in h.actions[2:]], [2300])
        h.run(90, solar_w=2300.0)               # ...and at its slot from the next sample
        self.assertEqual([a.watts for a in h.actions[2:]], [2300, 2600])
        self.assertEqual((h.times[3] - h.times[2]).total_seconds(),
                         follow.MIN_WRITE_GAP_S)

    def test_a_step_up_is_remembered_for_90_s(self):
        # The array fills the step 75 s after it was given: that is still "it filled
        # the step", so the answer is a probe, not a second step.
        h = self._dipped()
        self._latest_sample_decides()
        h.run(30, solar_w=2300.0)
        self.assertEqual([a.watts for a in h.actions[3:]], [2600])
        h.run(60, solar_w=2400.0)
        h.run(30, solar_w=2600.0)
        self.assertEqual([a.watts for a in h.actions[3:]], [2600, 5000])

    def test_at_its_slot_means_within_two_and_a_half_percent(self):
        # 97.5% of 2300 W is 2242.5 W.
        h = self._dipped()
        h.run(90, solar_w=2242.0)
        self.assertEqual(len(h.actions), 3)
        # ...and 97.5% of 2000 W is exactly 1950 W, which counts.
        for pv, steps in ((1949.0, []), (1950.0, [2300])):
            h = exporting()
            h.run(240, solar_w=capped(1750.0))
            self.assertEqual([a.watts for a in h.actions], [5000, 4100, 2000])
            h.run(90, solar_w=pv)
            self.assertEqual([a.watts for a in h.actions[3:]], steps, pv)
        h = self._dipped()
        t0 = h.now
        h.run(90, solar_w=2243.0)
        self.assertEqual([a.watts for a in h.actions[3:]], [2600])
        self.assertIn("one step up", h.actions[3].reason)
        # The median reaches 2266 on the third sample; the step goes on the fourth.
        self.assertEqual((h.times[3] - t0).total_seconds(), 45)

    def test_an_array_reading_one_percent_under_its_slot_is_still_stepped_up(self):
        # What the unit does (asked 2500, delivered 2480). "pv + 250" then never
        # clears the 250 W resize deadband, which is why the step up is forced.
        def real(h):
            slot = h.fw.slot
            return min(ARRAY, 0.99 * slot["watts"]) if slot else HOUSE
        h = self._dipped()
        h.run(300, solar_w=real)
        self.assertEqual([a.watts for a in h.actions[3:]], [2600, 5000, 4100])

    def test_a_step_up_stops_at_the_probe_size(self):
        h = Harness()
        h.run(300, solar_w=capped(4550.0))
        self.assertEqual([a.watts for a in h.actions], [5000, 4800])
        h.run(60, solar_w=4790.0)
        self.assertEqual([a.watts for a in h.actions], [5000, 4800, 5000])
        self.assertIn("one step up to 5000 W", h.actions[2].reason)

    def test_noisy_readings_do_not_ping_pong_the_slot(self):
        # Review finding: at +/-3% a clear hour used to cost 7 steps up and 8 resizes.
        import random
        for seed in range(8):
            rnd = random.Random(seed)
            h = Harness()
            for _ in range(240):                # an hour
                h.run(15, solar_w=lambda h: capped(ARRAY)(h) * rnd.uniform(0.97, 1.03))
            steps = [a for a in h.actions if "one step up" in a.reason]
            self.assertLessEqual(len(steps), 2, seed)
            self.assertEqual(h.fw._export_probes, 1, seed)
            self.assertNotIn("delete", h.kinds(), seed)
            self.assertLessEqual(len(h.actions), 2 + 12 + 4, seed)   # 12 renewals

    def test_after_five_probes_it_stops_for_the_day(self):
        h = exporting()
        for _ in range(follow.EXPORT_MAX_PROBES - 1):
            h.run(240, solar_w=capped(2000.0))
            h.run(300)
        self.assertEqual(h.fw._export_probes, 5)
        self.assertTrue(h.fw.slot["export"])
        self.assertEqual(h.fw.slot["watts"], 4100)
        h.run(240, solar_w=capped(2000.0))
        n = len(h.actions)
        h.run(300)
        self.assertEqual([a.kind for a in h.actions[n:]], ["modify", "delete"])
        self.assertIn("after 5 probes today (broken cloud)", h.actions[-1].reason)
        # Not 81 modifies: a broken-cloud afternoon is bounded.
        self.assertLessEqual(len(h.actions), 40)
        # No more today, however long the sky stays clear...
        self.assertEqual(h.run(3 * 3600), [])
        # ...and again tomorrow.
        h.now = NOON + _dt.timedelta(days=1)
        self.assertEqual(h.run(45)[0].kind, "create")
        self.assertEqual(h.fw._export_probes, 1)


class SellsWhateverTheEveningNeeds(unittest.TestCase):
    """If the array can charge the pack enough, the rest is sold to the grid. The peak-reserve gate stops house-load slots SPENDING what the evening needs;
    an export slot keeps the pack at 96% or more, so that gate has nothing to say to it.
    On one day a 14 kWh evening put the gate at 100% and a full pack threw the sun away."""

    def test_a_hot_evening_does_not_stop_it_starting(self):
        for reserve in (16.5, 20.0, 30.0):     # each puts the energy floor at 100%
            h = Harness()
            self.assertEqual(h.fw._floor_pct(reserve), 100.0)
            h.run(300, reserve=reserve)
            self.assertEqual([(a.kind, a.watts) for a in h.actions],
                             [("create", 5000), ("modify", 4100)], reserve)

    def test_nor_does_a_forecast_that_grows_while_it_runs(self):
        h = exporting()
        h.run(45, reserve=20.0)
        self.assertEqual(len(h.actions), 2)
        self.assertTrue(h.fw.slot["export"])

    def test_the_pack_is_protected_by_its_own_stop_instead(self):
        h = exporting()
        h.run(45, reserve=20.0, soc_pct=95.9)
        self.assertEqual(h.kinds()[2:], ["delete"])
        self.assertIn("under the 96% needed to keep exporting", h.actions[2].reason)

    def test_the_house_load_slot_is_still_gated(self):
        # Sun too low to export, a house bigger than the array, a 100% energy floor.
        h = Harness()
        self.assertEqual(h.run(900, load_w=2500.0, solar_w=500.0, reserve=20.0, sun=100.0),
                         [])
        self.assertIn("at or below the 100%", h.fw.status(h.now))

    def test_but_on_such_an_evening_the_surplus_has_to_be_1800_w(self):
        # The pack's 250 W is then energy the peak buys back at the peak price, not the
        # off-peak price: under about 1.7 kW of surplus the export would LOSE money that day
        # (on the tariff these numbers came from).
        h = Harness()
        h.run(300, solar_w=capped(2599.0), reserve=20.0)        # 1799 W over the house
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertIn("only 1799 W over the 800 W house, under the 1800 W that pays for "
                      "the headroom on an evening forecast to need the whole pack",
                      h.actions[1].reason)
        h = Harness()
        h.run(300, solar_w=capped(2600.0), reserve=20.0)
        self.assertEqual([(a.kind, a.watts) for a in h.actions],
                         [("create", 5000), ("modify", 2900)])
        # ...and on an ordinary evening 800 W is still enough.
        h = Harness()
        h.run(300, solar_w=capped(1700.0))
        self.assertEqual([(a.kind, a.watts) for a in h.actions],
                         [("create", 5000), ("modify", 2000)])
        # The line is the house-load floor reaching 100%: 20 + 5 + 15.1/20.0 = 100.5%.
        self.assertGreaterEqual(h.fw._stacked_floor_pct(15.1), 100.0)
        self.assertLess(h.fw._stacked_floor_pct(14.9), 100.0)

    def test_the_heartbeat_still_shows_the_energy_floor_while_exporting(self):
        h = exporting()
        h.run(15, reserve=20.0)
        self.assertIn("floor 100% (stack adds up to", h.fw.status(h.now))


class TheFinishedTopUpHold(unittest.TestCase):
    """A pack the top-up filled is as full as any other, and throttles the array the
    same. That hold stops house-load slots; it does not stop the export."""
    HOLD = controller.HOLD_TOPUP_DONE

    def _run(self, h, seconds, allow, hold=None, **kw):
        out = []
        for _ in range(seconds // 15):
            a = h.fw.observe(h.now, kw.get("load_w", HOUSE), capped(ARRAY)(h),
                             kw.get("soc", 100.0), PEAK_RESERVE, hold=hold or self.HOLD,
                             sun_wm2=SUN, battery_w=PACK, hold_allows_export=allow)
            if a.is_write:
                if a.kind == "create":
                    a = a._replace(timer_id=str(a.start_ts))
                h.fw.note_write(a, ok=True)
                out.append(a)
            h.now += _dt.timedelta(seconds=15)
        return out

    def test_it_exports_through_that_hold(self):
        h = Harness()
        acts = self._run(h, 300, allow=True)
        self.assertEqual([(a.kind, a.watts) for a in acts],
                         [("create", 5000), ("modify", 4100)])

    def test_without_the_callers_say_so_the_hold_stops_it(self):
        h = Harness()
        self.assertEqual(self._run(h, 300, allow=False), [])
        self.assertIn("top-up is finished", h.fw.status(h.now))

    def test_under_that_hold_a_pack_not_full_gets_no_house_slot(self):
        h = Harness()
        self.assertEqual(self._run(h, 600, allow=True, soc=90.0, load_w=2500.0), [])
        self.assertIn("top-up is finished", h.fw.status(h.now))

    def test_switched_off_the_flag_changes_nothing(self):
        h = Harness(export=False)
        self.assertEqual(self._run(h, 300, allow=True), [])
        self.assertIn("top-up is finished", h.fw.status(h.now))

    def test_a_charging_car_is_the_hold_that_wins(self):
        from types import SimpleNamespace as NS
        pol = NS(ev_hold_battery_offpeak=True, ev_charging_threshold_w=1000.0)
        d = NS(mode="OFFPEAK_SOLAR", state=NS(topup_done_peak="2026-10-05T16:00:00"))
        got = controller.follow_hold_reason(d, pol, NS(ev_charging_w=7000.0))
        self.assertIn("the EV is charging", got)
        self.assertNotEqual(got, controller.HOLD_TOPUP_DONE)

    def test_a_dated_override_day_does_not_export(self):
        # The top-up would buy back what the export sold, to reach the override's level.
        why = "a dated top-up override asks for 99% today"
        h = Harness()
        for _ in range(60):
            a = h.fw.observe(h.now, HOUSE, HOUSE, 100.0, PEAK_RESERVE, sun_wm2=SUN,
                             battery_w=PACK, export_block=why)
            self.assertFalse(a.is_write)
            h.now += _dt.timedelta(seconds=15)
        h = exporting()
        a = h.fw.observe(h.now, HOUSE, ARRAY, 100.0, PEAK_RESERVE, sun_wm2=SUN,
                         battery_w=PACK, export_block=why)
        self.assertEqual(a.kind, "delete")
        self.assertIn(why, a.reason)
        import inspect
        src = inspect.getsource(controller)
        self.assertIn("export_block=_export_block", src)
        self.assertIn('ov_pct = getattr(ext, "topup_override_pct", None)', src)
        self.assertIn("_export_block = (None if ov_pct is None else", src)

    def test_the_controller_sets_it_for_that_hold_and_no_other(self):
        from types import SimpleNamespace as NS
        pol = NS(ev_hold_battery_offpeak=True, ev_charging_threshold_w=1000.0)
        d = NS(mode="OFFPEAK_SOLAR", state=NS(topup_done_peak="2026-10-05T16:00:00"))
        self.assertEqual(controller.follow_hold_reason(d, pol, NS(ev_charging_w=0.0)),
                         controller.HOLD_TOPUP_DONE)
        ev = controller.follow_hold_reason(
            NS(mode="OFFPEAK_SOLAR", state=NS(topup_done_peak=None)), pol,
            NS(ev_charging_w=7000.0))
        topup = controller.follow_hold_reason(
            NS(mode="PREPEAK_TOPUP", state=NS(topup_done_peak=None)), pol,
            NS(ev_charging_w=0.0))
        for other in (ev, topup, "no strategy tick yet"):
            self.assertTrue(other)
            self.assertNotEqual(other, controller.HOLD_TOPUP_DONE)
        import inspect
        self.assertIn("hold_allows_export=(_follow_hold == HOLD_TOPUP_DONE)",
                      inspect.getsource(controller.follow_tick))


class NeverStarts(unittest.TestCase):
    def _quiet(self, **kw):
        h = Harness(**{k: kw.pop(k) for k in ("soc", "start") if k in kw})
        self.assertEqual(h.run(900, **kw), [])
        self.assertIsNone(h.fw.slot)

    def test_without_a_sun_reading(self):
        self._quiet(sun=None)

    def test_with_the_sun_down(self):
        self._quiet(sun=199.0)

    def test_under_a_hold(self):
        self._quiet(hold="the strategy is in FILL")

    def test_while_prepos_is_mid_cycle(self):
        self._quiet(prepos_busy=True)

    def test_inside_the_peak_window(self):
        self._quiet(start=_dt.datetime(2026, 10, 4, 17, 0, 0))

    def test_it_starts_at_exactly_the_thresholds(self):
        h = Harness(soc=follow.EXPORT_START_SOC)
        self.assertEqual(h.run(15, sun=follow.EXPORT_MIN_SUN_WM2)[0].kind, "create")

    def test_an_array_short_of_the_house_is_not_probed(self):
        # Review finding: a 2500 W house over a 500 W array is not a throttled array.
        # A probe would be 4.5 kW out of the pack with nothing to release.
        h = Harness()
        h.run(900, load_w=2500.0, solar_w=500.0)
        self.assertEqual(h.kinds()[0], "create")
        self.assertTrue(h.actions[0].reason.startswith("covering"), h.actions[0].reason)
        self.assertFalse([a for a in h.actions if "export" in a.reason])
        self.assertLess(max(a.watts for a in h.actions), 2500)
        self.assertNotIn("export", h.fw.slot)
        self.assertEqual((h.fw._export_probes, h.fw._export_writes), (0, 0))

    def test_a_compressor_that_has_just_started_is_enough_to_hold_off(self):
        # One sample: the medians still say "covered". The newest sample is asked too.
        h = Harness()
        h.run(15, load_w=5900.0)
        self.assertEqual(h.actions, [])

    def test_one_quiet_sample_in_a_compressor_run_is_not_cover(self):
        # The newest sample says covered; the median of the last five does not.
        h = Harness(soc=98.0)
        h.run(60, load_w=5900.0)
        h.fw._slot = None                       # (whatever the house path did)
        self.assertEqual(h.run(15, soc_pct=100.0), [])
        self.assertEqual(h.fw._export_probes, 0)

    def test_a_pack_still_taking_the_sun_is_not_full_whatever_the_gauge_says(self):
        # The first run on the unit: reading 99%, array 3.7 kW and
        # running free, 3.3 kW of it going INTO the pack. The probe released nothing;
        # it sold what the pack was taking.
        h = Harness()
        self.assertEqual(h.run(900, solar_w=3727.0, load_w=490.0, battery_w=-3283.0,
                               soc_pct=99.0), [])
        self.assertEqual(h.fw._export_probes, 0)
        # ...and it starts once the pack has stopped taking it and the array is throttled.
        a = h.run(60, battery_w=-40.0)[0]
        self.assertEqual((a.kind, a.watts), ("create", 5000))

    def test_taking_the_sun_means_charging_at_more_than_200_w(self):
        h = Harness()
        self.assertEqual(h.run(300, battery_w=-201.0), [])
        h = Harness()
        self.assertEqual(h.run(15, battery_w=-200.0)[0].kind, "create")
        # The most a throttled full pack was seen taking does not hold it off.
        h = Harness()
        self.assertEqual(h.run(15, battery_w=-128.0)[0].kind, "create")

    def test_backfilled_rows_with_no_battery_reading_are_not_read_as_an_idle_pack(self):
        # The harness backfills four rows with no battery reading. One real sample of a
        # pack charging hard must not be outvoted by them as if they were 0 W.
        h = Harness()
        self.assertEqual([r[3] for r in h.fw._exp_hist], [None] * 4)
        self.assertEqual(h.run(15, battery_w=-3283.0), [])
        self.assertEqual(h.fw._export_probes, 0)

    def test_the_newest_sample_is_asked_as_well_as_the_median(self):
        h = Harness()
        h.run(60, battery_w=-40.0, soc_pct=98.0)                # idle, but not yet 99%
        self.assertEqual(h.run(15, battery_w=-2000.0), [])      # one sample of charging
        self.assertEqual(h.fw._export_probes, 0)
        h = Harness()
        h.run(60, battery_w=-2000.0, soc_pct=98.0)
        self.assertEqual(h.run(15, battery_w=-40.0), [])        # the median still says charging
        self.assertEqual(h.fw._export_probes, 0)

    def test_once_exporting_the_pack_reading_as_charging_does_not_end_it(self):
        # The entry rule is about what there is to release, not a reason to leave.
        h = exporting()
        h.run(45, battery_w=-500.0)
        self.assertEqual(len(h.actions), 2)

    def test_covering_the_house_means_within_150_w(self):
        h = Harness()
        h.run(60, load_w=951.0, solar_w=800.0)
        self.assertEqual(h.fw._export_probes, 0)
        h = Harness()
        h.run(60, load_w=950.0, solar_w=800.0)
        self.assertEqual(h.fw._export_probes, 1)


class Hysteresis(unittest.TestCase):
    def test_at_97_and_98_it_keeps_exporting_once_started(self):
        h = exporting()
        for soc in (98.0, 97.0, 96.0):
            h.run(300, soc_pct=soc)
            self.assertTrue(h.fw.slot["export"], soc)
        self.assertNotIn("delete", h.kinds())
        # Fifteen minutes: the only writes are the slot's own renewals, at the same size.
        self.assertEqual([(a.kind, a.watts) for a in h.actions[2:]],
                         [("modify", 4100)] * 3)
        self.assertIn("renewing before it expires", h.actions[-1].reason)

    def test_at_97_and_98_it_does_not_start(self):
        for soc in (98.9, 98.0, 97.0):
            h = Harness(soc=soc)
            self.assertEqual(h.run(900), [], soc)

    def test_once_it_has_left_it_comes_back_only_at_99_and_only_after_the_latch(self):
        h = exporting()
        h.run(15, hold="the EV is charging")
        self.assertEqual(h.kinds()[-1], "delete")
        h.run(2 * follow.EXPORT_REENTRY_S, soc_pct=98.0)
        self.assertEqual(len(h.actions), 3)
        h.run(15, soc_pct=99.0)
        self.assertEqual((h.actions[-1].kind, h.actions[-1].watts), ("create", 5000))


class HandsBackToTheHouse(unittest.TestCase):
    def test_the_house_load_path_resumes_on_a_later_tick(self):
        h = exporting()
        # Cloud: no usable sun, and a house now bigger than the array.
        h.run(600, load_w=2500.0, solar_w=500.0, sun=100.0)
        self.assertEqual(h.kinds()[2:], ["delete", "create"])
        gone, back = h.actions[2], h.actions[3]
        self.assertIn("leaving export", gone.reason)
        self.assertGreater(h.times[3], h.times[2])              # never the same call
        self.assertTrue(back.reason.startswith("covering"), back.reason)
        self.assertNotIn("export", back.reason)
        self.assertAlmostEqual(back.watts, 2500.0 * follow.SIZE_MARGIN, delta=2)
        self.assertNotIn("export", h.fw.slot)
        self.assertIn("holding", h.fw.status(h.now))
        self.assertEqual(h.fw._export_writes, 2)                # the house's are not its


class WriteCeiling(unittest.TestCase):
    def test_no_budget_no_probe(self):
        h = Harness(max_writes=0)
        self.assertEqual(h.run(900), [])
        self.assertIn("write ceiling reached", h.fw.status(h.now))

    def test_at_the_ceiling_the_slot_is_withdrawn_not_left_standing(self):
        # A slot nobody may resize or renew is not held: the delete is exempt from the
        # ceiling, and the export is over for the day.
        h = Harness(max_writes=1)
        h.run(900)
        self.assertEqual(h.kinds(), ["create", "delete"])
        self.assertEqual((h.times[1] - h.times[0]).total_seconds(), 15)
        self.assertIn("write ceiling reached (1/80 export, 1/1 all, today)",
                      h.actions[1].reason)
        self.assertIsNone(h.fw.slot)
        self.assertEqual(h.run(4 * 3600), [])

    def test_the_export_has_its_own_smaller_budget(self):
        with mock.patch.object(follow, "EXPORT_MAX_WRITES_PER_DAY", 3):
            h = Harness()
            h.run(3600)
            # probe, size, one renewal -- then out, with 196 of the day's writes left.
            self.assertEqual(h.kinds(), ["create", "modify", "modify", "delete"])
            self.assertIn("write ceiling reached (3/3 export", h.actions[-1].reason)
            self.assertEqual(h.fw.writes_used, 4)
            self.assertEqual(h.fw._export_writes, 3)            # the delete is not one
            self.assertEqual(h.run(3600), [])
            # The house-load slot is not affected by the export's budget.
            a = h.run(120, load_w=2500.0, solar_w=500.0, soc_pct=90.0)[0]
            self.assertEqual(a.kind, "create")
            self.assertTrue(a.reason.startswith("covering"), a.reason)

    def test_house_load_writes_do_not_count_against_the_export_budget(self):
        h = Harness(soc=90.0)
        h.run(3600, load_w=2500.0, solar_w=500.0)
        self.assertGreaterEqual(h.fw.writes_used, 3)
        self.assertEqual(h.fw._export_writes, 0)

    def test_the_budgets_come_back_the_next_day(self):
        with mock.patch.object(follow, "EXPORT_MAX_WRITES_PER_DAY", 2):
            h = Harness()
            h.run(1800)
            self.assertEqual(h.kinds(), ["create", "modify", "delete"])
            h.now = NOON + _dt.timedelta(days=1)
            self.assertEqual(h.run(45)[0].kind, "create")
            self.assertEqual(h.fw._export_writes, 1)


class FailedWrites(unittest.TestCase):
    def test_a_failed_create_with_an_id_is_orphaned_and_nothing_is_stacked_on_it(self):
        h = Harness()
        h.run(300, fail=("create",), fail_id="dev-9")
        self.assertEqual(h.kinds(), ["create"])
        self.assertIsNone(h.fw.slot)
        self.assertEqual(list(h.fw.orphans), ["dev-9"])
        self.assertEqual(list(h.fw.held_ids()), ["dev-9"])     # what a restart deletes
        self.assertNotIn("exporting", h.fw.status(h.now))

    def test_with_the_latch_out_of_the_way_an_orphan_alone_stops_a_new_probe(self):
        with mock.patch.object(follow, "EXPORT_REENTRY_S", 0):
            h = Harness()
            h.run(300, fail=("create",), fail_id="dev-9")
            self.assertEqual(h.kinds(), ["create"])
            self.assertIn("still being withdrawn", h.fw.status(h.now))
            h.fw.note_orphan_delete("dev-9", True, h.now.timestamp())
            a = h.run(15)[0]
            self.assertEqual((a.kind, a.watts), ("create", 5000))

    def test_a_failed_create_without_an_id_is_not_retried_for_30_minutes(self):
        h = Harness(max_writes=3)
        h.run(follow.EXPORT_REENTRY_S, fail=("create",))
        self.assertEqual(h.kinds(), ["create"])
        self.assertEqual(h.fw.writes_used, 1)

    def test_a_failed_modify_drops_the_slot_and_orphans_it(self):
        h = Harness()
        h.run(60)
        tid = h.fw.slot["timer_id"]
        h.run(15, fail=("modify",))
        self.assertEqual(h.kinds(), ["create", "modify"])
        self.assertIsNone(h.fw.slot)
        self.assertEqual(list(h.fw.orphans), [tid])
        self.assertNotIn("exporting", h.fw.status(h.now))
        self.assertEqual(h.run(300), [])        # nothing stacked while it is withdrawn

    def test_the_held_export_slot_is_what_a_restart_would_delete(self):
        h = exporting()
        self.assertEqual(h.fw.held_ids(), {h.fw.slot["timer_id"]: h.fw.slot["end_ts"]})


class Heartbeat(unittest.TestCase):
    def test_status_says_exporting_only_while_it_is(self):
        h = Harness()
        self.assertIn("no slot", h.fw.status(h.now))
        h.run(15)
        self.assertIn("exporting 5000 W", h.fw.status(h.now))
        self.assertNotIn("holding", h.fw.status(h.now))
        h.run(285)
        self.assertIn("exporting 4100 W", h.fw.status(h.now))
        h.run(15, sun=None)
        self.assertIn("no slot", h.fw.status(h.now))
        self.assertIn("leaving export", h.fw.status(h.now))


class TheSunComesFromTheWeatherTable(unittest.TestCase):
    def _con(self, weather=(), table=True):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE samples (ts, ok, soc_pct, grid_w, solar_w, load_w, batt_w)")
        now = time.time()
        con.executemany("INSERT INTO samples VALUES (?, 1, 100, 0, 800, 800, 0)",
                        [(now - k,) for k in (60, 45, 30, 15, 0)])
        if table:
            con.execute("CREATE TABLE weather (ts, ok, shortwave_wm2)")
            con.executemany("INSERT INTO weather VALUES (?, ?, ?)", weather)
        return con

    def _kwargs(self, con):
        fw = mock.Mock()
        fw.ticks_seen = 1
        fw.observe.return_value = follow._none("x")
        with mock.patch.object(controller, "apply_slot_action"):
            controller.follow_tick(con, fw, None, mock.Mock(), True, 3.0)
        self.assertEqual(fw.observe.call_count, 1)
        return fw.observe.call_args.kwargs

    def _sun(self, con):
        return self._kwargs(con)["sun_wm2"]

    def test_the_packs_measured_power_is_passed_through(self):
        con = self._con()
        con.execute("UPDATE samples SET batt_w = 1180")
        self.assertEqual(self._kwargs(con)["battery_w"], 1180.0)
        con.execute("UPDATE samples SET batt_w = -400")
        con.execute("UPDATE samples SET ts = ts + 1")
        self.assertEqual(self._kwargs(con)["battery_w"], -400.0)

    def test_a_missing_battery_reading_is_none_not_zero(self):
        con = self._con()
        con.execute("UPDATE samples SET batt_w = NULL")
        self.assertIsNone(self._kwargs(con)["battery_w"])

    def test_a_fresh_row_is_passed_through(self):
        now = time.time()
        self.assertEqual(self._sun(self._con([(now - 600, 1, 640)])), 640.0)

    def test_the_newest_ok_row_is_the_one_used(self):
        now = time.time()
        con = self._con([(now - 1800, 1, 300), (now - 900, 1, 640), (now - 60, 0, 999)])
        self.assertEqual(self._sun(con), 640.0)

    def test_a_row_older_than_45_minutes_is_none(self):
        now = time.time()
        self.assertEqual(self._sun(self._con([(now - 2640, 1, 640)])), 640.0)
        self.assertIsNone(self._sun(self._con([(now - 2760, 1, 640)])))

    def test_a_null_reading_is_none(self):
        self.assertIsNone(self._sun(self._con([(time.time() - 60, 1, None)])))

    def test_no_weather_table_is_none(self):
        self.assertIsNone(self._sun(self._con(table=False)))

    def test_a_weather_table_that_cannot_be_read_is_none(self):
        con = self._con(table=False)
        con.execute("CREATE TABLE weather (ts, ok)")            # no shortwave column
        con.execute("INSERT INTO weather VALUES (?, 1)", (time.time(),))
        self.assertIsNone(self._sun(con))

    def _shadow(self, weather, just_started=False, block=None):
        fw = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY, export_when_full=True)
        fw._export_startup_latch = just_started
        con = self._con(weather)
        ts = con.execute("SELECT max(ts) AS ts FROM samples").fetchone()["ts"]
        peak = FakeTariff().is_peak
        offpeak = not any(peak(_dt.datetime.fromtimestamp(ts + s))
                          for s in range(0, follow.EXPORT_STOP_LEAD_S + 1, 60))
        with mock.patch.object(controller, "_follow_hold", None), \
                mock.patch.object(controller, "_export_block", block):
            controller.follow_tick(con, fw, None, mock.Mock(), False, 3.0)
        return fw, offpeak

    def test_end_to_end_a_fresh_sunny_row_starts_the_export_in_shadow(self):
        fw, offpeak = self._shadow([(time.time() - 600, 1, 640)])
        if not offpeak:
            self.skipTest("the wall clock is inside or near the peak window")
        self.assertTrue(fw.slot["export"])
        self.assertEqual(fw.slot["watts"], 5000)

    def test_end_to_end_a_controller_that_has_just_started_starts_nothing(self):
        fw, _ = self._shadow([(time.time() - 600, 1, 640)], just_started=True)
        self.assertIsNone(fw.slot)

    def test_end_to_end_before_the_first_strategy_tick_it_starts_nothing(self):
        self.assertEqual(controller._export_block, "no strategy tick yet")
        fw, _ = self._shadow([(time.time() - 600, 1, 640)],
                             block=controller._export_block)
        self.assertIsNone(fw.slot)

    def test_end_to_end_a_stale_row_starts_nothing(self):
        fw, _ = self._shadow([(time.time() - 3600, 1, 640)])
        self.assertIsNone(fw.slot)


class ShortWait(unittest.TestCase):
    """The wait after an export ends is 5 minutes, but
    30 minutes after a probe that found nothing worth exporting."""

    def test_after_the_pack_backstop_it_probes_again_after_5_minutes(self):
        h = exporting()
        h.run(60, battery_w=2500.0)
        self.assertEqual(h.kinds()[-1], "delete")
        left = h.times[-1]
        h.run(follow.EXPORT_REENTRY_S + 120)
        creates = [t for t, a in zip(h.times, h.actions) if a.kind == "create" and t > left]
        self.assertTrue(creates)
        self.assertGreaterEqual((creates[0] - left).total_seconds(), follow.EXPORT_REENTRY_S)
        self.assertLessEqual((creates[0] - left).total_seconds(), follow.EXPORT_REENTRY_S + 60)

    def test_a_cloud_bank_under_30_minutes_does_not_end_the_day(self):
        # Reviewer's case: the array can make only 1100 W for 15 minutes, then 3850 W.
        h = Harness()
        h.run(900, load_w=300.0, solar_w=capped(1100.0))
        self.assertIsNone(h.fw._export_stopped_why)
        h.run(3600, load_w=300.0, solar_w=capped(ARRAY))
        self.assertIsNone(h.fw._export_stopped_why)
        self.assertTrue(h.fw.slot and h.fw.slot.get("export"), h.fw.status(h.now))

    def test_after_a_weak_leave_it_waits_30_minutes(self):
        h = Harness()
        h.run(300, load_w=300.0, solar_w=capped(1100.0))
        self.assertEqual(h.fw._export_weak_leaves, 1)
        self.assertGreaterEqual(h.fw._export_blocked_until - h.now.timestamp(),
                                follow.EXPORT_WEAK_REENTRY_S - 300)


# --- ride at the array (Policy.export_ride_array) ----------------------------------------
class Array:
    """A full pack under an export slot: the unit delivers
    the slot, the array gives what it can of it, and the pack gives the rest. With no
    export slot the array is held to the house and the pack gives nothing. `potential`
    is what the array could make; change it to move the sun."""

    def __init__(self, potential=ARRAY):
        self.potential = potential

    def _slot_w(self, h):
        slot = h.fw.slot
        return slot["watts"] if slot and slot.get("export") else None

    def solar(self, h):
        w = self._slot_w(h)
        return min(self.potential, w) if w is not None else HOUSE

    def pack(self, h):
        w = self._slot_w(h)
        return max(0.0, w - self.potential) if w is not None else 0.0


def riding(potential=ARRAY, seconds=900, **kw):
    h = Harness(ride=True, **kw)
    a = Array(potential)
    h.run(seconds, solar_w=a.solar, battery_w=a.pack)
    return h, a


class RideAtTheArray(unittest.TestCase):
    def test_the_policy_default_is_off(self):
        from solar_follower.adaptive.policy import Policy
        self.assertIs(Policy().export_ride_array, False)
        self.assertIs(Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY).export_ride_array,
                      False)

    def test_the_controller_hands_the_switch_to_the_follower(self):
        import inspect
        self.assertIn("export_ride_array=pol.export_ride_array",
                      inspect.getsource(controller.main))

    def test_the_numbers_are_the_chosen_ones(self):
        # The band is 0-250 W aiming at 125 W: a 100-150 W band reached the export write
        # ceiling in a replay of four days.
        self.assertEqual((follow.RIDE_UP_AT_W, follow.RIDE_HIGH_W, follow.RIDE_AIM_W),
                         (0.0, 250.0, 125.0))
        self.assertEqual(follow.RIDE_STEP_W, 100)
        self.assertEqual(follow.RIDE_UP_GAP_S, 90)
        self.assertEqual(follow.RIDE_REPROBE_AFTER, 3)

    def test_the_probe_and_its_first_sizing_are_unchanged(self):
        h, _ = riding(seconds=75)
        self.assertEqual([(x.kind, x.watts) for x in h.actions],
                         [("create", 5000), ("modify", 4100)])

    def test_it_settles_with_the_pack_inside_the_band(self):
        h, a = riding(seconds=1800)
        pack = h.fw.slot["watts"] - a.potential
        self.assertGreaterEqual(pack, follow.RIDE_UP_AT_W)
        self.assertLessEqual(pack, follow.RIDE_HIGH_W)
        self.assertIn("riding", h.fw._last_reason)

    def test_settled_it_writes_only_to_renew(self):
        h, _ = riding(seconds=1800)
        n = len(h.actions)
        h.run(3600, solar_w=Array().solar, battery_w=Array().pack)
        new = h.actions[n:]
        self.assertTrue(new)
        self.assertTrue(all(x.watts == h.actions[n - 1].watts for x in new), new)
        self.assertLessEqual(len(new), 3600 // (follow.EXPORT_SLOT_S - follow.RENEW_MARGIN_S) + 1)

    def test_under_a_falling_sun_it_costs_the_pack_less_than_the_headroom_sizing(self):
        def pack_kwh(ride):
            h = Harness(ride=ride)
            a = Array()
            used = 0.0
            for k in range(3 * 3600 // 60):
                a.potential = ARRAY - 10.0 * k             # 1800 W less over 3 hours
                h.run(60, solar_w=a.solar, battery_w=a.pack)
                used += a.pack(h) * 60 / 3.6e6
            return used
        self.assertLess(pack_kwh(True), 0.8 * pack_kwh(False))

    def test_a_falling_sun_is_followed_down_and_the_export_carries_on(self):
        h, a = riding(seconds=900)
        for p in range(3850, 2950, -50):           # 900 W less over 27 minutes
            a.potential = p
            h.run(90, solar_w=a.solar, battery_w=a.pack)
        self.assertTrue(h.fw.slot and h.fw.slot.get("export"))
        self.assertLessEqual(h.fw.slot["watts"] - a.potential, 300)
        self.assertGreaterEqual(h.fw.slot["watts"] - a.potential, 0)

    def test_an_array_held_down_steps_up_no_faster_than_every_90_s(self):
        h, a = riding(seconds=900)
        n = len(h.actions)
        a.potential += 450                         # the slot now holds the array down
        h.run(600, solar_w=a.solar, battery_w=a.pack)
        # Each step up waits RIDE_UP_GAP_S after the write before it. A step down is paced
        # only by the settle and the samples it needs, so only the gaps in front of steps
        # up are checked.
        steps = list(zip(h.times[n - 1:], h.actions[n - 1:]))
        ups = [(t0, t1) for (t0, _), (t1, x) in zip(steps, steps[1:]) if " up " in x.reason]
        self.assertGreaterEqual(len(ups), 2)
        for t0, t1 in ups:
            self.assertGreaterEqual((t1 - t0).total_seconds(), follow.RIDE_UP_GAP_S)
        pack = h.fw.slot["watts"] - a.potential
        self.assertGreaterEqual(pack, 0)
        self.assertLessEqual(pack, follow.RIDE_HIGH_W)

    def test_after_three_steps_up_with_nothing_from_the_pack_it_probes_again(self):
        h, a = riding(seconds=900)
        n = len(h.actions)
        probes = h.fw._export_probes
        a.potential += 1500                        # a cloud has passed
        h.run(900, solar_w=a.solar, battery_w=a.pack)
        new = h.actions[n:]
        self.assertEqual([x.watts - y.watts for x, y in zip(new[1:3], new[0:2])], [100, 100])
        self.assertTrue(any(x.watts == 5000 and "probing again" in x.reason for x in new))
        self.assertEqual(h.fw._export_probes, probes + 1)

    def test_a_charging_pack_steps_up_by_what_it_is_taking(self):
        h, a = riding(seconds=900)
        n = len(h.actions)
        slot = h.fw.slot["watts"]
        h.run(120, solar_w=float(slot), battery_w=-600.0)    # the array has 600 W more
        up = h.actions[n]
        self.assertEqual(up.watts, slot + 600)
        self.assertIn("the pack is taking 600 W", up.reason)

    def test_steps_a_minute_apart_count_in_a_row_at_a_60_s_cadence(self):
        h, a = riding(seconds=900, step_s=60)
        probes = h.fw._export_probes
        a.potential += 1500                        # a cloud has passed
        h.run(1500, solar_w=a.solar, battery_w=a.pack)
        self.assertEqual(h.fw._export_probes, probes + 1)

    def test_a_pack_over_600_w_still_ends_it(self):
        h, a = riding(seconds=900)
        h.run(120, solar_w=a.solar, battery_w=900.0)
        self.assertIsNone(h.fw.slot)
        self.assertEqual(h.actions[-1].kind, "delete")

    def test_riding_down_under_the_smallest_slot_ends_it(self):
        # A small house and a sun falling slowly enough that the pack never passes the
        # 600 W backstop: it is the ride's own 1500 W leave that ends the export.
        h, a = riding(seconds=900)
        while h.fw.slot and h.fw.slot.get("export") and a.potential > 1000:
            a.potential -= 50
            h.run(120, load_w=100.0, solar_w=a.solar, battery_w=a.pack)
        self.assertIsNone(h.fw.slot)
        self.assertIn("smallest export slot", h.actions[-1].reason)
        self.assertIn("riding", h.actions[-1].reason)

    def test_a_sun_rising_slowly_does_not_count_as_steps_in_a_row(self):
        # 110 W more every five minutes: each step up stands alone, so no new probe.
        h, a = riding(seconds=900)
        probes = h.fw._export_probes
        for _ in range(12):
            a.potential += 110
            h.run(300, solar_w=a.solar, battery_w=a.pack)
        self.assertEqual(h.fw._export_probes, probes)
        self.assertTrue(h.fw.slot and h.fw.slot.get("export"))

    def test_at_the_5000_w_top_the_log_says_so(self):
        h, a = riding(potential=6000.0, seconds=1800)
        self.assertEqual(h.fw.slot["watts"], 5000)
        self.assertIn("at the 5000 W top", h.fw._last_reason)

    def test_three_hours_of_steady_sun_stay_well_inside_the_export_write_ceiling(self):
        h, a = riding(seconds=3 * 3600)
        self.assertTrue(h.fw.slot and h.fw.slot.get("export"))
        self.assertLess(h.fw._export_writes, follow.EXPORT_MAX_WRITES_PER_DAY // 2)

    def test_a_noisy_falling_afternoon_stays_inside_the_export_write_ceiling(self):
        # The unit's pack reading moves in 42.5 W steps and jitters by one step; the sun
        # holds until 13:00 and then falls to 1700 W by 15:40 (about 16 W a minute).
        import random
        rnd = random.Random(17)
        h = Harness(ride=True)
        a = Array()

        def pack(hh):
            w = a.pack(hh) + rnd.choice((-42.5, 0.0, 42.5))
            return round(w / 42.5) * 42.5

        start = h.now
        while h.now < start.replace(hour=15, minute=35):
            mins = (h.now - start.replace(hour=13, minute=0)).total_seconds() / 60
            a.potential = ARRAY if mins <= 0 else max(1700.0, ARRAY - mins * 16.5)
            h.run(60, load_w=300.0, solar_w=a.solar, battery_w=pack)
        self.assertTrue(h.fw.slot and h.fw.slot.get("export"), h.fw.status(h.now))
        self.assertLess(h.fw._export_writes, follow.EXPORT_MAX_WRITES_PER_DAY)

    def test_switched_off_the_headroom_sizing_is_what_runs(self):
        h = Harness(ride=False)
        a = Array()
        h.run(1800, solar_w=a.solar, battery_w=a.pack)
        self.assertFalse(any("riding" in x.reason for x in h.actions))


if __name__ == "__main__":
    unittest.main()
