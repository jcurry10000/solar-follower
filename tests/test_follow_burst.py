"""The burst options of the off-peak load follower, the second (shadow) follower that tries
them, the reserve refresh at the end of a peak window, and the judge tool.

What must hold, in order of how much damage a failure would do:
  1. The shadow follower can never reach the unit or disturb the live follower's slots.
  2. With the options off, every decision is what it was before they were written.
  3. With them on, the gate, the floor, prepos priority, the peak stand-down, the slot
     expiry and the daily write ceiling are the same code paths with the same results.
"""
import contextlib
import datetime as _dt
import hashlib
import io
import json
import os, random, re, sqlite3, sys, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller, follow, follow_shadow
from solar_follower.adaptive.follow import Follower
from solar_follower.common import db as _db
from solar_follower.logger import battery
import follow_shadow_judge as judge


# The digests below hash slot start and end times, which a naive datetime turns into POSIX
# seconds through the machine's local time zone, and the follower's daily write counter resets
# at local midnight. Pinning the zone to UTC for this module makes every result the same on
# every machine.
_SAVED_TZ = os.environ.get("TZ")


def setUpModule():
    os.environ["TZ"] = "UTC"
    time.tzset()


def tearDownModule():
    if _SAVED_TZ is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _SAVED_TZ
    time.tzset()


CAPACITY = 20.0
RESERVE_FLOOR = 20.0
PEAK_RESERVE = 3.0          # 15 SoC points of 20.0 kWh, so the gate sits at 40%


class FakeTariff:
    """A tariff with a peak window from 17:00 to 20:00."""
    name = "fake"

    def is_peak(self, now):
        return 17 <= now.hour < 20


class NeverPeak:
    name = "never-peak"

    def is_peak(self, now):
        return False


class Step:
    def __init__(self, ts, dt_h, load_kw, solar_kw):
        self.ts, self.dt_h, self.load_kw, self.solar_kw = ts, dt_h, load_kw, solar_kw


class Harness:
    """Drives a Follower at a chosen sample spacing and tells it each write succeeded."""

    def __init__(self, burst, start=_dt.datetime(2026, 9, 21, 22, 0, 0), step_s=15,
                 soc=80.0, max_writes=follow.MAX_WRITES_PER_DAY, tariff=None):
        self.now, self.step_s, self.soc = start, step_s, soc
        self.fw = Follower(tariff or FakeTariff(), RESERVE_FLOOR, CAPACITY,
                           max_writes=max_writes, burst=burst)
        self.actions = []           # (now, Action) for every write

    def run(self, seconds, load_w, solar_w=0.0, soc_pct=None, reserve=PEAK_RESERVE,
            prepos_busy=False, hold=None):
        out = []
        for _ in range(int(seconds // self.step_s)):
            lw = load_w(self.now) if callable(load_w) else load_w
            a = self.fw.observe(self.now, lw, solar_w,
                                self.soc if soc_pct is None else soc_pct, reserve,
                                prepos_busy=prepos_busy, hold=hold)
            if a.is_write:
                if a.kind == "create":
                    a = a._replace(timer_id=str(a.start_ts))
                self.fw.note_write(a, ok=True)
                out.append((self.now, a))
                self.actions.append((self.now, a))
            self.now += _dt.timedelta(seconds=self.step_s)
        return out


def _writes_after(h, t0):
    return [(t, a) for t, a in h.actions if t >= t0]


class BurstSizing(unittest.TestCase):
    def _step_up(self, burst):
        h = Harness(burst)                               # 15 s between samples
        h.run(15, 300.0)                                 # the create, at the first sample
        t_create = h.actions[0][0]
        h.run(180, 1500.0)                               # the load steps to 1500 W and stays
        return h, t_create

    def test_a_step_up_resizes_within_one_decision_of_the_third_high_sample(self):
        h, t_create = self._step_up(burst=True)
        mods = [(t, a) for t, a in h.actions if a.kind == "modify"]
        self.assertTrue(mods, "no resize at all")
        t, a = mods[0]
        since = (t - t_create).total_seconds()
        # The step is at second 15. The third 1500 W sample is at second 45, and that is the
        # first decision at which the lowest of the newest three is 1500 W: the write is
        # there, 45 s after the create, which is under the old 60 s gap.
        self.assertEqual(since, 45)
        self.assertEqual(a.watts, int(round(1500 * follow.SIZE_MARGIN)))
        self.assertIn("burst: lowest of the newest 3", a.reason)

    def test_an_upward_burst_write_waits_for_32_s_since_the_last_write_but_not_for_60(self):
        for ago, burst_now, expect in ((20, True, "none"), (31, True, "none"),
                                       (32, True, "modify"), (45, True, "modify"),
                                       (45, False, "none"), (60, False, "modify")):
            fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=True)
            fw._slot = {"timer_id": "t", "watts": 285, "end_ts": 10_000.0,
                        "last_write_ts": 5000.0 - ago}
            fw._burst_now = burst_now
            a = fw._maybe_resize(5000.0, 1425, "why", house=True)
            self.assertEqual(a.kind, expect, (ago, burst_now))
            if expect == "none":
                self.assertIn("last write was", a.reason)

    def test_without_the_options_the_same_step_waits_for_the_60_s_gap(self):
        h, t_create = self._step_up(burst=False)
        mods = [(t, a) for t, a in h.actions if a.kind == "modify"]
        self.assertTrue(mods)
        for t, a in mods:
            self.assertGreaterEqual((t - t_create).total_seconds(), follow.MIN_WRITE_GAP_S)

    def test_the_gap_is_32_s_and_is_the_device_floor_plus_two_seconds(self):
        from solar_follower.drivers.pomcube import protocol as local
        self.assertEqual(follow.BURST_WRITE_GAP_S, local.SET_TIMER_MIN_INTERVAL_S + 2)

    def test_a_500_1950_w_square_wave_never_leaves_the_slot_above_600_w(self):
        h = Harness(True)
        for k in range(120):                             # 30 minutes, one phase per sample
            load = 500.0 if k % 2 == 0 else 1950.0
            for t, a in h.run(15, load):
                if a.watts is not None:
                    self.assertLessEqual(a.watts, 600, (t, a.reason))
            if h.fw.slot:
                self.assertLessEqual(h.fw.slot["watts"], 600, k)
        self.assertIsNotNone(h.fw.slot)

    def test_a_single_spike_does_not_make_a_burst(self):
        h = Harness(True)
        h.run(300, 500.0)
        n = len(h.actions)
        h.run(15, 3000.0)                                # one sample only
        h.run(60, 500.0)
        self.assertEqual([a.watts for _, a in h.actions[n:]
                          if a.kind == "modify" and a.watts > 700], [])

    def test_a_shrink_is_still_never_made_to_wait(self):
        for burst in (False, True):
            h = Harness(burst, step_s=5)
            h.run(5, 1500.0)
            t_create = h.actions[0][0]
            h.run(20, 300.0)                             # the load falls away at second 5
            mods = [(t, a) for t, a in h.actions if a.kind == "modify"]
            self.assertTrue(mods, burst)
            self.assertLess((mods[0][0] - t_create).total_seconds(),
                            follow.BURST_WRITE_GAP_S, burst)
            self.assertLess(mods[0][1].watts, 400, burst)

    def test_the_deadband_is_250_w_off_and_100_w_on(self):
        self.assertEqual(follow.RESIZE_DEADBAND_W, 250.0)
        self.assertEqual(follow.BURST_RESIZE_DEADBAND_W, 100.0)
        for burst, moves, expect in ((False, 150, "none"), (True, 150, "modify"),
                                     (False, 90, "none"), (True, 90, "none"),
                                     (False, 300, "modify"), (True, 300, "modify")):
            fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=burst)
            fw._slot = {"timer_id": "t", "watts": 500, "end_ts": 10_000.0,
                        "last_write_ts": 0.0}
            a = fw._maybe_resize(5000.0, 500 + moves, "why", house=True)
            self.assertEqual(a.kind, expect, (burst, moves))

    def test_the_export_branch_keeps_the_250_w_deadband_and_60_s_gap(self):
        fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=True)
        fw._slot = {"timer_id": "t", "watts": 2000, "end_ts": 10_000.0, "last_write_ts": 0.0}
        self.assertEqual(fw._maybe_resize(5000.0, 2150, "why", end_s=420).kind, "none")
        fw._burst_now = True
        fw._slot["last_write_ts"] = 4950.0           # 50 s ago: past 32 s, short of 60 s
        self.assertEqual(fw._maybe_resize(5000.0, 2400, "why", end_s=420).kind, "none")

    def test_the_window_is_45_s_with_the_options_and_90_s_without(self):
        for burst, window in ((False, 90), (True, 45)):
            fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=burst)
            now = _dt.datetime(2026, 9, 21, 22, 0, 0)
            for k in range(20):
                fw.observe(now + _dt.timedelta(seconds=15 * k), 500.0, 0.0, 80.0, 3.0)
            span = fw._hist[-1][0] - fw._hist[0][0]
            self.assertEqual(span, window, burst)

    def test_every_write_ends_900_s_after_it_starts(self):
        h = Harness(True, step_s=5)
        loads = [300.0] * 12 + [1500.0] * 60 + [200.0] * 60 + [900.0] * 400
        it = iter(loads)
        h.run(len(loads) * 5, lambda now: next(it))
        self.assertGreater(len(h.actions), 4)
        for t, a in h.actions:
            if a.kind != "delete":
                self.assertEqual(a.start_ts, int(t.timestamp()))
                self.assertEqual(a.end_ts, a.start_ts + follow.SLOT_MAX_S)
        self.assertEqual(follow.SLOT_MAX_S, 900)

    def test_the_daily_ceiling_still_stops_every_write_but_a_delete(self):
        self.assertEqual(follow.MAX_WRITES_PER_DAY, 200)
        h = Harness(True, step_s=5, max_writes=4)
        for k in range(40):                              # a new level every 60 s
            h.run(60, 300.0 + 900.0 * (k % 2))
        writes = [a for _, a in h.actions if a.kind in ("create", "modify")]
        self.assertEqual(len(writes), 4)
        self.assertEqual(h.fw.writes_used, 4)
        # ...and a delete still goes through at the ceiling.
        a = h.fw.observe(h.now, 600.0, 0.0, 10.0, PEAK_RESERVE)
        self.assertEqual(a.kind, "delete")


class SameGuardsWithTheOptionsOn(unittest.TestCase):
    """The stand-down branches come before the sizing, so the options cannot reach them.
    Each case holds a slot, applies one condition, and compares both followers."""

    def _both(self, **cond):
        out = []
        for burst in (False, True):
            h = Harness(burst, start=_dt.datetime(2026, 9, 21, 22, 0, 0))
            h.run(120, 600.0)
            self.assertIsNotNone(h.fw.slot)
            a = h.fw.observe(h.now, cond.pop("load", 600.0) if "load" in cond else 600.0,
                             0.0, cond.get("soc", 80.0), cond.get("reserve", PEAK_RESERVE),
                             prepos_busy=cond.get("prepos_busy", False),
                             hold=cond.get("hold"), live_floor_pct=cond.get("floor"))
            out.append(a)
        return out

    def test_the_energy_gate_is_the_same(self):
        for soc in (39.0, 30.0, 20.0):
            off, on = self._both(soc=soc)
            self.assertEqual((off.kind, off.reason), (on.kind, on.reason), soc)
            self.assertEqual(on.kind, "delete")
            self.assertIn("floor", on.reason)

    def test_the_stacked_floor_arithmetic_is_the_same(self):
        for burst in (False, True):
            fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=burst)
            fw.observe(_dt.datetime(2026, 9, 21, 22, 0), 600.0, 0.0, 80.0, 3.0,
                       live_floor_pct=30.0)
            self.assertAlmostEqual(fw._last_stacked_pct, 30.0 + 5.0 + 100 * 3.0 / CAPACITY)

    def test_the_human_gated_floor_is_the_same(self):
        off, on = self._both(soc=36.0, floor=30.0, reserve=0.0)   # 30 + 5 = 35 < 36 : spends
        self.assertEqual(off.kind, on.kind)
        off, on = self._both(soc=34.0, floor=30.0, reserve=0.0)   # below 35: stands down
        self.assertEqual((off.kind, off.reason), (on.kind, on.reason))
        self.assertEqual(on.kind, "delete")

    def test_prepos_priority_is_the_same(self):
        off, on = self._both(prepos_busy=True)
        self.assertEqual((off.kind, off.reason), (on.kind, on.reason))
        self.assertEqual(on.kind, "delete")
        self.assertIn("pre-positioning", on.reason)

    def test_a_hold_is_the_same(self):
        off, on = self._both(hold="the EV is charging")
        self.assertEqual((off.kind, off.reason), (on.kind, on.reason))
        self.assertEqual(on.kind, "delete")

    def test_the_peak_stand_down_is_the_same(self):
        for burst in (False, True):
            h = Harness(burst, start=_dt.datetime(2026, 9, 21, 19, 0, 0),
                        tariff=FakeTariff())
            a = h.fw.observe(h.now, 1500.0, 0.0, 80.0, 3.0)
            self.assertEqual(a.kind, "none", burst)
            self.assertIn("inside the peak window", a.reason)


def _digest(follower_cls, **kw):
    """A hash of every decision over a fixed pseudo-random sequence that holds steps, a
    square wave, sun, a falling pack and a peak window."""
    rng = random.Random(20261101)
    fw = follower_cls(FakeTariff(), RESERVE_FLOOR, CAPACITY, **kw)
    now = _dt.datetime(2026, 10, 3, 14, 0, 0)
    soc, base, h = 95.0, 400.0, hashlib.sha256()
    for k in range(5000):
        if k % 37 == 0:
            base = rng.choice([150.0, 300.0, 600.0, 900.0, 2000.0, 3500.0])
        load = max(0.0, base + rng.gauss(0, 60) + (900.0 if k % 211 < 6 else 0.0))
        sun = max(0.0, 900.0 * (1 - abs(now.hour - 13) / 5.0)) if 8 <= now.hour <= 17 else 0.0
        soc = max(5.0, min(100.0, soc - 0.01 + (0.02 if sun > 300 else 0.0)))
        reserve = 2.0 + (k // 900) % 4
        a = fw.observe(now, load, min(sun, load), soc, reserve, live_floor_pct=30.0,
                       reserve_ts=now.timestamp() - 400)
        if a.is_write:
            if a.kind == "create":
                a = a._replace(timer_id=str(a.start_ts))
            fw.note_write(a, ok=True)
        h.update(repr((a.kind, a.watts, a.timer_id, a.start_ts, a.end_ts, a.reason)).encode())
        now += _dt.timedelta(seconds=15)
    return h.hexdigest(), fw.writes_used


def _night_digest(**kw):
    """The same kind of hash, over a night (no sun) of steps and noise, for a follower with
    the burst options on. Used to show that the daylight fix changed nothing at night."""
    rng = random.Random(77)
    fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, **kw)
    now, base, h = _dt.datetime(2026, 10, 3, 22, 0, 0), 400.0, hashlib.sha256()
    for k in range(4000):
        if k % 23 == 0:
            base = rng.choice([120.0, 300.0, 700.0, 1500.0, 2600.0, 4000.0])
        load = max(0.0, base + rng.gauss(0, 80) + (1200.0 if k % 131 < 3 else 0.0))
        a = fw.observe(now, load, 0.0, 85.0, 3.0, live_floor_pct=30.0)
        if a.is_write:
            if a.kind == "create":
                a = a._replace(timer_id=str(a.start_ts))
            fw.note_write(a, ok=True)
        h.update(repr((a.kind, a.watts, a.timer_id, a.start_ts, a.end_ts, a.reason)).encode())
        now += _dt.timedelta(seconds=15)
    return h.hexdigest(), fw.writes_used


# Computed once with src/solar_follower/adaptive/follow.py exactly as it was before
# any burst option existed, through the same _digest() sequence, with the time zone pinned to
# UTC by setUpModule().
GOLDEN_DIGEST = "6429d6114de51f04b2a456ada96fdf29406ad6cd16aec35d5b4b4f2f317a8597"
GOLDEN_WRITES = 116


NIGHT_BURST_DIGEST = "3333e93c089849fedcd4d2e4e3e2ad9cf111d6c0aa94f505600f6b270c3f0b84"      # computed with the follower as it was when the burst options were added (burst on, no sun)
NIGHT_BURST_WRITES = 201


class OffIsToday(unittest.TestCase):
    def test_a_follower_without_the_options_decides_exactly_as_it_did_before(self):
        digest, writes = _digest(Follower)
        self.assertEqual((digest, writes), (GOLDEN_DIGEST, GOLDEN_WRITES))

    def test_the_night_decisions_with_the_options_on_are_what_they_were_before_the_daylight_fix(self):
        self.assertEqual(_night_digest(burst=True), (NIGHT_BURST_DIGEST, NIGHT_BURST_WRITES))

    def test_burst_false_is_the_default_and_the_same_as_leaving_it_out(self):
        self.assertEqual(_digest(Follower), _digest(Follower, burst=False))

    def test_the_options_on_do_change_decisions(self):
        self.assertNotEqual(_digest(Follower)[0], _digest(Follower, burst=True)[0])

    def test_the_controller_flag_defaults_to_off(self):
        src = open(os.path.join(os.path.dirname(__file__), "..", "src", "solar_follower", "adaptive",
                                "controller.py")).read()
        self.assertRegex(src, r'"--follow-burst", choices=\["off", "shadow", "live"\], '
                              r'default="off"')
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["controller", "--help"]), \
                contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            controller.main()
        self.assertIn("--follow-burst {off,shadow,live}", buf.getvalue())


# ---- the reserve refresh at peak end -------------------------------------------------------
def _steps_for(day):
    """Forecast steps with a 17:00-20:00 peak of 1 kW net, hourly."""
    base = int(_dt.datetime.combine(day, _dt.time(0, 0)).timestamp())
    return [Step(base + 3600 * h, 1.0, 1.0, 0.0) for h in range(24)]


class ReserveAtPeakEnd(unittest.TestCase):
    DAY = _dt.date(2026, 10, 5)

    def _at(self, h, m=0, s=0):
        return _dt.datetime.combine(self.DAY, _dt.time(h, m, s))

    def test_the_first_pass_after_the_peak_refreshes_and_clears_the_guard(self):
        tariff = FakeTariff()
        rs = controller.ReserveState()
        rs.kwh, rs.ts = 0.4, self._at(19, 55).timestamp()    # the tail of the window
        steps = _steps_for(self.DAY + _dt.timedelta(days=1))
        fw = Follower(tariff, RESERVE_FLOOR, CAPACITY)
        fw.seed([(self._at(20, 0, 5).timestamp() - 15 * k, 600.0, 0.0) for k in range(1, 6)])
        with mock.patch.object(controller._forecast, "forecast_steps", return_value=steps):
            for when in (self._at(19, 30), self._at(19, 59, 50)):
                self.assertFalse(controller.refresh_reserve_at_peak_end(None, tariff, rs, when))
            a = fw.observe(self._at(20, 0, 5), 600.0, 0.0, 80.0, rs.kwh, reserve_ts=rs.ts)
            self.assertIn("reserve was computed before it did", a.reason)
            self.assertTrue(controller.refresh_reserve_at_peak_end(
                None, tariff, rs, self._at(20, 0, 5)))
        self.assertEqual(rs.ts, self._at(20, 0, 5).timestamp())
        self.assertAlmostEqual(rs.kwh, 3.0 * 1.0 * (1 + follow.RESERVE_MARGIN_FRAC))
        a = fw.observe(self._at(20, 0, 20), 600.0, 0.0, 80.0, rs.kwh, reserve_ts=rs.ts)
        self.assertEqual(a.kind, "create", a.reason)

    def test_it_runs_once_per_peak_end_and_not_at_a_start(self):
        tariff = FakeTariff()
        rs = controller.ReserveState()
        calls = []
        with mock.patch.object(controller._forecast, "forecast_steps",
                               side_effect=lambda *a, **k: calls.append(1) or _steps_for(self.DAY)):
            for when in (self._at(12), self._at(17, 0, 10), self._at(19, 59, 55),
                         self._at(20, 0, 5), self._at(20, 0, 20), self._at(20, 5)):
                controller.refresh_reserve_at_peak_end(None, tariff, rs, when)
        self.assertEqual(len(calls), 1)

    def test_a_start_inside_the_peak_ends_it_with_one_refresh_too(self):
        tariff, rs = FakeTariff(), controller.ReserveState()
        calls = []
        with mock.patch.object(controller._forecast, "forecast_steps",
                               side_effect=lambda *a, **k: calls.append(1) or _steps_for(self.DAY)):
            controller.refresh_reserve_at_peak_end(None, tariff, rs, self._at(18))
            controller.refresh_reserve_at_peak_end(None, tariff, rs, self._at(20, 0, 1))
        self.assertEqual(len(calls), 1)

    def test_a_forecast_failure_keeps_the_old_values_and_says_so(self):
        tariff = FakeTariff()
        rs = controller.ReserveState()
        rs.kwh, rs.why, rs.ts = 4.2, "old", 1234.0
        rs.peak_need, rs.peak_need_ts = 3.1, 1234.0
        buf = io.StringIO()
        with mock.patch.object(controller._forecast, "forecast_steps",
                               side_effect=RuntimeError("no weather")), \
                contextlib.redirect_stdout(buf):
            controller.refresh_reserve_at_peak_end(None, tariff, rs, self._at(19, 59))
            self.assertTrue(controller.refresh_reserve_at_peak_end(
                None, tariff, rs, self._at(20, 0, 5)))
        self.assertEqual((rs.kwh, rs.why, rs.ts, rs.peak_need, rs.peak_need_ts),
                         (4.2, "old", 1234.0, 3.1, 1234.0))
        self.assertIn("no weather -- holding 4.2 kWh", buf.getvalue())

    def test_the_slow_refresh_is_the_same_computation(self):
        tariff, rs = FakeTariff(), controller.ReserveState()
        with mock.patch.object(controller._forecast, "forecast_steps",
                               return_value=_steps_for(self.DAY)):
            self.assertTrue(controller.refresh_reserve(None, tariff, rs, 5000.0))
        self.assertEqual(rs.ts, 5000.0)
        self.assertEqual(rs.peak_need_ts, 5000.0)

    def test_the_post_peak_guard_itself_is_unchanged(self):
        self.assertEqual(follow.POST_PEAK_GUARD_S, 600)

    def test_the_loop_is_woken_at_the_end_of_a_peak_window(self):
        t = FakeTariff()
        self.assertEqual(controller.seconds_until_peak_ends(t, self._at(19, 59, 30), 300), 30)
        self.assertIsNone(controller.seconds_until_peak_ends(t, self._at(19, 30), 300))
        self.assertIsNone(controller.seconds_until_peak_ends(t, self._at(12), 300))


# ---- the shadow follower ---------------------------------------------------------------------
class ScriptedClient:
    """A device that counts every call. A shadow must never cause one."""

    def __init__(self):
        self.calls = []
        self.n = 0

    def create_slot(self, start_ts, end_ts, watts):
        self.n += 1
        self.calls.append(("create", watts))
        return True, f"tid-{self.n}"

    def modify_slot(self, timer_id, start_ts, end_ts, watts):
        self.calls.append(("modify", timer_id, watts))
        return True

    def delete_slot(self, timer_id):
        self.calls.append(("delete", timer_id))
        return True


class Db:
    def __init__(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        battery.init_db(self.path).close()
        self.con = sqlite3.connect(self.path)
        self.con.row_factory = sqlite3.Row
        self.t0 = int(time.time())

    def row(self, k, load, soc=80.0, solar=0.0, grid=0.0):
        vals = {c: 0.0 for c in battery.SAMPLE_COLS}
        vals.update({"soc_pct": soc, "load_w": load, "solar_w": solar, "batt_w": 0.0,
                     "grid_w": grid})
        cols = ", ".join(battery.SAMPLE_COLS)
        qs = ", ".join("?" * len(battery.SAMPLE_COLS))
        self.con.execute(f"INSERT OR REPLACE INTO samples (ts, ok, {cols}) VALUES (?, 1, {qs})",
                         [self.t0 + 15 * k] + [vals[c] for c in battery.SAMPLE_COLS])
        self.con.commit()


LOADS = [500.0] * 8 + [1900.0] * 10 + [450.0] * 8 + [1900.0, 500.0] * 6 + [900.0] * 12


def _drive_rows(case, sql):
    return case._con.execute(sql).fetchone()[0]


def _drive(shadow_on, state_dir, clock=None, break_shadow=False):
    """Run follow_tick over LOADS with a LIVE follower and a recording client."""
    controller._slot_state["dir"] = state_dir
    controller._follow_hold = None
    controller._export_block = None
    db, client = Db(), ScriptedClient()
    fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY)
    shadow = None
    if shadow_on:
        shadow = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY,
                                            clock=clock or (lambda: db.t0 + 1000.0))
        if break_shadow:
            shadow.fw.observe = mock.Mock(side_effect=RuntimeError("shadow bug"))
    for k, load in enumerate(LOADS):
        db.row(k, load)
        if clock is None and shadow is not None:
            now = db.t0 + 15 * k
            shadow._clock = lambda now=now: now
        controller.follow_tick(db.con, fw, None, client, True, PEAK_RESERVE,
                               reserve_ts=None, floor_pct=None, shadow=shadow)
    return db, client, fw, shadow


class ShadowNeverReachesTheUnit(unittest.TestCase):
    def setUp(self):
        self.d1, self.d2 = tempfile.mkdtemp(), tempfile.mkdtemp()
        # A sentinel: any use of the device rate limiter is recorded and checked.
        from solar_follower.common import ratelimit
        self.rl_calls = []
        for name in ("check_and_record", "_load", "_save"):
            p = mock.patch.object(ratelimit, name,
                                  side_effect=lambda *a, n=name, **k: self.rl_calls.append(n))
            p.start()
            self.addCleanup(p.stop)

    def test_the_live_follower_does_exactly_the_same_with_a_shadow_beside_it(self):
        _, c0, fw0, _ = _drive(False, self.d1)
        db, c1, fw1, sh = _drive(True, self.d2)
        self.assertGreater(len(c0.calls), 3)
        self.assertEqual(c0.calls, c1.calls, "the client saw something else")
        self.assertEqual(fw0.writes_used, fw1.writes_used)
        self.assertEqual(fw0.slot, fw1.slot)
        self.assertEqual(fw0.held_ids(), fw1.held_ids())
        self.assertEqual(self.rl_calls, [], "the device rate limiter was touched")
        self.assertGreater(sh.fw.writes_used, 0, "the shadow decided nothing")

    def test_the_live_write_counter_is_not_the_shadows(self):
        db, c, fw, sh = _drive(True, self.d1)
        self._con = db.con
        live_writes = sum(1 for x in c.calls if x[0] in ("create", "modify"))
        self.assertEqual(fw.writes_used, len(c.calls))
        self.assertIsNot(sh.fw, fw)
        self.assertGreaterEqual(live_writes, 1)
        # Each counter counts only its own follower's writes.
        n_shadow = _drive_rows(self, "SELECT COUNT(*) FROM follow_shadow_log WHERE kind != 'hb'")
        self.assertEqual(sh.fw.writes_used, n_shadow)

    def test_the_shadows_ids_never_reach_the_live_ledger_or_the_id_file(self):
        db, c, fw, sh = _drive(True, self.d1)
        files = sorted(os.listdir(self.d1))
        self.assertEqual(files, ["slot_ids_follow.json"])
        ids = json.load(open(os.path.join(self.d1, files[0])))["ids"]
        shadow_ids = {r["timer_id"] for r in db.con.execute(
            "SELECT timer_id FROM follow_shadow_log WHERE timer_id IS NOT NULL")}
        self.assertTrue(shadow_ids)
        self.assertTrue(set(ids) <= {f"tid-{k}" for k in range(1, 40)})
        self.assertFalse(set(ids) & shadow_ids)
        self.assertEqual(sh.fw.orphans, {})
        self.assertEqual(fw.orphans, {})

    def test_a_shadow_ledger_entry_is_never_withdrawn_by_the_controller(self):
        # Even if the shadow somehow held an orphan, nothing in the tick passes it to
        # withdraw_orphans: only `fw` is.
        db, client = Db(), ScriptedClient()
        fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        sh.fw.add_orphan("shadow-orphan", end_ts=time.time() + 600)
        controller._follow_hold, controller._export_block = None, None
        controller._slot_state["dir"] = self.d1
        db.row(0, 600.0)
        controller.follow_tick(db.con, fw, None, client, True, PEAK_RESERVE, shadow=sh)
        self.assertNotIn(("delete", "shadow-orphan"), client.calls)
        self.assertEqual(list(sh.fw.orphans), ["shadow-orphan"])

    def test_the_shadow_module_has_no_way_to_reach_the_unit(self):
        src = open(follow_shadow.__file__).read()
        code = re.sub(r'""".*?"""', "", src, flags=re.S)
        code = "\n".join(l.split("#")[0] for l in code.splitlines())
        for forbidden in ("solar_follower.drivers", "ratelimit", "client", "persist_slot_ids",
                          "apply_slot_action", "withdraw_orphans", "import controller",
                          "solar_follower.safety", "open_device"):
            self.assertNotIn(forbidden, code)
        self.assertFalse(hasattr(follow_shadow, "controller"))

    def test_its_follower_has_no_export_branch_and_the_burst_options_on(self):
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        self.assertFalse(sh.fw.export_when_full)
        self.assertFalse(sh.fw.export_ride_array)
        self.assertTrue(sh.fw.burst)

    def test_even_a_policy_with_export_on_cannot_turn_the_shadows_export_on(self):
        # The live follower gets export_when_full from the policy; the shadow is built
        # without reading it. A full, sunny afternoon must give the shadow no export slot.
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        db = Db()
        now = _dt.datetime(2026, 10, 5, 13, 0, 0)
        for k in range(40):
            sh.step(db.con, Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY),
                    now + _dt.timedelta(seconds=15 * k), 800.0, 3000.0, 100.0, -2000.0,
                    0.0, sun_wm2=900.0, battery_w=0.0)
        for r in db.con.execute("SELECT reason FROM follow_shadow_log WHERE kind!='hb'"):
            self.assertNotIn("export slot", r["reason"])

    def test_the_shadow_advances_its_own_state_as_if_the_write_worked(self):
        db, c, fw, sh = _drive(True, self.d1)
        rows = db.con.execute("SELECT kind, watts, shadow_slot_w_after FROM follow_shadow_log "
                              "WHERE kind != 'hb' ORDER BY id").fetchall()
        self.assertEqual(rows[0]["kind"], "create")
        self.assertEqual(rows[0]["shadow_slot_w_after"], rows[0]["watts"])
        self.assertEqual([r["kind"] for r in rows].count("create"),
                         [r["kind"] for r in rows].count("delete") + (1 if sh.fw.slot else 0))

    def test_the_shadow_refuses_what_the_unit_would_refuse_inside_30_s(self):
        self.assertEqual(follow_shadow.DEVICE_WRITE_GAP_S,
                         __import__("solar_follower.drivers.pomcube.protocol", fromlist=["x"]).SET_TIMER_MIN_INTERVAL_S)
        db = Db()
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY,
                                        clock=lambda: 1000.0)       # time never moves
        live = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        now = _dt.datetime(2026, 10, 5, 22, 0, 0)
        for k, load in enumerate([500.0] * 3 + [3000.0] * 30):
            sh.step(db.con, live, now + _dt.timedelta(seconds=5 * k), load, 0.0, 80.0, 0.0, 3.0)
        n = db.con.execute("SELECT COUNT(*) FROM follow_shadow_log WHERE kind != 'hb'"
                           ).fetchone()[0]
        self.assertEqual(n, 1, "the clock did not move, so only the create may go")
        self.assertGreater(sh.refused_today, 0)

    def test_an_error_in_the_shadow_does_not_break_the_live_tick(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _, c0, fw0, _ = _drive(False, self.d1)
            _, c1, fw1, sh = _drive(True, self.d2, break_shadow=True)
        self.assertEqual(c0.calls, c1.calls)
        self.assertEqual(fw0.writes_used, fw1.writes_used)
        self.assertGreater(sh.errors, 5)
        # ...and it is reported once, not on every row.
        self.assertEqual(buf.getvalue().count("[SHADOW:FOLLOW-BURST] error"), 1)

    def test_an_error_is_reported_again_after_an_hour(self):
        t = [0.0]
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY,
                                        clock=lambda: t[0])
        sh.fw.observe = mock.Mock(side_effect=RuntimeError("x"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for t[0] in (0.0, 10.0, 3599.0, 3600.0, 3601.0):
                sh.step(None, Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY),
                        _dt.datetime(2026, 10, 5, 22), 500.0, 0.0, 80.0, 0.0, 3.0)
        self.assertEqual(buf.getvalue().count("error, ignored"), 2)

    def test_a_database_failure_in_the_shadow_is_also_contained(self):
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        broken = mock.Mock()
        broken.execute.side_effect = sqlite3.OperationalError("disk full")
        with contextlib.redirect_stdout(io.StringIO()):
            sh.step(broken, Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY),
                    _dt.datetime(2026, 10, 5, 22), 500.0, 0.0, 80.0, 0.0, 3.0)
        self.assertEqual(sh.errors, 1)


class ShadowLog(unittest.TestCase):
    def test_one_heartbeat_per_60_s_and_a_bounded_reason(self):
        db = Db()
        t = [0.0]
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY,
                                        clock=lambda: t[0])
        live = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        live._last_reason = "x" * 500
        now = _dt.datetime(2026, 10, 5, 22, 0, 0)
        for k in range(40):                                   # 10 minutes at 15 s
            t[0] = 1000.0 + 15 * k
            sh.step(db.con, live, now + _dt.timedelta(seconds=15 * k), 600.0, 0.0, 80.0,
                    10.0, 3.0)
        hb = db.con.execute("SELECT * FROM follow_shadow_log WHERE kind='hb' ORDER BY id"
                            ).fetchall()
        self.assertEqual(len(hb), 10)
        self.assertTrue(all(b["ts"] - a["ts"] >= 60 for a, b in zip(hb, hb[1:])))
        self.assertTrue(all(len(r["reason"]) <= follow_shadow.REASON_MAX_CHARS for r in hb))
        self.assertIsNotNone(hb[-1]["shadow_writes_today"])
        cols = [r[1] for r in db.con.execute("PRAGMA table_info(follow_shadow_log)")]
        for c in ("ts", "kind", "watts", "timer_id", "reason", "live_slot_w",
                  "shadow_slot_w_after", "soc_pct", "load_w", "grid_w"):
            self.assertIn(c, cols)

    def test_a_long_reason_is_cut(self):
        self.assertEqual(len(follow_shadow._clip("y" * 1000)), follow_shadow.REASON_MAX_CHARS)
        self.assertEqual(follow_shadow._clip("short"), "short")


# ---- the judge -------------------------------------------------------------------------------
class JudgeTool(unittest.TestCase):
    DAY = _dt.date(2026, 10, 5)

    def _db(self, shadow_slot_w, live_slot_w=0, gate_hb=False, overshoot=False, writes=None):
        path = os.path.join(tempfile.mkdtemp(), "j.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                    "grid_w REAL, solar_w REAL, load_w REAL)")
        _db.ensure_follow_log(con)
        _db.ensure_follow_shadow_log(con)
        t0 = int(_dt.datetime.combine(self.DAY, _dt.time(22, 0)).timestamp())
        for k in range(240):                                  # one hour at 15 s
            con.execute("INSERT INTO samples VALUES (?,1,80,?,0,?)",
                        (t0 + 15 * k, 600.0 - live_slot_w, 600.0))
        if live_slot_w:
            con.execute("INSERT INTO follow_log VALUES (?,?,?,?,1,1,?)",
                        (t0 - 100, "create", live_slot_w, "L", "live"))
        if shadow_slot_w:
            con.execute("INSERT INTO follow_shadow_log (ts,kind,watts,timer_id,reason) "
                        "VALUES (?,?,?,?,?)", (t0 - 100, "create", shadow_slot_w, "S", "x"))
        for i, ts in enumerate(writes or []):
            con.execute("INSERT INTO follow_shadow_log (ts,kind,watts,timer_id,reason) "
                        "VALUES (?,?,?,?,?)", (ts, "modify", 500, "S", "x"))
        why = ("live: SoC 30% is at or below the 39% floor (20% reserve) | shadow: "
               "SoC 30% is at or below" if gate_hb else "live: covering | shadow: covering")
        con.execute("INSERT INTO follow_shadow_log (ts,kind,reason,shadow_slot_w_after) "
                    "VALUES (?,?,?,?)", (t0 + 600, "hb", why, shadow_slot_w if gate_hb else 0))
        con.commit()
        con.close()
        return path

    def _run(self, path):
        from solar_follower.common.rateplan import load_tariff
        tariff = load_tariff(os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json"))
        con = judge.connect_readonly(path)
        return judge.judge(con, self.DAY, tariff)

    def test_a_shadow_that_matches_the_live_follower_passes(self):
        lines, res = self._run(self._db(570, live_slot_w=570))
        self.assertTrue(all(ok for ok, _ in res.values()), res)

    def test_a_shadow_slot_far_above_the_load_fails_criteria_two_and_four(self):
        _, res = self._run(self._db(1500, live_slot_w=0))
        self.assertFalse(res[2][0])
        self.assertFalse(res[4][0])

    def test_a_shadow_that_does_nothing_loses_the_savings_and_fails_criterion_one(self):
        _, res = self._run(self._db(0, live_slot_w=570))
        self.assertFalse(res[1][0])

    def test_a_shadow_slot_standing_while_the_live_gate_is_shut_fails(self):
        _, res = self._run(self._db(570, live_slot_w=0, gate_hb=True))
        self.assertFalse(res[4][0])
        self.assertIn("1 of those with a shadow slot above 0 W", res[4][1])

    def test_too_close_writes_fail_the_gap_check(self):
        t0 = int(_dt.datetime.combine(self.DAY, _dt.time(22, 0)).timestamp())
        _, res = self._run(self._db(570, live_slot_w=570, writes=[t0, t0 + 10]))
        self.assertFalse(res[3][0])
        _, res = self._run(self._db(570, live_slot_w=570, writes=[t0, t0 + 40]))
        self.assertTrue(res[3][0])

    def test_it_opens_the_database_read_only(self):
        path = self._db(570, live_slot_w=570)
        con = judge.connect_readonly(path)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("INSERT INTO follow_log VALUES (1,'create',1,'x',1,1,'')")

    def test_main_prints_a_verdict_per_criterion(self):
        path = self._db(570, live_slot_w=570)
        rate = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = judge.main(["--db", path, "--rate", rate, "--date", str(self.DAY)])
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        for k in "1234":
            self.assertRegex(out, rf"PASS  {k}\.")
        self.assertIn("DAY PASSES", out)


# ---- daylight: the burst is on the house-load basis, never below the slow target --------------
DAY_START = _dt.datetime(2026, 10, 5, 12, 0, 0)


def _day_run(burst, samples, step_s=15, soc=80.0, start_slot=None):
    """samples = [(load_w, solar_w)]. Returns the harness; the follower holds start_slot
    watts first when given (as if created long ago, so pacing does not interfere)."""
    h = Harness(burst, start=DAY_START, step_s=step_s, tariff=NeverPeak(), soc=soc)
    if start_slot:
        h.fw._slot = {"timer_id": "t0", "watts": start_slot,
                      "end_ts": DAY_START.timestamp() + 800.0,
                      "last_write_ts": DAY_START.timestamp() - 600.0}
    for k, (load, pv) in enumerate(samples):
        h.run(step_s, load, solar_w=pv)
    return h


class DaylightBurst(unittest.TestCase):
    def _seed(self, h, load, pv, n=8):
        """Fill the window with a steady daylight history, before the test's first row."""
        t0 = DAY_START.timestamp()
        h.fw.seed([(t0 - 15 * k, load, pv) for k in range(n, 0, -1)])

    def _scenario(self, burst, load0, pv0, load1, pv1, slot, seconds=240):
        h = Harness(burst, start=DAY_START, tariff=NeverPeak())
        h.fw._slot = {"timer_id": "t0", "watts": slot, "end_ts": DAY_START.timestamp() + 800.0,
                      "last_write_ts": DAY_START.timestamp() - 600.0}
        self._seed(h, load0, pv0)
        h.run(30, load0, solar_w=pv0)
        h.actions.clear()
        h.run(seconds, load1, solar_w=pv1)
        return h

    def test_a_load_step_in_daylight_never_shrinks_the_slot_or_churns_it(self):
        # The reviewer's case: sun 2500 W, house 3600 W under a 3420 W slot, the house
        # steps to 5000 W. Before the fix: modify down to 2375 W, a delete, a create.
        for burst in (False, True):
            h = self._scenario(burst, 3600.0, 2500.0, 5000.0, 2500.0, 3420)
            kinds = [a.kind for _, a in h.actions]
            self.assertNotIn("delete", kinds, burst)
            self.assertNotIn("create", kinds, burst)
            self.assertLessEqual(len(h.actions), 1 if burst else 1, (burst, kinds))
            for _, a in h.actions:
                self.assertGreaterEqual(a.watts, 3420, (burst, a.reason))
            self.assertGreaterEqual(h.fw.slot["watts"], 3420)
        h = self._scenario(True, 3600.0, 2500.0, 5000.0, 2500.0, 3420)
        self.assertEqual(h.fw.slot["watts"], 4750)

    def test_a_burst_never_asks_for_less_than_the_slow_code_would(self):
        for load0, pv0, load1, pv1, slot in ((3600.0, 2500.0, 5000.0, 2500.0, 3420),
                                             (600.0, 300.0, 5000.0, 3000.0, 570),
                                             (900.0, 0.0, 2500.0, 0.0, 855)):
            off = self._scenario(False, load0, pv0, load1, pv1, slot)
            on = self._scenario(True, load0, pv0, load1, pv1, slot)
            self.assertGreaterEqual(on.fw.slot["watts"] if on.fw.slot else 0,
                                    off.fw.slot["watts"] if off.fw.slot else 0,
                                    (load0, pv0, load1, pv1))

    def test_a_burst_does_not_hit_the_array_check_with_a_contradictory_reason(self):
        # Load 600 W under 300 W of sun, then load 5000 W under 3000 W of sun, no slot yet.
        h = Harness(True, start=DAY_START, tariff=NeverPeak())
        self._seed(h, 600.0, 300.0)
        h.run(30, 600.0, solar_w=300.0)
        out = h.run(120, 5000.0, solar_w=3000.0)
        self.assertTrue(out)
        for _, a in h.actions:
            self.assertNotIn("the array has it", a.reason)
        self.assertEqual(h.fw.slot["watts"], 4750)

    def test_the_create_share_check_uses_the_burst_samples_not_the_slow_quantile(self):
        # Older samples: house 5000 W, array 4900 W (net 100 W). Newest three: house 5000 W,
        # array 3000 W (net 2000 W), no slot held. The burst fires (1900 W against a slow
        # 95 W) and the create-share check must use the newest samples on both sides.
        fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=True)
        t0 = DAY_START.timestamp()
        fw._hist = ([(t0 + 15 * k, 5000.0, 4900.0) for k in range(5)]
                    + [(t0 + 75 + 15 * k, 5000.0, 3000.0) for k in range(3)])
        fw._now_ts = t0 + 120
        want, why = fw._size()
        self.assertEqual(want, 4750, why)
        self.assertNotIn("array has it", why)
        off = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=False)
        off._hist, off._now_ts = list(fw._hist), t0 + 120
        self.assertLess(off._size()[0], follow.MIN_SLOT_W)    # today's code gives no slot

    def test_a_pv_ramp_with_a_constant_load_does_not_resize_the_slot_down_or_up(self):
        for burst in (False, True):
            h = Harness(burst, start=DAY_START, tariff=NeverPeak())
            self._seed(h, 3000.0, 0.0)
            h.run(15, 3000.0, solar_w=0.0)
            n0 = len(h.actions)
            for k in range(30):                          # sun rises 0 -> 1450 W
                h.run(15, 3000.0, solar_w=50.0 * k)
            sizes = {a.watts for _, a in h.actions[n0:] if a.kind == "modify"}
            self.assertEqual(sizes - {2850}, set(), (burst, sizes))
            self.assertEqual(h.fw.slot["watts"], 2850)

    def test_noisy_daylight_net_around_the_trigger_stays_on_the_load_basis(self):
        rng = random.Random(5)
        h = Harness(True, start=DAY_START, tariff=NeverPeak())
        self._seed(h, 3000.0, 2000.0)
        sizes = []
        for k in range(160):
            load = 3000.0 + rng.choice([0.0, 150.0, 400.0, 700.0])
            h.run(15, load, solar_w=2000.0)
            if h.fw.slot:
                sizes.append(h.fw.slot["watts"])
        kinds = [a.kind for _, a in h.actions]
        self.assertNotIn("delete", kinds)
        # Every size is a 95% fraction of a house-load sample, so it is on the load basis:
        # never near the 950 W that load-less-PV would give.
        self.assertTrue(sizes)
        self.assertGreaterEqual(min(sizes), int(3000 * follow.SIZE_MARGIN) - 5)
        self.assertEqual(kinds.count("create"), 1)

    def test_at_night_the_burst_target_is_what_it_always_was(self):
        h = Harness(True)
        h.run(30, 500.0)
        h.run(90, 1500.0)
        self.assertEqual(h.fw.slot["watts"], 1425)
        self.assertIn("burst: lowest of the newest 3 = 1500 W", h.actions[-1][1].reason)


# ---- the corrections of the review ---------------------------------------------------------
class FakeLimitClient(ScriptedClient):
    def __init__(self, refuse_next_modify=False):
        super().__init__()
        self.refuse = refuse_next_modify

    def modify_slot(self, timer_id, start_ts, end_ts, watts):
        if self.refuse:
            self.refuse = False
            from solar_follower.common.ratelimit import RateLimitExceeded
            raise RateLimitExceeded("battery_set_timer", 2.0)
        return super().modify_slot(timer_id, start_ts, end_ts, watts)


class RefusedByTheLimiter(unittest.TestCase):
    def test_a_refused_burst_write_is_unsent_not_counted_and_retried_next_sample(self):
        fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=True)
        fw._slot = {"timer_id": "t0", "watts": 285, "end_ts": 10_000.0, "last_write_ts": 0.0}
        fw._burst_now = True
        client = FakeLimitClient(refuse_next_modify=True)
        a = fw._maybe_resize(5000.0, 1425, "why", house=True)
        self.assertEqual(a.kind, "modify")
        db = Db()
        with contextlib.redirect_stdout(io.StringIO()):
            controller.apply_slot_action(db.con, a, fw, client, True, "FOLLOW", "follow_log",
                                         _db.ensure_follow_log)
            self.assertEqual(fw.writes_used, 0)
            self.assertEqual(fw.slot["watts"], 285)
            self.assertEqual(client.calls, [])
            a2 = fw._maybe_resize(5015.0, 1425, "why", house=True)
            controller.apply_slot_action(db.con, a2, fw, client, True, "FOLLOW", "follow_log",
                                         _db.ensure_follow_log)
        self.assertEqual(a2.kind, "modify")
        self.assertEqual(fw.writes_used, 1)
        self.assertEqual(fw.slot["watts"], 1425)


class RefreshStamp(unittest.TestCase):
    def test_the_stamp_is_taken_after_the_forecast_has_run(self):
        clock = [1_000_000.0]
        order = []

        def slow_forecast(*a, **k):
            clock[0] += 7.0                             # the forecast takes 7 s
            order.append("forecast")
            return _steps_for(_dt.date(2026, 10, 5))
        rs = controller.ReserveState()
        with mock.patch.object(controller._forecast, "forecast_steps", side_effect=slow_forecast), \
                mock.patch.object(controller.time, "time", side_effect=lambda: clock[0]):
            controller.refresh_reserve(None, FakeTariff(), rs)
        self.assertEqual(rs.ts, 1_000_007.0)
        self.assertEqual(rs.ts, rs.peak_need_ts)

    def test_an_explicit_clock_is_used_as_given(self):
        rs = controller.ReserveState()
        with mock.patch.object(controller._forecast, "forecast_steps",
                               return_value=_steps_for(_dt.date(2026, 10, 5))):
            controller.refresh_reserve(None, FakeTariff(), rs, 4242.0)
        self.assertEqual(rs.ts, 4242.0)


class Hardening(unittest.TestCase):
    def test_the_table_is_ensured_once_per_shadow(self):
        db = Db()
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        live = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        with mock.patch.object(_db, "ensure_follow_shadow_log",
                               wraps=_db.ensure_follow_shadow_log) as m:
            now = _dt.datetime(2026, 10, 5, 22)
            for k in range(30):
                sh.step(db.con, live, now + _dt.timedelta(seconds=15 * k), 600.0, 0.0, 80.0,
                        0.0, 3.0)
        self.assertEqual(m.call_count, 1)

    def test_the_shadow_table_is_pruned_to_its_retention(self):
        db = Db()
        _db.ensure_follow_shadow_log(db.con)
        old = int(time.time()) - (follow_shadow.RETENTION_DAYS + 1) * 86400
        db.con.execute("INSERT INTO follow_shadow_log (ts, kind) VALUES (?, 'hb')", (old,))
        db.con.execute("INSERT INTO follow_shadow_log (ts, kind) VALUES (?, 'hb')",
                       (int(time.time()),))
        db.con.commit()
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        sh.step(db.con, Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY),
                _dt.datetime(2026, 10, 5, 22), 600.0, 0.0, 80.0, 0.0, 3.0)
        n_old = db.con.execute("SELECT COUNT(*) FROM follow_shadow_log WHERE ts=?",
                               (old,)).fetchone()[0]
        self.assertEqual(n_old, 0)

    def test_a_follower_given_no_load_or_no_soc_decides_nothing_and_writes_nothing(self):
        for load, solar, soc in ((None, 0.0, 80.0), (600.0, 0.0, None), (None, None, None)):
            for burst in (False, True):
                fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=burst)
                a = fw.observe(_dt.datetime(2026, 10, 5, 22), load, solar, soc, 3.0)
                self.assertFalse(a.is_write, (load, soc))
                self.assertEqual(fw.writes_used, 0)
        fw = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY, burst=True)
        a = fw.observe(_dt.datetime(2026, 10, 5, 22), 600.0, None, 80.0, 3.0)
        self.assertEqual(a.kind, "create")            # a None solar reading is 0 W

    def test_the_shadow_with_missing_readings_neither_crashes_nor_writes(self):
        db = Db()
        sh = follow_shadow.FollowShadow(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        live = Follower(NeverPeak(), RESERVE_FLOOR, CAPACITY)
        sh.step(db.con, live, _dt.datetime(2026, 10, 5, 22), None, None, None, None, 3.0)
        self.assertEqual(sh.errors, 0)
        self.assertEqual(db.con.execute("SELECT COUNT(*) FROM follow_shadow_log "
                                        "WHERE kind != 'hb'").fetchone()[0], 0)

    def test_seconds_until_peak_ends_survives_a_tariff_that_raises(self):
        class Bad:
            def is_peak(self, now):
                raise RuntimeError("tariff broke")
        self.assertIsNone(controller.seconds_until_peak_ends(Bad(), _dt.datetime(2026, 10, 5, 18), 300))

        class Always:
            def is_peak(self, now):
                return True
        self.assertIsNone(controller.seconds_until_peak_ends(Always(), _dt.datetime(2026, 10, 5, 18),
                                                             10 ** 9))

    def test_a_peak_end_refresh_error_does_not_leave_the_state_half_written(self):
        rs = controller.ReserveState()
        rs.kwh, rs.ts = 4.0, 99.0

        class Bad:
            def is_peak(self, now):
                raise RuntimeError("tariff broke")
        with self.assertRaises(RuntimeError):       # the loop wraps this call in a try
            controller.refresh_reserve_at_peak_end(None, Bad(), rs, _dt.datetime(2026, 10, 5, 21))
        self.assertEqual((rs.kwh, rs.ts), (4.0, 99.0))
        src = open(controller.__file__).read()
        self.assertRegex(src, r"try:\s+# The first pass after a peak window ends")

    def test_a_follow_burst_without_follow_prints_a_warning(self):
        src = open(controller.__file__).read()
        self.assertIn("has no effect because --follow", src)

    def test_the_shadow_sql_is_parameterised(self):
        src = open(follow_shadow.__file__).read()
        self.assertNotRegex(src, r'execute\(\s*f"')
        self.assertNotRegex(src, r'execute\([^)]*%')


class JudgeDaylightAndArguments(unittest.TestCase):
    DAY = _dt.date(2026, 10, 5)

    def test_samples_with_sun_are_not_judged_and_are_counted(self):
        path = os.path.join(tempfile.mkdtemp(), "j.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                    "grid_w REAL, solar_w REAL, load_w REAL)")
        _db.ensure_follow_log(con)
        _db.ensure_follow_shadow_log(con)
        t0 = int(_dt.datetime.combine(self.DAY, _dt.time(12, 0)).timestamp())
        for k in range(40):
            con.execute("INSERT INTO samples VALUES (?,1,80,?,?,3000)", (t0 + 15 * k, 500.0,
                        2000.0 if k < 30 else (None if k < 35 else 0.0)))
        con.execute("INSERT INTO follow_shadow_log (ts,kind,watts,timer_id,reason) VALUES "
                    "(?,?,?,?,?)", (t0 - 100, "create", 2800, "S", "x"))
        con.commit()
        con.close()
        from solar_follower.common.rateplan import load_tariff
        tariff = load_tariff(os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json"))
        lines, res = judge.judge(judge.connect_readonly(path), self.DAY, tariff)
        text = "\n".join(lines)
        self.assertIn("5 judged samples", text)
        self.assertIn("30 with sun", text)
        self.assertIn("5 with no solar reading", text)
        self.assertIn("not judged (daylight)", text)

    def test_a_bad_date_or_database_is_a_clear_error_not_a_traceback(self):
        for argv in (["--date", "2026-13-45"], ["--date", "yesterday"],
                     ["--db", "/nonexistent/x.db"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as c:
                judge.main(argv)
            self.assertEqual(c.exception.code, 2)
            self.assertIn("error:", err.getvalue())
        notdb = os.path.join(tempfile.mkdtemp(), "x.db")
        open(notdb, "w").write("this is not a database" * 50)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            judge.main(["--db", notdb, "--date", "2026-10-05"])
        self.assertIn("cannot be opened", err.getvalue())

    def test_a_path_with_a_question_mark_cannot_change_the_open_mode(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "a?mode=rw.db")
        sqlite3.connect(path).execute("CREATE TABLE t (x)").connection.close()
        con = judge.connect_readonly(path)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("INSERT INTO t VALUES (1)")


if __name__ == "__main__":
    unittest.main()
