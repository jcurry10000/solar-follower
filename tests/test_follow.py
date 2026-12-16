"""Off-peak load following: does it cover the house without exporting, and does it
know when the pack is not its to spend?

The two failures this module has to not have, in order:
  1. EXPORTING. A fixed setpoint above the house load sells at the low export credit
     energy that is worth the higher off-peak import price tonight. Most of these tests
     are about the estimator that prevents it.
  2. ROBBING THE EVENING. Spending overnight what the next peak window needs turns an
     off-peak saving into a peak-price purchase. That is the energy gate.
Everything else is a guard around those two.
"""
import datetime as _dt
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import follow
from solar_follower.adaptive.follow import Follower, peak_reserve_kwh


class FakeTariff:
    """A tariff with a peak window from 17:00 to 20:00."""
    name = "fake"

    def is_peak(self, now):
        return 17 <= now.hour < 20


class Step:
    """Stands in for forecast.Step, which is a NamedTuple of exactly these four."""
    def __init__(self, ts, dt_h, load_kw, solar_kw):
        self.ts, self.dt_h, self.load_kw, self.solar_kw = ts, dt_h, load_kw, solar_kw


BASE_LOAD = 600.0
CAPACITY = 20.0
RESERVE_FLOOR = 20.0
# 3 kWh of 20.0 is 15 SoC points, so the gate sits at 20 + 5 + 15 = 40%.
PEAK_RESERVE = 3.0


class Harness:
    """Drives a Follower the way the controller does, at the 15 s sub-tick cadence.

    Like the prepos harness, it also does what the controller does after a decision --
    tells the follower the action was taken -- because without that the state machine
    never advances and every test trivially sees a create per sample.
    """

    def __init__(self, start=_dt.datetime(2026, 9, 21, 22, 0, 0), step_s=15,
                 soc=80.0, max_writes=follow.MAX_WRITES_PER_DAY):
        self.now = start
        self.step_s = step_s
        self.soc = soc
        self.fw = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY, max_writes=max_writes)
        self.actions = []

    def run(self, seconds, load_w, solar_w=0.0, soc_pct=None, reserve=PEAK_RESERVE,
            prepos_busy=False, apply_ok=True):
        out = []
        for _ in range(int(seconds // self.step_s)):
            lw = load_w(self.now) if callable(load_w) else load_w
            a = self.fw.observe(self.now, lw, solar_w,
                                self.soc if soc_pct is None else soc_pct,
                                reserve, prepos_busy=prepos_busy)
            if a.is_write:
                if a.kind == "create" and apply_ok:
                    a = a._replace(timer_id=str(a.start_ts))
                self.fw.note_write(a, ok=apply_ok)
                out.append(a)
                self.actions.append(a)
            self.now += _dt.timedelta(seconds=self.step_s)
        return out


class CoversTheHouse(unittest.TestCase):
    def test_a_quiet_night_buys_one_slot_and_then_holds_it(self):
        h = Harness()
        h.run(600, BASE_LOAD)
        self.assertEqual([a.kind for a in h.actions][:1], ["create"])
        # Everything after the create is a renewal, never a second create: a create
        # per sub-tick is the write storm this module exists not to be.
        self.assertEqual([a.kind for a in h.actions[1:]],
                         ["modify"] * len(h.actions[1:]))

    def test_the_slot_undershoots_the_house_rather_than_exporting(self):
        h = Harness()
        a = h.run(600, BASE_LOAD)[0]
        self.assertLess(a.watts, BASE_LOAD)
        self.assertAlmostEqual(a.watts, BASE_LOAD * follow.SIZE_MARGIN, delta=2)

    def test_with_the_sun_up_the_slot_is_the_whole_house_not_house_less_pv(self):
        # A slot is what battery PLUS solar deliver. Asking for
        # house-less-PV (475 W here, as an earlier version did) holds the pair to
        # 475 W and leaves the grid the other 1525 W.
        h = Harness(start=_dt.datetime(2026, 9, 21, 9, 0, 0))
        a = h.run(600, 2000.0, solar_w=1500.0)[0]
        self.assertAlmostEqual(a.watts, 2000.0 * follow.SIZE_MARGIN, delta=2)
        for said in ("load-less-PV = 500 W", "of load = 2000 W", "battery plus solar"):
            self.assertIn(said, a.reason)

    def test_at_night_the_slot_and_what_is_said_of_it_are_unchanged(self):
        h = Harness()
        a = h.run(600, 2000.0)[0]
        self.assertEqual(a.watts, 1900)
        self.assertTrue(a.reason.startswith(
            "covering 1900 W of house off the pack (p25 of 1 samples of "
            "load-less-PV = 2000 W); SoC"), a.reason)

    def test_whether_a_slot_is_wanted_is_still_decided_on_house_less_pv(self):
        # 2000 W of house under 1950 W of sun: 50 W would fall to the grid. No slot --
        # not a 1900 W one.
        h = Harness(start=_dt.datetime(2026, 9, 21, 9, 0, 0))
        self.assertEqual(h.run(600, 2000.0, solar_w=1950.0), [])

    def _closed_loop(self, potential_w, load_w, full_pack, seconds=900):
        """The unit as measured: with a slot, battery + solar = the slot. A full pack
        holds the array to the slot (and, with no slot, to the house); a pack with room
        lets the array run and takes the surplus. Returns (follower, grid W at the end)."""
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        solar = grid = None
        for _ in range(seconds // 15):
            slot = h.fw.slot
            if slot:
                solar = min(potential_w, slot["watts"]) if full_pack else potential_w
                grid = load_w - slot["watts"]
            else:
                solar = min(potential_w, load_w) if full_pack else potential_w
                grid = max(0.0, load_w - solar)
            h.run(15, load_w, solar_w=solar)
        return h, grid

    def test_closed_loop_a_compressor_over_the_array_is_covered_not_halved(self):
        # The shape seen on one installation: house 4668 W, array 2184 W under a 2296 W
        # slot, grid 2427 W.
        for full in (True, False):
            h, grid = self._closed_loop(potential_w=3900.0, load_w=4668.0, full_pack=full)
            self.assertEqual(h.fw.slot["watts"], 4435, full)        # 4668 x 0.95
            self.assertAlmostEqual(grid, 4668.0 * 0.05, delta=2)
            self.assertLessEqual(len(h.actions), 2, full)           # no hunting

    def _unit(self, h, potential_w, load_w, full_pack):
        """One sample of the unit as measured (see _closed_loop). Returns grid W."""
        slot = h.fw.slot
        if slot:
            solar = min(potential_w, slot["watts"]) if full_pack else potential_w
            grid = load_w - slot["watts"]
        else:
            solar = min(potential_w, load_w) if full_pack else potential_w
            grid = max(0.0, load_w - solar)
        h.run(15, load_w, solar_w=solar)
        return grid

    def test_closed_loop_a_slot_the_array_alone_fills_is_withdrawn(self):
        # Review finding: house 3000 W, array 2880 W then 3500 W, full pack. The slot
        # (2850 W) held the array to 2850 W, so "load less PV" read 150 W for ever and
        # the slot was renewed for ever, with the grid carrying 150 W the array had.
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0), soc=100.0)
        for _ in range(40):
            self._unit(h, 2600.0, 3000.0, True)
        self.assertEqual([(a.kind, a.watts) for a in h.actions], [("create", 2850)])
        for _ in range(240):                    # an hour of a clear sky
            grid = self._unit(h, 3500.0, 3000.0, True)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        self.assertIn("the array alone (2850 W) is filling the 2850 W slot",
                      h.actions[1].reason)
        self.assertEqual(grid, 0.0)

    def test_closed_loop_no_potential_makes_it_take_turns(self):
        # Every array output from 85% to 105% of the house, full pack and not: the slot
        # is created at most once and withdrawn at most once in an hour.
        for full in (True, False):
            for pct in range(85, 106):
                h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0), soc=100.0)
                for _ in range(240):
                    self._unit(h, 3000.0 * pct / 100.0, 3000.0, full)
                kinds = [a.kind for a in h.actions]
                self.assertLessEqual(kinds.count("create"), 1, (full, pct, kinds))
                self.assertLessEqual(kinds.count("delete"), 1, (full, pct, kinds))

    def test_a_new_slot_needs_a_shortfall_of_12_percent_of_the_house(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        self.assertEqual(h.run(600, 3000.0, solar_w=2641.0), [])    # 359 W: 11.97%
        self.assertIn("under 12% of the 3000 W house", h.fw.status(h.now))
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        a = h.run(600, 3000.0, solar_w=2640.0)[0]                   # 360 W: 12%
        self.assertEqual((a.kind, a.watts), ("create", 2850))

    def test_for_ten_minutes_after_a_daylight_withdrawal_it_needs_25_percent(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        h.run(120, 3000.0, solar_w=2000.0)
        h.run(120, 3000.0, solar_w=2950.0)      # the sun covers it: withdrawn
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        gone = h.now
        h.run(360, 3000.0, solar_w=2400.0)      # 20% short: not yet
        self.assertEqual(len(h.actions), 2)
        self.assertIn("under 25% of the 3000 W house (a slot was withdrawn in daylight",
                      h.fw.status(h.now))
        h.run(360, 3000.0, solar_w=2400.0)      # ...and after the ten minutes, yes
        self.assertEqual([a.kind for a in h.actions], ["create", "delete", "create"])
        self.assertGreaterEqual((h.now - gone).total_seconds(), follow.DAYLIGHT_DWELL_S)

    def test_the_ten_minutes_follow_a_pinned_withdrawal_too(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        h.run(120, 3000.0, solar_w=2000.0)
        h.run(120, 3000.0, solar_w=2779.0)      # 221 W short, but the array fills the slot
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        self.assertIn("the array alone", h.actions[1].reason)
        h.run(360, 3000.0, solar_w=2400.0)      # 20% short
        self.assertEqual(len(h.actions), 2)

    def test_daylight_means_more_than_50_w_of_sun(self):
        for sun, dwell in ((100.0, True), (40.0, False)):
            h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
            h.run(120, 3000.0, solar_w=sun)
            h.run(120, sun + 50.0, solar_w=sun)             # 50 W short: withdrawn
            self.assertEqual([a.kind for a in h.actions], ["create", "delete"], sun)
            self.assertEqual(h.fw._daylight_dwell_until > 0, dwell, sun)

    def test_a_compressor_start_is_not_held_up_by_that(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        h.run(120, 3000.0, solar_w=2000.0)
        h.run(120, 3000.0, solar_w=2950.0)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        a = h.run(120, 5900.0, solar_w=3900.0)[0]                   # 34% short
        self.assertEqual((a.kind, a.watts), ("create", 5000))       # capped at the ceiling

    def test_a_withdrawal_at_night_starts_no_dwell(self):
        h = Harness()
        h.run(120, 3000.0)
        h.run(120, 50.0)
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])
        self.assertEqual(h.fw._daylight_dwell_until, 0.0)

    def test_closed_loop_noisy_readings_do_not_buy_a_write_every_few_minutes(self):
        # Review finding: +/-3% of noise on both readings, the array at 84-92% of the
        # house, a full pack: 11-33 writes an hour.
        import random
        worst = 0
        for house in (800.0, 1500.0, 3000.0, 4500.0):
            for pct in (84, 85, 86, 88, 90, 91, 92, 94):
                rnd = random.Random(house + pct)
                h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0), soc=100.0)
                for _ in range(240):            # an hour
                    slot = h.fw.slot
                    pot = house * pct / 100.0
                    solar = min(pot, slot["watts"]) if slot else min(pot, house)
                    h.run(15, house * rnd.uniform(0.97, 1.03),
                          solar_w=solar * rnd.uniform(0.97, 1.03))
                worst = max(worst, len(h.actions))
                self.assertLessEqual(len(h.actions), 10, (house, pct))
        self.assertGreater(worst, 0)

    def test_a_slot_already_held_is_kept_down_to_the_100_w_floor(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        h.run(120, 3000.0, solar_w=2000.0)
        self.assertEqual([a.kind for a in h.actions], ["create"])
        h.run(240, 3000.0, solar_w=2770.0)      # 230 W short: under 8%, over 100 W
        self.assertEqual([a.kind for a in h.actions], ["create"])
        h.run(240, 3000.0, solar_w=2779.0)      # 97.5% of the 2850 W slot: pinned
        self.assertEqual([a.kind for a in h.actions], ["create", "delete"])

    def test_with_room_in_the_pack_an_array_over_the_slot_ends_it(self):
        # 1d, first row: a 431 W slot under 3.8 kW of sun, 3.1 kW going INTO the pack,
        # and the grid carrying 4.5 kW of a 5 kW house.
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        h.run(300, 453.0)
        self.assertEqual([(a.kind, a.watts) for a in h.actions], [("create", 430)])
        h.run(120, 5044.0, solar_w=3832.0)
        self.assertEqual(h.actions[1].kind, "delete")

    def test_closed_loop_a_house_the_array_can_carry_gets_no_slot(self):
        for full in (True, False):
            h, grid = self._closed_loop(potential_w=3900.0, load_w=900.0, full_pack=full)
            self.assertEqual(h.actions, [], full)
            self.assertEqual(grid, 0.0)

    def test_sun_covering_the_whole_house_buys_no_slot(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 12, 0, 0))
        self.assertEqual(h.run(600, 900.0, solar_w=3000.0), [])

    def test_a_tiny_baseline_is_not_worth_a_write(self):
        h = Harness()
        self.assertEqual(h.run(600, 90.0), [])

    def test_it_serves_the_baseline_prepos_would_have_declined(self):
        # The whole point of this module against prepos: 600 W is far below prepos's
        # 2500 W start step and 800 W slot floor, and it is what the grid carries all
        # night.
        h = Harness()
        self.assertTrue(h.run(600, BASE_LOAD))


class DoesNotExport(unittest.TestCase):
    """A load that alternates between two levels every sample, which is what motivated the
    estimator."""

    def _square_wave(self, low=500.0, high=1950.0):
        state = {"n": 0}

        def load(_now):
            state["n"] += 1
            return low if state["n"] % 2 else high
        return load

    def test_a_square_wave_is_sized_to_its_trough_not_its_middle(self):
        h = Harness()
        a = h.run(600, self._square_wave())[0]
        # The median would sit ~1200 W and export ~700 W on every low sample. p25 sits
        # at the trough, so the grid takes the peaks and nothing is sold.
        self.assertLessEqual(a.watts, 500.0)

    def test_the_whole_night_of_a_square_wave_never_exceeds_the_trough(self):
        h = Harness()
        h.run(3600, self._square_wave())
        sized = [a.watts for a in h.actions if a.watts is not None]
        self.assertTrue(sized)
        self.assertTrue(all(w <= 500.0 for w in sized), sized)

    def test_a_real_step_down_is_followed_down(self):
        h = Harness()
        h.run(600, 3000.0)
        before = [a.watts for a in h.actions if a.watts][-1]
        h.run(600, 500.0)
        after = [a.watts for a in h.actions if a.watts][-1]
        self.assertGreater(before, 2000)
        self.assertLess(after, 600)

    def test_a_drop_below_the_floor_gives_the_slot_back_entirely(self):
        h = Harness()
        h.run(600, BASE_LOAD)
        h.run(300, 50.0)
        self.assertEqual(h.actions[-1].kind, "delete")


class TheEnergyGate(unittest.TestCase):
    def test_it_stops_at_the_floor_the_next_peak_window_sets(self):
        # 3 kWh reserved of 20.0 = 15 points, plus 20 + 5 -> 40%.
        self.assertEqual(Harness(soc=45.0).run(600, BASE_LOAD)[0].kind, "create")
        self.assertEqual(Harness(soc=35.0).run(600, BASE_LOAD), [])

    def test_a_bigger_forecast_peak_holds_back_more_of_the_pack(self):
        # 8 kWh reserved = 38 points, so the floor is 63% and a 50% pack is off limits
        # even though the same pack was spendable against a 3 kWh evening.
        self.assertEqual(Harness(soc=50.0).run(600, BASE_LOAD)[0].kind, "create")
        self.assertEqual(Harness(soc=50.0).run(600, BASE_LOAD, reserve=8.0), [])

    def test_hitting_the_floor_mid_night_hands_the_slot_back(self):
        h = Harness(soc=45.0)
        h.run(300, BASE_LOAD)
        self.assertEqual(h.actions[0].kind, "create")
        h.run(300, BASE_LOAD, soc_pct=30.0)
        self.assertEqual(h.actions[-1].kind, "delete")

    def test_the_human_gated_reserve_floor_is_never_crossed(self):
        # Even with nothing at all reserved for the evening, the policy floor plus its
        # margin still stands -- floors stay human-gated, whatever the forecast says.
        self.assertEqual(Harness(soc=22.0).run(600, BASE_LOAD, reserve=0.0), [])


class WhoOwnsTheLever(unittest.TestCase):
    def test_it_stands_down_inside_the_peak_window(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 17, 0, 0))
        self.assertEqual(h.run(600, BASE_LOAD), [])

    def test_a_slot_is_handed_back_before_the_peak_window_opens(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 16, 55, 0))
        h.run(240, BASE_LOAD)
        self.assertEqual(h.actions[0].kind, "create")
        h.run(600, BASE_LOAD)
        self.assertEqual(h.actions[-1].kind, "delete")
        self.assertEqual(h.fw.slot, None)

    def test_prepos_takes_priority_and_gets_the_slot_back(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        self.assertEqual(h.actions[0].kind, "create")
        h.run(300, 4200.0, prepos_busy=True)
        self.assertEqual(h.actions[-1].kind, "delete")

    def test_it_does_not_write_at_all_while_prepos_is_mid_cycle(self):
        h = Harness()
        self.assertEqual(h.run(600, 4200.0, prepos_busy=True), [])


class WritePacing(unittest.TestCase):
    def test_a_small_drift_does_not_buy_a_write(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        n = len(h.actions)
        h.run(300, BASE_LOAD + follow.RESIZE_DEADBAND_W / 2)
        self.assertEqual(len(h.actions), n)

    def test_a_real_move_resizes_in_place_rather_than_rebuilding(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(300, BASE_LOAD + 1500)
        self.assertIn("modify", [a.kind for a in h.actions])
        self.assertNotIn("delete", [a.kind for a in h.actions])
        self.assertEqual(len([a for a in h.actions if a.kind == "create"]), 1)

    def test_resizes_are_paced(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(30, BASE_LOAD + 1500)
        h.run(30, BASE_LOAD + 3000)
        gaps = [b.start_ts - a.start_ts
                for a, b in zip(h.actions, h.actions[1:])
                if a.start_ts and b.start_ts]
        self.assertTrue(all(g >= follow.MIN_WRITE_GAP_S for g in gaps), gaps)

    def test_the_slot_self_expires_so_a_dead_controller_cannot_strand_it(self):
        h = Harness()
        a = h.run(300, BASE_LOAD)[0]
        self.assertEqual(a.end_ts - a.start_ts, follow.SLOT_MAX_S)

    def test_a_long_flat_night_renews_rather_than_expiring(self):
        h = Harness()
        h.run(4 * 3600, BASE_LOAD)
        self.assertTrue(h.fw.slot, "the slot should still be held after four hours")
        self.assertEqual(len([a for a in h.actions if a.kind == "create"]), 1)

    def test_the_ceiling_stops_new_slots(self):
        # Starts at 21:00 and stops short of midnight on purpose: the counter is keyed
        # to the calendar day, so a test that ran through it would be measuring the
        # reset rather than the ceiling.
        h = Harness(start=_dt.datetime(2026, 9, 21, 21, 0, 0), max_writes=1)
        h.run(2 * 3600, BASE_LOAD)
        self.assertEqual(len(h.actions), 1)

    def test_a_delete_is_never_refused_by_the_ceiling(self):
        h = Harness(max_writes=1)
        h.run(300, BASE_LOAD)
        self.assertEqual(h.actions[0].kind, "create")
        h.run(300, BASE_LOAD, soc_pct=25.0)
        self.assertEqual(h.actions[-1].kind, "delete")

    def test_the_budget_resets_with_the_day(self):
        h = Harness(start=_dt.datetime(2026, 9, 21, 23, 50, 0), max_writes=1)
        h.run(600, BASE_LOAD)                   # the create spends the whole ceiling
        self.assertEqual(len(h.actions), 1)
        h.run(1800, BASE_LOAD)                  # past midnight the counter starts again
        self.assertGreater(len(h.actions), 1)
        self.assertLessEqual(h.fw.writes_used, 1)

    def test_a_lost_create_is_not_retried_into_a_storm(self):
        h = Harness()
        h.run(600, BASE_LOAD, apply_ok=False)
        # Every failed create still counts against the ceiling, so a unit that is not
        # answering cannot be hammered: the budget runs out and the module says so.
        self.assertLessEqual(len(h.actions), follow.MAX_WRITES_PER_DAY)
        self.assertTrue(all(a.kind == "create" for a in h.actions))

    def test_a_lost_delete_is_asked_again(self):
        h = Harness()
        h.run(300, BASE_LOAD)
        h.run(60, BASE_LOAD, soc_pct=25.0, apply_ok=False)
        again = h.run(60, BASE_LOAD, soc_pct=25.0)
        self.assertEqual(again[0].kind, "delete")


class TheReserve(unittest.TestCase):
    def _steps(self, hours, load_kw, solar_kw, start=_dt.datetime(2026, 9, 21, 12, 0)):
        return [Step(int((start + _dt.timedelta(hours=h)).timestamp()), 1.0,
                     load_kw, solar_kw) for h in range(hours)]

    def test_it_sums_the_next_peak_windows_net_load(self):
        kwh, why = peak_reserve_kwh(self._steps(12, 2.0, 0.0), FakeTariff(),
                                    _dt.datetime(2026, 9, 21, 12, 0))
        # 17:00-20:00 is three hourly buckets of 2 kW = 6 kWh, plus the margin.
        self.assertAlmostEqual(kwh, 6.0 * (1 + follow.RESERVE_MARGIN_FRAC), places=3)
        self.assertIn("6.0 kWh", why)

    def test_solar_inside_the_peak_window_reduces_what_must_be_held(self):
        kwh, _ = peak_reserve_kwh(self._steps(12, 2.0, 1.5), FakeTariff(),
                                  _dt.datetime(2026, 9, 21, 12, 0))
        self.assertAlmostEqual(kwh, 1.5 * (1 + follow.RESERVE_MARGIN_FRAC), places=3)

    def test_solar_never_makes_the_reserve_negative(self):
        kwh, _ = peak_reserve_kwh(self._steps(12, 1.0, 9.0), FakeTariff(),
                                  _dt.datetime(2026, 9, 21, 12, 0))
        self.assertEqual(kwh, 0.0)

    def test_only_the_first_peak_window_is_counted(self):
        # Two evenings in the horizon; the pack only owes the next one.
        kwh, _ = peak_reserve_kwh(self._steps(36, 2.0, 0.0), FakeTariff(),
                                  _dt.datetime(2026, 9, 21, 12, 0))
        self.assertAlmostEqual(kwh, 6.0 * (1 + follow.RESERVE_MARGIN_FRAC), places=3)

    def test_no_forecast_falls_back_conservatively_rather_than_to_zero(self):
        kwh, why = peak_reserve_kwh([], FakeTariff(), _dt.datetime(2026, 9, 21, 12, 0))
        self.assertEqual(kwh, follow.NO_FORECAST_RESERVE_KWH)
        self.assertIn("fallback", why)


class Restart(unittest.TestCase):
    def test_a_restart_seeds_its_window_instead_of_sizing_off_one_sample(self):
        fw = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY)
        now = _dt.datetime(2026, 9, 21, 22, 0, 0)
        # A spike is the newest sample; the seeded history says the house is quiet.
        fw.seed([(now.timestamp() - s, 500.0, 0.0) for s in range(75, 0, -15)])
        a = fw.observe(now, 4000.0, 0.0, 80.0, PEAK_RESERVE)
        self.assertEqual(a.kind, "create")
        self.assertLess(a.watts, 600)

    def test_seeding_is_idempotent_on_the_hot_path(self):
        fw = Follower(FakeTariff(), RESERVE_FLOOR, CAPACITY)
        now = _dt.datetime(2026, 9, 21, 22, 0, 0)
        fw.seed([(now.timestamp() - 15, 500.0, 0.0)])
        fw.seed([(now.timestamp() - 15, 9000.0, 0.0)])
        a = fw.observe(now, 500.0, 0.0, 80.0, PEAK_RESERVE)
        self.assertLess(a.watts, 600)


if __name__ == "__main__":
    unittest.main()


class TheReserveUplift(unittest.TestCase):
    """The reserve must not borrow the LP's forecast bias.

    Measured on one installation over five days, forecast as of 10:00 against the peak
    window that actually happened: the LP's z=0.88 predicts 7.8 kWh of net peak load against an actual 3.0.
    That puts the gate's floor at 63-81%, and a pack that ends the peak at 77-91% then
    has almost nothing to spend -- the module would look like it worked and do nothing.
    """
    def test_it_has_its_own_uplift_and_it_is_far_below_the_lps(self):
        from solar_follower.adaptive.policy import Policy
        self.assertLess(follow.RESERVE_UPLIFT_Z, Policy().load_forecast_uplift_z / 2)

    def test_the_uplift_matches_this_decisions_cost_asymmetry(self):
        # Example prices: 0.20 off-peak and 0.46 on-peak, all charges included.
        # under-reserve: spend at 0.20, re-buy at peak 0.46 -> -0.26
        # over-reserve:  buy that kWh off-peak instead     -> -0.20
        # cost-minimising quantile = 0.26 / (0.26 + 0.20) = 0.565 -> z ~= 0.16
        import statistics as _s
        under, over = 0.46 - 0.20, 0.20
        q = under / (under + over)
        z = _s.NormalDist().inv_cdf(q)
        self.assertAlmostEqual(follow.RESERVE_UPLIFT_Z, z, delta=0.03)

    def test_the_controller_feeds_the_forecast_this_z_and_not_the_policys(self):
        import inspect
        from solar_follower.adaptive import controller
        # The forecast call moved from main() into controller.refresh_reserve(), which both
        # the 300 s refresh and the refresh at peak end use.
        src = inspect.getsource(controller.refresh_reserve)
        self.assertIn("uplift_z=follow.RESERVE_UPLIFT_Z", src)
        self.assertNotIn("uplift_z=pol.load_forecast_uplift_z", src)


class SlotWriteCost(unittest.TestCase):
    """The scorer that turns production into the soak test for "is a write free?".

    It must not call a RETARGET a dropout -- a modify is supposed to change the output --
    and it must not call a compressor stopping a dropout either.
    """
    def _db(self, samples, writes_):
        import sqlite3
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE samples (ts INT, ok INT, batt_w REAL, grid_w REAL, "
                    "load_w REAL)")
        con.executemany("INSERT INTO samples VALUES (?,1,?,?,?)", samples)
        con.execute("CREATE TABLE follow_log (ts INT, kind TEXT, watts INT, "
                    "timer_id TEXT, live INT, ok INT, reason TEXT)")
        con.executemany("INSERT INTO follow_log VALUES (?,?,?,?,?,1,'')", writes_)
        con.commit()
        return con

    def _run(self, batt_after, grid_after, new_w=1000):
        from solar_follower.adaptive import slotcost
        t = 1_790_000_000
        rows = [(t - 60 + 15 * i, 1000.0, 50.0, 1050.0) for i in range(4)]
        rows += [(t + 10 + 15 * i, batt_after, grid_after, 1050.0) for i in range(4)]
        # A create first, so the modify has an established setpoint to be judged
        # against -- score() refuses to judge a write with no prior honoured slot.
        con = self._db(rows, [(t - 300, "create", 1000, "slot1", 1),
                              (t, "modify", new_w, "slot1", 1)])
        return slotcost.score(con, slotcost.writes(con, t - 100)[0])

    def test_a_held_output_is_not_a_dropout(self):
        self.assertFalse(self._run(1000.0, 50.0)["dropout"])

    def test_output_collapsing_while_the_grid_picks_it_up_is_a_dropout(self):
        self.assertTrue(self._run(0.0, 1050.0)["dropout"])

    def test_a_deliberate_retarget_downward_is_not_a_dropout(self):
        # Asked for 300 W and got 300 W: the output moved because we moved it.
        self.assertFalse(self._run(300.0, 750.0, new_w=300)["dropout"])

    def test_the_load_going_away_is_not_a_dropout(self):
        # Battery near zero but the grid did NOT pick anything up -- the house went quiet.
        self.assertFalse(self._run(0.0, 20.0)["dropout"])

    def test_shadow_writes_are_not_scored(self):
        from solar_follower.adaptive import slotcost
        t = 1_790_000_000
        rows = [(t - 60 + 15 * i, 1000.0, 50.0, 1050.0) for i in range(4)]
        rows += [(t + 10 + 15 * i, 0.0, 1050.0, 1050.0) for i in range(4)]
        con = self._db(rows, [(t - 300, "create", 1000, "slot1", 1)])
        con.execute("INSERT INTO follow_log VALUES (?,?,?,?,0,NULL,'')",
                    (t, "modify", 1000, "slot1"))
        con.commit()
        self.assertIsNone(slotcost.score(con, slotcost.writes(con, t - 100)[-1]))

    def test_a_slot_the_unit_never_honoured_is_not_judged(self):
        """A false positive that nearly took the follower offline.

        The unit accepted a 1,901 W slot at 100% SoC with the array producing, then
        delivered 11 W. Output vanishing after a write is the exact signature being
        hunted -- but there was no output to lose, and the cause was the unit declining
        the slot, not the write costing anything.
        """
        from solar_follower.adaptive import slotcost
        t = 1_790_000_000
        rows = [(t - 60 + 15 * i, 5.0, 2100.0, 4600.0) for i in range(4)]
        rows += [(t + 10 + 15 * i, 11.0, 2400.0, 4600.0) for i in range(4)]
        con = self._db(rows, [(t - 300, "create", 1901, "slot1", 1),
                              (t, "modify", 2296, "slot1", 1)])
        self.assertIsNone(slotcost.score(con, slotcost.writes(con, t - 100)[-1]))

    def test_a_create_is_never_judged_for_write_cost(self):
        from solar_follower.adaptive import slotcost
        t = 1_790_000_000
        rows = [(t - 60 + 15 * i, 0.0, 1050.0, 1050.0) for i in range(4)]
        rows += [(t + 10 + 15 * i, 0.0, 1050.0, 1050.0) for i in range(4)]
        con = self._db(rows, [(t, "create", 1000, "slot1", 1)])
        self.assertIsNone(slotcost.score(con, slotcost.writes(con, t - 100)[0]))

    def _export_shrink_db(self):
        """A write seen on one installation, with its real numbers.

        A 5000 W export probe had the pack giving 2162 W with the array covering the rest
        and the house exporting. The follower shrank it to 2500 W to match the array; the
        pack went to -313 W and the grid rose 2301 W because the export stopped.
        """
        import sqlite3
        t = 1_790_000_000
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE samples (ts INT, ok INT, batt_w REAL, grid_w REAL, "
                    "load_w REAL, solar_w REAL)")
        rows = [(t - 60 + 15 * i, 2162.0, -2300.0, 367.0, 738.0) for i in range(4)]
        rows += [(t + 10 + 15 * i, -313.0, 1.0, 367.0, 2291.0) for i in range(4)]
        con.executemany("INSERT INTO samples VALUES (?,1,?,?,?,?)", rows)
        con.execute("CREATE TABLE follow_log (ts INT, kind TEXT, watts INT, "
                    "timer_id TEXT, live INT, ok INT, reason TEXT)")
        con.executemany("INSERT INTO follow_log VALUES (?,?,?,?,1,1,?)", [
            (t - 70, "create", 5000, "x1",
             "export slot: probe to release the array -- pv median 738 W over a 367 W "
             "house, want 5000 W, SoC 100%, sun 694 W/m2"),
            (t, "modify", 2500, "x1",
             "target moved 5000 -> 2500 W (export slot: pv median 2291 W + 250 W "
             "headroom, want 2500 W, SoC 100%)")])
        con.commit()
        return con, t

    def test_an_export_probe_shrinking_is_not_a_dropout(self):
        # Judged on battery plus array: about 2 kW out after a shrink to 2.5 kW is the
        # setpoint being met, not output lost.
        from solar_follower.adaptive import slotcost
        con, t = self._export_shrink_db()
        s = slotcost.score(con, slotcost.writes(con, t - 100)[-1])
        self.assertIsNotNone(s)
        self.assertFalse(s["dropout"])

    def test_an_export_sample_without_an_array_reading_is_left_out(self):
        # Read as a 0 W array, the -313 W battery sample would score a false dropout.
        from solar_follower.adaptive import slotcost
        con, t = self._export_shrink_db()
        con.execute("UPDATE samples SET solar_w = NULL WHERE ts = ?", (t + 10,))
        con.commit()
        self.assertFalse(slotcost.score(con, slotcost.writes(con, t - 100)[-1])["dropout"])

    def test_an_export_slot_whose_output_collapses_is_still_a_dropout(self):
        # The review's case: a riding export slot where the unit's whole output goes to
        # about zero and the grid picks up the house. Excluding export writes would hide it.
        from solar_follower.adaptive import slotcost
        con, t = self._export_shrink_db()
        con.execute("DELETE FROM samples WHERE ts > ?", (t,))
        con.executemany("INSERT INTO samples VALUES (?,1,?,?,?,?)",
                        [(t + 10 + 15 * i, 0.0, 2600.0, 367.0, 50.0) for i in range(4)])
        con.execute("UPDATE follow_log SET reason='target moved 5000 -> 2500 W (export slot "
                    "(riding): the pack gives 300 W, over 250 W -- down to 2500 W)' "
                    "WHERE kind='modify'")
        con.commit()
        self.assertTrue(slotcost.score(con, slotcost.writes(con, t - 100)[-1])["dropout"])

    def test_the_same_numbers_on_a_house_load_slot_are_still_a_dropout(self):
        # The exclusion is by the export marker alone; it must not hide a real dropout.
        from solar_follower.adaptive import slotcost
        con, t = self._export_shrink_db()
        con.execute("UPDATE follow_log SET reason='target moved 5000 -> 2500 W'")
        con.commit()
        self.assertTrue(slotcost.score(con, slotcost.writes(con, t - 100)[-1])["dropout"])

    def test_a_peak_write_is_priced_at_the_peak_rate(self):
        from solar_follower.adaptive import slotcost
        off = slotcost.cost_bound([({"table": "follow_log"}, {"unexplained_w": 1000.0})])[1]
        peak = slotcost.cost_bound([({"table": "prepos_log"}, {"unexplained_w": 1000.0})])[1]
        self.assertAlmostEqual(peak / off, slotcost.PEAK_PRICE / slotcost.OFFPEAK_PRICE)

    def test_the_verdict_is_the_cost_not_the_count(self):
        from solar_follower.adaptive import slotcost
        small = [({}, {"unexplained_w": 170.0})] + [({}, {"unexplained_w": 0.0})] * 96
        self.assertFalse(slotcost.is_material(small))
        big = [({}, {"unexplained_w": 3000.0})] * 10
        self.assertTrue(slotcost.is_material(big))


class SlotWriteCostReport(unittest.TestCase):
    """The daily report's verdict line must agree with tools/write_cost.py."""

    def _section(self, unexplained, dropouts):
        from unittest import mock
        from solar_follower.report import daily
        from solar_follower.adaptive import slotcost
        rows = [({}, {"unexplained_w": u}) for u in unexplained]
        with mock.patch.object(slotcost, "summarise",
                               return_value=(len(rows), dropouts, len(rows), dropouts,
                                             0, rows)):
            return "\n".join(daily._slot_write_cost_section(None))

    def test_a_negligible_dip_does_not_raise_the_alarm(self):
        text = self._section([170.0, 335.0] + [0.0] * 95, dropouts=2)
        self.assertNotIn("COSTING OUTPUT", text)
        self.assertIn("no action needed", text)

    def test_a_material_cost_still_raises_the_alarm(self):
        text = self._section([3000.0] * 30, dropouts=30)
        self.assertIn("COSTING OUTPUT", text)

    def test_frequent_cheap_dropouts_still_raise_the_alarm(self):
        # The review's case: 3000 W lost on 30% of writes, a monthly cost under the cost
        # limit, where the cost test alone said "no action needed".
        text = self._section([3000.0] * 30 + [0.0] * 70, dropouts=30)
        self.assertIn("COSTING OUTPUT", text)
        self.assertIn("30%", text)

    def test_a_rate_on_too_few_writes_is_not_an_alarm(self):
        text = self._section([100.0] * 5 + [0.0] * 5, dropouts=5)
        self.assertNotIn("COSTING OUTPUT", text)

    def test_no_dropouts_reads_as_free(self):
        text = self._section([0.0] * 30, dropouts=0)
        self.assertIn("the lever is still free", text)


class LessonsFromTheFirstLiveNight(unittest.TestCase):
    """Lessons from the follower's first live night on one installation."""

    def test_the_deep_night_baseline_is_served(self):
        # On one installation the deep-night load was typically under 200 W. At the old 200 W
        # floor most of those samples bought nothing and the pre-dawn hours went unserved.
        h = Harness()
        self.assertTrue(h.run(600, 179.0), "a 179 W house is a plausible overnight load")

    def test_a_house_quiet_enough_to_be_noise_is_still_declined(self):
        h = Harness()
        self.assertEqual(h.run(600, 60.0), [])

    def test_a_shrink_does_not_wait_out_the_pacing_floor(self):
        # A compressor ends: the slot must come down now, not in 60 s, or the pack
        # exports the difference. This was 0.15 of the night's 0.18 kWh.
        h = Harness()
        h.run(300, 3800.0)
        n = len(h.actions)
        h.run(30, 300.0)                 # well inside MIN_WRITE_GAP_S
        self.assertGreater(len(h.actions), n)
        self.assertEqual(h.actions[-1].kind, "modify")
        self.assertLess(h.actions[-1].watts, 1000)

    def test_a_growth_still_waits(self):
        # The pacing floor still does its job in the direction that makes storms.
        h = Harness()
        h.run(300, 300.0)
        n = len(h.actions)
        h.run(30, 3800.0)
        self.assertEqual(len(h.actions), n)
