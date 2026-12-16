"""The forecast-sized pre-peak top-up, and the guards that a review added.

What is pinned here is behaviour ACROSS ticks and ACROSS modules, which the single-call
tests in test_policy cannot see: the top-up latches (one start, one stop), ends before the
peak, leaves no force-charge threshold behind, is not armed by a stale forecast, and the
load follower does not discharge against it. The target is what the coming peak is
forecast to need; a hot day is one where that hits the ceiling.
"""
import datetime as dt, json, os, sqlite3, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.common.rateplan import RatePlan
from solar_follower.common import ratelimit
from solar_follower.common.readings import Telemetry, sample_to_telemetry
from solar_follower.adaptive.policy import Policy, BridgeState, load_state, save_state
from unittest import mock
from solar_follower.adaptive.engine import (decide, ExternalSignals, PCT, TOPUP_STOP_LEAD_S,
                                     TOPUP_MIN_RUNWAY_S, topup_target_pct)
from solar_follower.adaptive import signals, follow, controller
from solar_follower.logger import battery, weather

DAY = dt.datetime(2026, 10, 4)
LIVE = dict(safety_soc_pct=0.0, reserve_floor_pct=20.0, peak_target_floor_pct=20.0,
            grid_charge_emergency_pct=10.0, full_target_pct=95.0, prepeak_topup_enabled=False,
            battery_capacity_kwh=20.0, charge_power_kw=6.5, charge_derate=0.8,
            prepeak_margin_frac=0.15, hvac_grid_assist_pct=0.0, solar_low_floor_bump_pct=0.0,
            topup_to_peak_need=True)
HOT, MILD = 16.2, 4.0            # kWh the peak is forecast to need: a hot day's figure, and a mild day's


def telem(soc):
    return Telemetry(soc_pct=soc, grid_w=0, solar_w=0, load_w=500, battery_w=0, status=0)


def run_day(pol, soc0, charge_kw, need=HOT, start=(11, 0), end=(17, 20), tick_s=300,
            drift=lambda now, soc: 0.0, need_fn=None, override=None):
    """Tick the real engine through an afternoon. The pack gains charge_kw only while the
    last config written has force-charge on, the way the unit behaves. Returns
    [(time, mode, soc, cfg)] and the final state."""
    plan, state, soc = RatePlan(), BridgeState(), float(soc0)
    now = DAY.replace(hour=start[0], minute=start[1])
    stop = DAY.replace(hour=end[0], minute=end[1])
    charging, out = False, []
    while now <= stop:
        if charging:
            soc = min(100.0, soc + 100.0 * charge_kw * (tick_s / 3600) / pol.battery_capacity_kwh)
        soc += drift(now, soc)
        ext = ExternalSignals(peak_need_kwh=need_fn(now) if need_fn else need)
        if override:
            ext.topup_override_pct, ext.topup_ready_by = override
        d = decide(now, telem(float(int(soc))), plan, pol, ext, state)
        state = d.state
        charging = d.config.get("ACDCForceCHGEN") == 1
        out.append((now, d.mode, soc, d.config))
        now += dt.timedelta(seconds=tick_s)
    return out, state


def transitions(out):
    modes = [m for _, m, _, _ in out]
    return [(a, b) for a, b in zip(modes, modes[1:]) if a != b]


class TopupLatch(unittest.TestCase):
    def test_one_start_one_stop_at_every_charge_rate(self):
        pol = Policy(**LIVE)
        for kw in (3.0, 4.0, 5.2, 6.0, 6.5):
            out, _ = run_day(pol, 40, kw)
            tr = transitions(out)
            starts = [x for x in tr if x[1] == "PREPEAK_TOPUP"]
            self.assertEqual(len(starts), 1, f"{kw} kW: {tr}")
            self.assertLessEqual(len(tr), 3, f"{kw} kW flapped: {tr}")   # start, stop, peak

    def test_never_in_topup_inside_the_stop_lead_or_the_peak(self):
        pol = Policy(**LIVE)
        peak = DAY.replace(hour=17)
        for kw in (2.0, 4.0, 6.5):                     # 2 kW cannot finish: must still stop
            out, _ = run_day(pol, 13, kw)
            for now, mode, _, cfg in out:
                if now >= peak - dt.timedelta(seconds=TOPUP_STOP_LEAD_S):
                    self.assertNotEqual(mode, "PREPEAK_TOPUP", f"{kw} kW at {now:%H:%M}")
                    self.assertEqual(cfg["ACDCForceCHGEN"], 0)

    def test_reaches_target_at_the_measured_rate(self):
        out, _ = run_day(Policy(**LIVE), 13, 6.0)
        at_peak = [soc for now, _, soc, _ in out if now == DAY.replace(hour=17)][0]
        self.assertGreaterEqual(at_peak, 94.0)

    def test_done_means_done_until_the_peak(self):
        # the pack reaches target at ~14:00, then loses 10 points by 15:00 -- far enough
        # under target, and early enough, that an unlatched top-up WOULD start again
        def drift(now, soc):
            return -1.0 if dt.time(14, 30) <= now.time() < dt.time(15, 20) else 0.0
        out, _ = run_day(Policy(**LIVE), 80, 6.5, start=(13, 0), drift=drift)
        starts = [x for x in transitions(out) if x[1] == "PREPEAK_TOPUP"]
        self.assertEqual(len(starts), 1)
        low = [soc for now, _, soc, _ in out if now.time() == dt.time(16, 0)][0]
        self.assertLess(low, 90.0)                      # it really did sag, and was left alone

    def test_a_forecast_that_drops_mid_charge_does_not_stop_it(self):
        flip = lambda now: None if now >= DAY.replace(hour=15, minute=30) else HOT
        out, _ = run_day(Policy(**LIVE), 20, 5.2, need_fn=flip)
        self.assertEqual(len([x for x in transitions(out) if x[1] == "PREPEAK_TOPUP"]), 1)
        self.assertEqual(len([x for x in transitions(out) if x[0] == "PREPEAK_TOPUP"]), 1)
        self.assertGreaterEqual([soc for now, _, soc, _ in out if now == DAY.replace(hour=17)][0], 94.0)

    def test_mild_day_never_charges(self):
        # 4 kWh over a 20% floor is a 40% target; PV has the pack at 60% -- nothing bought
        out, _ = run_day(Policy(**LIVE), 60, 6.0, need=MILD)
        self.assertNotIn("PREPEAK_TOPUP", [m for _, m, _, _ in out])

    def test_mild_day_with_a_low_pack_buys_only_the_shortfall(self):
        out, _ = run_day(Policy(**LIVE), 25, 6.0, need=MILD)
        want = 20.0 + 100.0 * MILD / 20.0
        self.assertEqual(topup_target_pct(Policy(**LIVE), ExternalSignals(peak_need_kwh=MILD))[0],
                         float(round(want)))
        top = [c for _, m, _, c in out if m == "PREPEAK_TOPUP"]
        self.assertTrue(top)
        self.assertEqual(top[0]["ForceGridStopCHG_SOC"], int(round(want)) * PCT)
        at_peak = [soc for now, _, soc, _ in out if now == DAY.replace(hour=17)][0]
        self.assertLess(at_peak, want + 4)

    def test_no_forecast_never_charges(self):
        out, _ = run_day(Policy(**LIVE), 13, 6.0, need=None)
        self.assertNotIn("PREPEAK_TOPUP", [m for _, m, _, _ in out])

    def test_no_start_without_a_real_deficit_or_runway(self):
        pol, plan = Policy(**LIVE), RatePlan()
        ext = ExternalSignals(peak_need_kwh=HOT)
        # 94% against a 95% target: not worth two config writes
        d = decide(DAY.replace(hour=16), telem(94), plan, pol, ext, BridgeState())
        self.assertEqual(d.mode, "OFFPEAK_SOLAR")
        # a big deficit, but seconds before the stop lead: it could only start and stop
        late = DAY.replace(hour=17) - dt.timedelta(seconds=TOPUP_STOP_LEAD_S + TOPUP_MIN_RUNWAY_S - 30)
        d = decide(late, telem(50), plan, pol, ext, BridgeState())
        self.assertEqual(d.mode, "OFFPEAK_SOLAR")
        early = DAY.replace(hour=17) - dt.timedelta(seconds=TOPUP_STOP_LEAD_S + TOPUP_MIN_RUNWAY_S + 30)
        self.assertEqual(decide(early, telem(50), plan, pol, ext, BridgeState()).mode, "PREPEAK_TOPUP")

    def test_latch_survives_a_restart_and_a_new_day_clears_it(self):
        pol, plan = Policy(**LIVE), RatePlan()
        d = decide(DAY.replace(hour=16), telem(40), plan, pol,
                   ExternalSignals(peak_need_kwh=HOT), BridgeState())
        self.assertEqual(d.mode, "PREPEAK_TOPUP")
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        save_state(path, d.state)
        st = load_state(path)
        self.assertEqual((st.topup_peak, st.topup_target_pct),
                         (d.state.topup_peak, d.state.topup_target_pct))
        # restart mid-charge with no forecast at all: still charging, to the same target
        d2 = decide(DAY.replace(hour=16, minute=5), telem(50), plan, pol, ExternalSignals(), st)
        self.assertEqual(d2.mode, "PREPEAK_TOPUP")
        self.assertEqual(d2.config["ForceGridStopCHG_SOC"], d.config["ForceGridStopCHG_SOC"])
        # the same stale latch the next morning must not start a charge
        d3 = decide(DAY.replace(day=5, hour=9), telem(50), plan, pol,
                    ExternalSignals(peak_need_kwh=MILD), st)
        self.assertEqual(d3.mode, "OFFPEAK_SOLAR")
        self.assertIsNone(d3.state.topup_peak)

    def test_done_latch_survives_a_restart(self):
        pol, plan = Policy(**LIVE), RatePlan()
        ext = ExternalSignals(peak_need_kwh=HOT)
        d = decide(DAY.replace(hour=15), telem(40), plan, pol, ext, BridgeState())
        done = decide(DAY.replace(hour=15, minute=5), telem(95), plan, pol, ext, d.state)
        self.assertEqual((done.mode, bool(done.state.topup_done_peak)), ("OFFPEAK_SOLAR", True))
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        save_state(path, done.state)
        again = decide(DAY.replace(hour=15, minute=10), telem(80), plan, pol, ext, load_state(path))
        self.assertEqual(again.mode, "OFFPEAK_SOLAR")

    def test_switching_the_topup_off_drops_a_latched_charge(self):
        plan = RatePlan()
        d = decide(DAY.replace(hour=16), telem(40), plan, Policy(**LIVE),
                   ExternalSignals(peak_need_kwh=HOT), BridgeState())
        off = Policy(**dict(LIVE, topup_to_peak_need=False))
        d2 = decide(DAY.replace(hour=16, minute=5), telem(45), plan, off,
                    ExternalSignals(peak_need_kwh=HOT), d.state)
        self.assertEqual(d2.mode, "OFFPEAK_SOLAR")

    def test_a_truncated_state_file_is_a_fresh_state_not_a_crash(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        for junk in ("", "{", "[1]"):
            open(path, "w").write(junk)
            with mock.patch("builtins.print"):
                self.assertEqual(load_state(path), BridgeState())

    def test_save_state_never_leaves_a_partial_file(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        save_state(path, BridgeState(topup_peak="x"))
        with mock.patch("json.dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                save_state(path, BridgeState(topup_peak="y"))
        self.assertEqual(load_state(path).topup_peak, "x")


class ReviewThreeFindings(unittest.TestCase):
    def test_a_fractional_target_is_reached_not_missed_by_a_decimal(self):
        # need 3.84 kWh -> 39.2%: written as 39, reported as 39, and that must count as there
        pol, plan = Policy(**LIVE), RatePlan()
        ext = ExternalSignals(peak_need_kwh=3.84)
        self.assertEqual(topup_target_pct(pol, ext)[0], 39.0)
        d = decide(DAY.replace(hour=16, minute=20), telem(25), plan, pol, ext, BridgeState())
        self.assertEqual((d.mode, d.state.topup_target_pct, d.config["ForceGridCHG_SOC"]),
                         ("PREPEAK_TOPUP", 39.0, 390))
        d2 = decide(DAY.replace(hour=16, minute=25), telem(39), plan, pol, ext, d.state)
        self.assertEqual((d2.mode, bool(d2.state.topup_done_peak)), ("OFFPEAK_SOLAR", True))

    def test_forecast_sizing_outranks_the_all_or_nothing_toggle(self):
        pol = Policy(**dict(LIVE, prepeak_topup_enabled=True))
        self.assertEqual(topup_target_pct(pol, ExternalSignals(peak_need_kwh=MILD))[0], 40.0)
        self.assertIsNone(topup_target_pct(pol, ExternalSignals())[0])

    def test_a_negative_or_absurd_need_cannot_push_the_target_outside_its_bounds(self):
        pol = Policy(**LIVE)
        self.assertEqual(topup_target_pct(pol, ExternalSignals(peak_need_kwh=-5.0))[0], 20.0)
        self.assertEqual(topup_target_pct(pol, ExternalSignals(peak_need_kwh=1e9))[0], 95.0)
        self.assertEqual(topup_target_pct(pol, ExternalSignals(topup_override_pct=250.0))[0], 100.0)

    def test_latched_charge_ends_at_the_stop_lead_whatever_the_soc(self):
        pol, plan = Policy(**LIVE), RatePlan()
        ext = ExternalSignals(peak_need_kwh=HOT)
        st = BridgeState(topup_peak=DAY.replace(hour=17).isoformat(), topup_target_pct=95.0)
        before = DAY.replace(hour=17) - dt.timedelta(seconds=TOPUP_STOP_LEAD_S + 1)
        at = DAY.replace(hour=17) - dt.timedelta(seconds=TOPUP_STOP_LEAD_S)
        self.assertEqual(decide(before, telem(50), plan, pol, ext, st).mode, "PREPEAK_TOPUP")
        d = decide(at, telem(50), plan, pol, ext, st)
        self.assertEqual((d.mode, d.config["ForceGridCHG_SOC"]), ("OFFPEAK_SOLAR", 100))

    def test_a_done_latch_for_an_earlier_peak_does_not_block_the_next_one(self):
        pol, plan = Policy(**LIVE), RatePlan()
        st = BridgeState(topup_done_peak=DAY.replace(hour=17).isoformat())
        d = decide(DAY.replace(day=5, hour=16), telem(40), plan, pol,
                   ExternalSignals(peak_need_kwh=HOT), st)
        self.assertEqual(d.mode, "PREPEAK_TOPUP")

    def test_a_state_file_with_a_latch_but_no_target_ends_the_charge_cleanly(self):
        pol, plan = Policy(**LIVE), RatePlan()
        for bad in (None, "ninety"):
            st = BridgeState(topup_peak=DAY.replace(hour=17).isoformat(), topup_target_pct=bad)
            d = decide(DAY.replace(hour=15), telem(50), plan, pol, ExternalSignals(peak_need_kwh=HOT), st)
            self.assertEqual(d.mode, "OFFPEAK_SOLAR")


class ExperimentOverride(unittest.TestCase):
    READY = DAY.replace(hour=12, minute=45)

    def test_an_override_charge_ends_shortly_after_its_ready_time_even_if_not_there(self):
        # 3 kW cannot reach 99% by 12:45: the charge must not still be on at 13:05
        out, _ = run_day(Policy(**LIVE), 30, 3.0, start=(8, 0), override=(99.0, self.READY))
        for now, mode, _, cfg in out:
            if now >= DAY.replace(hour=13, minute=5):
                self.assertNotEqual(mode, "PREPEAK_TOPUP", f"{now:%H:%M}")
                self.assertLessEqual(cfg["ForceGridCHG_SOC"], 150)
        self.assertEqual(len([x for x in transitions(out) if x[1] == "PREPEAK_TOPUP"]), 1)

    def test_an_override_armed_after_its_ready_time_falls_back_to_the_forecast(self):
        ext = ExternalSignals(peak_need_kwh=MILD, topup_override_pct=99.0, topup_ready_by=self.READY)
        self.assertEqual(topup_target_pct(Policy(**LIVE), ext, DAY.replace(hour=14))[0], 40.0)
        self.assertEqual(topup_target_pct(Policy(**LIVE), ext, DAY.replace(hour=11))[0], 99.0)

    def test_override_fills_early_and_past_the_everyday_ceiling(self):
        out, _ = run_day(Policy(**LIVE), 30, 6.0, start=(8, 0), override=(99.0, self.READY))
        by_ready = [soc for now, _, soc, _ in out if now == self.READY][0]
        self.assertGreaterEqual(by_ready, 98.0)
        top = [c for _, m, _, c in out if m == "PREPEAK_TOPUP"][0]
        self.assertEqual(top["ForceGridStopCHG_SOC"], 990)
        self.assertEqual(len([x for x in transitions(out) if x[1] == "PREPEAK_TOPUP"]), 1)

    def test_override_works_with_every_other_topup_switch_off(self):
        pol = Policy(**dict(LIVE, topup_to_peak_need=False))
        out, _ = run_day(pol, 30, 6.0, need=None, start=(8, 0), override=(99.0, self.READY))
        self.assertIn("PREPEAK_TOPUP", [m for _, m, _, _ in out])

    def test_override_file_applies_only_on_its_own_date(self):
        path = os.path.join(tempfile.mkdtemp(), "o.json")
        json.dump({"date": "2026-10-04", "target_pct": 99, "ready_by": "12:45", "why": "t"}, open(path, "w"))
        got = controller.load_topup_override(DAY.replace(hour=9), path)
        self.assertEqual(got[:2], (99.0, self.READY))
        self.assertIsNone(controller.load_topup_override(DAY.replace(day=5, hour=9), path))
        self.assertIsNone(controller.load_topup_override(DAY, os.path.join(tempfile.mkdtemp(), "none")))

    def test_a_bad_override_file_is_ignored(self):
        path = os.path.join(tempfile.mkdtemp(), "o.json")
        for body in ("{", '[1]', '{"date": "2026-10-04"}',
                     '{"date": "2026-10-04", "target_pct": 150}',
                     '{"date": "2026-10-04", "target_pct": 5}',
                     '{"date": "2026-10-04", "target_pct": 99, "ready_by": "noon"}'):
            open(path, "w").write(body)
            with mock.patch("builtins.print"):
                self.assertIsNone(controller.load_topup_override(DAY.replace(hour=9), path), body)


class NothingLeftBehind(unittest.TestCase):
    def test_offpeak_always_writes_the_rescue_window(self):
        pol = Policy(**LIVE)
        d = decide(DAY.replace(hour=9), telem(60), RatePlan(), pol, ExternalSignals())
        self.assertEqual(d.mode, "OFFPEAK_SOLAR")
        self.assertEqual(d.config["ACDCForceCHGEN"], 0)
        self.assertEqual(d.config["ForceGridCHG_SOC"], 100)
        self.assertEqual(d.config["ForceGridStopCHG_SOC"], 130)

    def test_the_tick_after_a_topup_undoes_every_field_it_set(self):
        out, _ = run_day(Policy(**LIVE), 60, 6.5)
        top = [c for _, m, _, c in out if m == "PREPEAK_TOPUP"][0]
        after = [c for (_, m, _, c), (_, prev, _, _) in zip(out[1:], out) if prev == "PREPEAK_TOPUP"
                 and m != "PREPEAK_TOPUP"][0]
        for k in top:
            if k != "LowBatterySoc":
                self.assertIn(k, after, f"{k} set by the top-up is not written back")
                self.assertNotEqual(after[k], top[k])
        self.assertLess(after["ForceGridCHG_SOC"], 200)

    def test_peak_config_with_assist_and_bump_at_zero(self):
        pol = Policy(**LIVE)
        for ext in (ExternalSignals(), ExternalSignals(hvac_running=True, solar_forecast_kwh_today=2.0)):
            c = decide(DAY.replace(hour=18), telem(50), RatePlan(), pol, ext).config
            self.assertEqual((c["ACDCForceCHGEN"], c["ForceGridCHG_SOC"], c["ForceGridStopCHG_SOC"],
                              c["OnGridLoadStopDSGSOC"], c["ACDCStopCHGSOC"]), (0, 100, 130, 200, 200))


def _wx_db(rows, hvac=()):
    """rows = [(ts, ok, today_tmax_f)]; hvac = [(ts, cool_on)]."""
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    battery.init_db(path).close()
    w = weather.init_db(path)
    for ts, ok, tmax in rows:
        w.execute("INSERT INTO weather (ts, ok, today_tmax_f, tomorrow_radiation_mj) VALUES (?,?,?,?)",
                  (ts, ok, tmax, 20.0))
    w.commit(); w.close()
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS hvac (ts INTEGER PRIMARY KEY, ok INTEGER, "
                "cool_on INTEGER, heat_on INTEGER, fan_on INTEGER)")
    for ts, cool in hvac:
        con.execute("INSERT INTO hvac (ts, ok, cool_on, heat_on, fan_on) VALUES (?,1,?,0,0)", (ts, cool))
    con.commit()
    return con


class FreshSignals(unittest.TestCase):
    NOW = dt.datetime(2026, 10, 4, 13, 0)

    def _tmax(self, rows):
        return signals.build_signals(_wx_db(rows), self.NOW).tmax_f_today

    def test_a_fresh_row_from_today_is_used(self):
        self.assertEqual(self._tmax([(self.NOW.timestamp() - 600, 1, 101.6)]), 101.6)

    def test_a_row_from_five_days_ago_is_not_today(self):
        old = self.NOW.timestamp() - 5 * 86400
        newer_failures = [(self.NOW.timestamp() - k * 900, 0, None) for k in (1, 2, 3)]
        self.assertIsNone(self._tmax([(old, 1, 102.0)] + newer_failures))

    def test_this_mornings_row_is_too_old_by_the_afternoon(self):
        self.assertIsNone(self._tmax([(self.NOW.timestamp() - 4 * 3600, 1, 102.0)]))

    def test_yesterday_evenings_row_is_not_today_just_after_midnight(self):
        now = dt.datetime(2026, 10, 5, 0, 10)
        con = _wx_db([(dt.datetime(2026, 10, 4, 23, 55).timestamp(), 1, 102.0)])
        self.assertIsNone(signals.build_signals(con, now).tmax_f_today)

    def test_a_dead_thermostat_collector_is_not_running_hvac(self):
        con = _wx_db([(self.NOW.timestamp() - 600, 1, 80.0)],
                     hvac=[(self.NOW.timestamp() - 3 * 3600, 1)])
        self.assertFalse(signals.build_signals(con, self.NOW).hvac_running)
        con = _wx_db([(self.NOW.timestamp() - 600, 1, 80.0)],
                     hvac=[(self.NOW.timestamp() - 200, 1)])
        self.assertTrue(signals.build_signals(con, self.NOW).hvac_running)


class FollowerStandsDown(unittest.TestCase):
    class T:
        name = "t"
        def is_peak(self, now):
            return 17 <= now.hour < 20

    def _fw(self):
        fw = follow.Follower(self.T(), 20.0, 20.0)
        fw.seed([(DAY.replace(hour=14).timestamp() - 60 * k, 600.0, 0.0) for k in range(1, 7)])
        return fw

    def test_without_a_hold_it_would_create_a_slot(self):
        a = self._fw().observe(DAY.replace(hour=14), 600.0, 0.0, 90.0, 0.0)
        self.assertEqual(a.kind, "create")

    def test_a_hold_stops_a_create(self):
        a = self._fw().observe(DAY.replace(hour=14), 600.0, 0.0, 90.0, 0.0, hold="top-up")
        self.assertFalse(a.is_write)
        self.assertIn("top-up", a.reason)

    def test_a_hold_deletes_a_slot_it_is_holding(self):
        fw = self._fw()
        a = fw.observe(DAY.replace(hour=14), 600.0, 0.0, 90.0, 0.0)
        fw.note_write(a._replace(timer_id=7), ok=True)
        b = fw.observe(DAY.replace(hour=14, minute=1), 600.0, 0.0, 90.0, 0.0, hold="top-up")
        self.assertEqual((b.kind, b.timer_id), ("delete", 7))

    def test_hold_reason_by_mode(self):
        pol, plan = Policy(**LIVE), RatePlan()
        hot, none = ExternalSignals(peak_need_kwh=HOT), ExternalSignals()
        top = decide(DAY.replace(hour=16), telem(40), plan, pol, hot, BridgeState())
        self.assertIn("PREPEAK_TOPUP", controller.follow_hold_reason(top, pol, hot))
        plain = decide(DAY.replace(hour=10), telem(60), plan, pol, none, BridgeState())
        self.assertIsNone(controller.follow_hold_reason(plain, pol, none))
        done = decide(DAY.replace(hour=16, minute=5), telem(95), plan, pol, hot, top.state)
        self.assertEqual(done.mode, "OFFPEAK_SOLAR")
        self.assertIn("finished", controller.follow_hold_reason(done, pol, hot))
        ev = ExternalSignals(ev_charging_w=7200.0)
        evd = decide(DAY.replace(hour=23), telem(60), plan, pol, ev, BridgeState())
        self.assertIn("EV", controller.follow_hold_reason(evd, pol, ev))

    def test_before_the_first_strategy_tick_the_follower_is_held(self):
        import importlib
        fresh = importlib.reload(controller)
        _isolate.apply()            # the reload put the real data paths back
        self.assertTrue(fresh._follow_hold)


class UnitFake:
    """A unit that keeps its config, so config_delta is exercised for real."""
    def __init__(self, cfg):
        self.cfg, self.applied = dict(cfg), []

    def get_config(self):
        return dict(self.cfg)

    def apply_config(self, delta):
        self.applied.append(dict(delta))
        self.cfg.update(delta)


REST = {"ACDCForceCHGEN": 0, "ForceGridCHG_SOC": 100, "ForceGridStopCHG_SOC": 130,
        "ACDCStopCHGSOC": 200, "OnGridLoadDSGSOC": 1000, "OnGridLoadStopDSGSOC": 200,
        "LowBatterySoc": 200, "DumpEnergy_En": 0, "Meter_En": 0}


class RealTickWiring(unittest.TestCase):
    """The latch, the follower hold and the override, through controller.tick itself."""

    def setUp(self):
        controller._last_applied.clear()
        self.addCleanup(controller._last_applied.clear)
        self.soc = 40.0
        self.now = DAY.replace(hour=15)
        self.override = None
        outer = self

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return outer.now
        for obj, name, val in (
                (controller, "read_telemetry", lambda con, client: (telem(outer.soc), "test")),
                (controller, "log_shadow_modes", mock.Mock()),
                (controller, "load_topup_override", lambda now: outer.override),
                (controller._signals, "build_signals", lambda con, now: ExternalSignals()),
                (controller.lp_live, "lp_decide", mock.Mock(return_value=(None, "", None))),
                (controller._dt, "datetime", Clock),
                # tick() rewrites these module globals; patching them puts back the values
                # they had before this test, so tick() leaves nothing behind for later tests.
                (controller, "_follow_hold", controller._follow_hold),
                (controller, "_export_block", controller._export_block),
                (controller, "_live_floor", dict(controller._live_floor))):
            p = mock.patch.object(obj, name, val); p.start(); self.addCleanup(p.stop)
        p = mock.patch("builtins.print"); p.start(); self.addCleanup(p.stop)
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.tariff = mock.Mock()
        self.tariff.to_rateplan = lambda now: RatePlan()
        self.unit = UnitFake(REST)
        self.pol = Policy(**LIVE)

    def _tick(self, state, need=HOT):
        return controller.tick(self.con, self.tariff, self.pol, state, self.unit, True, "rule",
                               "off", peak_need_kwh=need)

    def test_start_and_stop_are_one_write_each_and_the_latch_comes_back(self):
        st = self._tick(BridgeState())
        self.assertTrue(st.topup_peak)                                   # the latch is RETURNED
        self.assertEqual(self.unit.applied, [{"ACDCForceCHGEN": 1, "ForceGridCHG_SOC": 950,
                                              "ForceGridStopCHG_SOC": 950}])
        self.assertIn("PREPEAK_TOPUP", controller._follow_hold)
        self.now, self.soc = self.now + dt.timedelta(minutes=5), 60.0
        st = self._tick(st)
        self.assertEqual(len(self.unit.applied), 1)                      # mid-charge: no write
        self.now, self.soc = self.now + dt.timedelta(minutes=5), 95.0
        st = self._tick(st)
        self.assertEqual(self.unit.applied[1], {"ACDCForceCHGEN": 0, "ForceGridCHG_SOC": 100,
                                                "ForceGridStopCHG_SOC": 130})
        self.assertTrue(st.topup_done_peak)
        self.assertIn("finished", controller._follow_hold)
        self.now, self.soc = self.now + dt.timedelta(minutes=5), 85.0
        st = self._tick(st)
        self.assertEqual(len(self.unit.applied), 2)                      # done: no second charge

    def test_without_a_forecast_nothing_is_written(self):
        st = self._tick(BridgeState(), need=None)
        self.assertEqual((self.unit.applied, st.topup_peak), ([], None))
        self.assertIsNone(controller._follow_hold)

    def test_the_override_gets_past_the_everyday_ceiling_guard(self):
        self.override = (99.0, DAY.replace(hour=12, minute=45), "test")
        self.now = DAY.replace(hour=11)
        self._tick(BridgeState(), need=None)
        self.assertEqual(self.unit.applied, [{"ACDCForceCHGEN": 1, "ForceGridCHG_SOC": 990,
                                              "ForceGridStopCHG_SOC": 990}])

    def test_after_todays_peak_the_override_is_not_applied_to_tomorrows(self):
        self.override = (99.0, DAY.replace(hour=12, minute=45), "test")
        self.now, self.soc = DAY.replace(hour=21, minute=1), 25.0
        st = self._tick(BridgeState(), need=HOT)
        self.assertEqual((self.unit.applied, st.topup_peak), ([], None))

    def test_a_signals_failure_does_not_stop_the_peak_write(self):
        self.now = DAY.replace(hour=17)
        self.unit.cfg["OnGridLoadStopDSGSOC"] = 300
        with mock.patch.object(controller._signals, "build_signals", side_effect=RuntimeError("db")):
            self._tick(BridgeState())
        self.assertEqual(self.unit.applied, [{"OnGridLoadStopDSGSOC": 200}])

    def test_follow_tick_hands_the_hold_to_the_follower(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE samples (ts, ok, soc_pct, grid_w, solar_w, load_w, batt_w)")
        con.execute("INSERT INTO samples VALUES (?, 1, 90, 0, 0, 600, 0)", (time.time(),))
        fw = mock.Mock()
        fw.ticks_seen = 1
        fw.observe.return_value = follow._none("x")
        with mock.patch.object(controller, "_follow_hold", "held for a test"), \
                mock.patch.object(controller, "apply_slot_action"):
            controller.follow_tick(con, fw, None, mock.Mock(), True, 3.0)
        self.assertEqual(fw.observe.call_args.kwargs["hold"], "held for a test")


class MissingSoc(unittest.TestCase):
    def test_a_logged_row_without_soc_is_not_zero_percent(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE s (ts, soc_pct, grid_w, solar_w, load_w, batt_w)")
        con.execute("INSERT INTO s VALUES (1, NULL, NULL, NULL, NULL, NULL)")
        with self.assertRaises(ValueError):
            sample_to_telemetry(con.execute("SELECT * FROM s").fetchone())

    def test_the_logger_stores_a_reply_without_soc_as_a_miss(self):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        db = battery.init_db(path)

        class LC:
            last_attempts = 1
            def read_status(self):
                return {"Cmd": 100, "Ret": 1}
        self.assertFalse(battery.log_once(LC(), db))
        self.assertEqual(db.execute("SELECT ok, soc_pct FROM samples").fetchall(), [(0, None)])


class RateLimitFile(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "rl.json")

    def test_an_empty_file_does_not_block_writes(self):
        open(self.path, "w").close()
        ratelimit.check_and_record("battery_set_config", 60, self.path)     # must not raise
        self.assertIn("battery_set_config", json.load(open(self.path)))

    def test_garbage_does_not_block_writes(self):
        open(self.path, "w").write('{"battery_set_config": 17')
        ratelimit.check_and_record("battery_set_config", 60, self.path)
        open(self.path, "w").write('[1, 2]')
        ratelimit.check_and_record("battery_set_config", 60, self.path)

    def test_a_stamp_from_a_clock_that_was_ahead_does_not_block(self):
        json.dump({"battery_set_config": time.time() + 86400}, open(self.path, "w"))
        ratelimit.check_and_record("battery_set_config", 60, self.path)

    def test_a_disk_that_cannot_be_written_does_not_block_the_write(self):
        with mock.patch.object(ratelimit, "_save", side_effect=PermissionError("read-only")), \
                mock.patch("builtins.print"):
            ratelimit.check_and_record("battery_set_config", 60, self.path)   # must not raise

    def test_the_limit_itself_still_holds(self):
        ratelimit.check_and_record("battery_set_config", 60, self.path)
        with self.assertRaises(ratelimit.RateLimitExceeded):
            ratelimit.check_and_record("battery_set_config", 60, self.path)


if __name__ == "__main__":
    unittest.main()
