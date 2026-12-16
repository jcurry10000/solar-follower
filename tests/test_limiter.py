"""The pack's discharge limiter: the unit's BMSMaxDSGPower held at the user's configured limit while
the grid is demonstrably there, and put back to the shipped value when it is not.

The limit is meant for long-term pack health, and when the grid is not available the
limiter must be turned off.

What has to be true:
  1. NO GRID, NO LIMITER -- and fast: not on the five-minute strategy tick.
  2. "Do not know" writes nothing. Every write of a config field drops the unit's output
     for ~15 s (measured for this very field on one installation).
  3. Not configured means not touched.
"""
import json, os, sys, tempfile, time, unittest
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller
from solar_follower.adaptive.policy import Policy, load_policy
from solar_follower.common.ratelimit import RateLimitExceeded
from solar_follower.logger import battery

NOW = 1_800_000_000.0
POL = Policy(pack_max_discharge_w=6000.0)
ON_GRID = dict(grid_v=239.5, S=1, left=0)


def _db(samples):
    """samples: [(seconds before NOW, dict(grid_v, S, left) or None for a missed read)]"""
    con = battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))
    con.row_factory = __import__("sqlite3").Row
    for ago, s in samples:
        if s is None:
            con.execute("INSERT INTO samples (ts, ok) VALUES (?, 0)", (int(NOW - ago),))
            continue
        raw = {"Grid": {"P": 10, "S": s["S"], "A": 0}, "LeftTime": s["left"]}
        if s.get("no_flags"):
            raw = {}
        con.execute("INSERT INTO samples (ts, ok, soc_pct, grid_v, raw) VALUES (?,1,80,?,?)",
                    (int(NOW - ago), s["grid_v"], json.dumps(raw)))
    con.commit()
    return con


def steady(**last):
    """Five and a half minutes of a normal grid at 15 s, with the newest samples replaced
    by whatever is passed: last=[dict, dict] newest LAST."""
    rows = [(ago, dict(ON_GRID)) for ago in range(330, -1, -15)]
    for k, s in enumerate(reversed(last.get("last", []))):
        rows[-1 - k] = (rows[-1 - k][0], s)
    return rows


def target(rows, pol=POL):
    return controller.limiter_target(_db(rows), pol, NOW)


class WhatTheGridLooksLike(unittest.TestCase):
    def _row(self, **kw):
        s = dict(ON_GRID, **kw)
        return {"grid_v": s["grid_v"],
                "raw": json.dumps({"Grid": {"S": s["S"]}, "LeftTime": s["left"]})}

    def test_the_signature_seen_on_every_logged_sample(self):
        self.assertTrue(controller.grid_reads_present(self._row()))
        for v in (220.9, 251.1, 200.0, 260.0):          # the logged range, and the band
            self.assertTrue(controller.grid_reads_present(self._row(grid_v=v)), v)

    def test_anything_else_is_not_the_grid(self):
        for kw in (dict(grid_v=0.0), dict(grid_v=199.9), dict(grid_v=260.1),
                   dict(grid_v=None), dict(S=0), dict(S=2), dict(left=37)):
            self.assertFalse(controller.grid_reads_present(self._row(**kw)), kw)
        for row in ({"grid_v": 239.0, "raw": "not json"}, {"grid_v": 239.0, "raw": "[1]"},
                    {"raw": "{}"}, {"grid_v": "x", "raw": "{}"}):
            self.assertFalse(controller.grid_reads_present(row), row)

    def test_a_reply_without_the_flags_is_judged_on_its_voltage(self):
        self.assertTrue(controller.grid_reads_present({"grid_v": 239.0, "raw": "{}"}))
        self.assertTrue(controller.grid_reads_present({"grid_v": 239.0, "raw": None}))


class TheTarget(unittest.TestCase):
    def test_a_grid_that_has_read_normal_for_five_minutes_gets_the_limit(self):
        w, why = target(steady())
        self.assertEqual(w, 6000.0)
        self.assertIn("grid present for 5 min", why)

    def test_two_samples_off_the_signature_take_it_off(self):
        gone = dict(ON_GRID, grid_v=0.0)
        w, why = target(steady(last=[gone, gone]))
        self.assertEqual(w, 12500.0)
        self.assertIn("limiter off", why)
        for odd in (dict(ON_GRID, S=0), dict(ON_GRID, left=120), dict(ON_GRID, grid_v=180.0)):
            self.assertEqual(target(steady(last=[odd, odd]))[0], 12500.0, odd)

    def test_one_odd_sample_writes_nothing_either_way(self):
        gone = dict(ON_GRID, grid_v=0.0)
        self.assertEqual(target(steady(last=[gone]))[0], None)              # not yet gone
        self.assertEqual(target(steady(last=[gone, dict(ON_GRID)]))[0], None)   # not yet back

    def test_coming_back_takes_the_whole_five_minutes(self):
        gone = dict(ON_GRID, grid_v=0.0)
        rows = [(ago, gone if ago > 200 else dict(ON_GRID)) for ago in range(330, -1, -15)]
        self.assertEqual(target(rows)[0], None)
        self.assertEqual(target(steady())[0], 6000.0)

    def test_do_not_know_is_do_not_write(self):
        self.assertEqual(target([])[0], None)
        self.assertEqual(target([(0, dict(ON_GRID))])[0], None)             # one sample
        stale = [(ago + 120, s) for ago, s in steady()]                     # logger stopped
        self.assertEqual(target(stale)[0], None)
        short = [(ago, dict(ON_GRID)) for ago in range(120, -1, -15)]       # two minutes only
        self.assertEqual(target(short)[0], None)
        missed = [(ago, None) for ago in range(330, -1, -15)]               # unit not answering
        self.assertEqual(target(missed)[0], None)
        con = _db(steady())
        con.execute("DROP TABLE samples")
        self.assertEqual(controller.limiter_target(con, POL, NOW)[0], None)

    def test_samples_too_old_to_speak_for_now_decide_nothing(self):
        gone = dict(ON_GRID, grid_v=0.0)
        rows = [(ago + 100, s) for ago, s in steady(last=[gone, gone])]     # logger stopped
        self.assertEqual(target(rows)[0], None)
        self.assertEqual(controller.GRID_SAMPLE_MAX_AGE_S, 90)

    def test_missed_reads_among_good_ones_do_not_count_as_an_outage(self):
        rows = steady()
        rows[-2] = (rows[-2][0], None)
        self.assertEqual(target(rows)[0], 6000.0)

    def test_not_configured_is_not_touched(self):
        gone = dict(ON_GRID, grid_v=0.0)
        for pol in (Policy(), Policy(pack_max_discharge_w=0), SimpleNamespace()):
            self.assertEqual(controller.limiter_target(_db(steady()), pol, NOW)[0], None)
            self.assertEqual(controller.limiter_target(_db(steady(last=[gone, gone])), pol,
                                                       NOW)[0], None)
        self.assertIsNone(Policy().pack_max_discharge_w)
        self.assertEqual(Policy().pack_shipped_max_discharge_w, 12500.0)

    def test_the_policy_file_carries_it(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"pack_max_discharge_w": 6000}, f)
        try:
            self.assertEqual(load_policy(f.name).pack_max_discharge_w, 6000)
        finally:
            os.unlink(f.name)


class TheFastRelease(unittest.TestCase):
    def setUp(self):
        self.addCleanup(controller._last_applied.clear)
        controller._last_applied.clear()
        self.addCleanup(controller._limiter.update, tries=0, day=None, on=0)
        controller._limiter.update(tries=0, day=None, on=0)
        p = mock.patch.object(controller.time, "time", lambda: NOW)
        p.start()
        self.addCleanup(p.stop)

    def _tick(self, rows, live=True, pol=POL, client=None, unit_reads=6000):
        if client is None:
            client = mock.Mock()
            client.get_config.return_value = {"BMSMaxDSGPower": unit_reads}
        with mock.patch("builtins.print"):
            controller.limiter_tick(_db(rows), client, pol, live)
        return client

    GONE = [dict(ON_GRID, grid_v=0.0)] * 2

    def test_a_power_cut_takes_the_limiter_off_on_the_next_sub_tick(self):
        controller._last_applied[controller.LIMIT_FIELD] = 6000
        c = self._tick(steady(last=self.GONE))
        c.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})
        self.assertEqual(controller._last_applied["BMSMaxDSGPower"], 12500)

    def test_and_does_not_write_it_again(self):
        controller._last_applied[controller.LIMIT_FIELD] = 12500
        self.assertFalse(self._tick(steady(last=self.GONE)).apply_config.called)

    def test_a_controller_that_does_not_know_what_the_unit_holds_writes_once(self):
        c = self._tick(steady(last=self.GONE))                  # just started: no memory
        c.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})
        self.assertFalse(self._tick(steady(last=self.GONE)).apply_config.called)

    def test_it_never_puts_the_limit_ON_and_never_writes_on_a_do_not_know(self):
        self.assertFalse(self._tick(steady(), unit_reads=12500).apply_config.called)
        controller._last_applied[controller.LIMIT_FIELD] = 12500
        self.assertFalse(self._tick(steady()).apply_config.called)          # the slow tick's job
        controller._last_applied[controller.LIMIT_FIELD] = 6000
        self.assertFalse(self._tick(steady(last=self.GONE[:1])).apply_config.called)
        self.assertFalse(self._tick([]).apply_config.called)

    def test_shadow_writes_nothing(self):
        controller._last_applied[controller.LIMIT_FIELD] = 6000
        self.assertFalse(self._tick(steady(last=self.GONE), live=False).apply_config.called)

    def test_a_rate_limited_release_is_tried_again(self):
        controller._last_applied[controller.LIMIT_FIELD] = 6000
        c = mock.Mock()
        c.get_config.return_value = {"BMSMaxDSGPower": 6000}
        c.apply_config.side_effect = RateLimitExceeded("battery_set_config", 20)
        for _ in range(10):                     # no packet left: these are not tries
            self._tick(steady(last=self.GONE), client=c)
        self.assertEqual(controller._last_applied["BMSMaxDSGPower"], 6000)   # not recorded
        self.assertEqual(controller._limiter["tries"], 0)
        c2 = self._tick(steady(last=self.GONE))
        c2.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})

    def test_a_unit_that_already_reads_the_shipped_value_is_not_written(self):
        # A controller restarted in the middle of a power cut: a write there would drop
        # the unit's output, off the grid, to change nothing.
        c = self._tick(steady(last=self.GONE), unit_reads=12500)
        c.get_config.assert_called_once()
        self.assertFalse(c.apply_config.called)
        self.assertEqual(controller._last_applied["BMSMaxDSGPower"], 12500)
        self.assertFalse(self._tick(steady(last=self.GONE)).get_config.called)   # nor read again

    def test_lost_acks_are_three_tries_an_outage_not_one_every_sub_tick(self):
        c = mock.Mock()
        c.get_config.return_value = {"BMSMaxDSGPower": 6000}
        c.apply_config.side_effect = OSError("no ack from the unit")
        for _ in range(40):                     # ten minutes of sub-ticks
            self._tick(steady(last=self.GONE), client=c)
        self.assertEqual(c.apply_config.call_count, controller.LIMITER_RELEASE_TRIES)
        self.assertEqual(controller.LIMITER_RELEASE_TRIES, 3)
        self.assertEqual(c.get_config.call_count, 3)            # and it stops reading too
        # A try that did land is seen on the read before the next one.
        controller._limiter["tries"] = 0
        c.get_config.return_value = {"BMSMaxDSGPower": 12500}
        self._tick(steady(last=self.GONE), client=c)
        self.assertEqual(c.apply_config.call_count, 3)
        self.assertEqual(controller._last_applied["BMSMaxDSGPower"], 12500)

    def test_a_flapping_link_does_not_buy_more_tries(self):
        # Found in review: in a power cut with a bad link the target alternates
        # "release" / "no fresh samples". Resetting on the second made 3 tries 30.
        c = mock.Mock()
        c.get_config.side_effect = OSError("no reply")
        c.apply_config.side_effect = OSError("no ack")
        for k in range(40):
            self._tick(steady(last=self.GONE) if k % 2 == 0 else [], client=c)
        self.assertEqual(c.apply_config.call_count, 3)

    def test_the_tries_come_back_for_the_next_outage(self):
        c = mock.Mock()
        c.get_config.return_value = {"BMSMaxDSGPower": 6000}
        c.apply_config.side_effect = OSError("no ack")
        for _ in range(5):
            self._tick(steady(last=self.GONE), client=c)
        self._tick(steady(), client=c)                          # the grid is back
        self.assertEqual(controller._limiter["tries"], 0)

    def test_a_field_restore_file_naming_the_field_keeps_the_limiter_out(self):
        path = controller.modeguard.FIELD_RESTORE_PATH
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        for body in ({"field": "BMSMaxDSGPower", "restore": 12500, "until": NOW - 60},
                     {"fields": {"BMSMaxDSGPower": 12500, "Meter_En": 0}, "until": NOW + 600}):
            with open(path, "w") as f:
                json.dump(body, f)
            self.assertTrue(controller._limiter_field_leased())
            c = self._tick(steady(last=self.GONE))
            self.assertFalse(c.apply_config.called or c.get_config.called)
        for body in ({"field": "Meter_En", "restore": 0, "until": NOW - 60}, "junk"):
            with open(path, "w") as f:
                json.dump(body, f)
            self.assertFalse(controller._limiter_field_leased())
        os.remove(path)
        self.assertFalse(controller._limiter_field_leased())

    def test_a_forgotten_field_restore_file_does_not_hold_the_limit_on_for_ever(self):
        # field_restore stops honouring a file six hours after its `until`; so does this.
        path = controller.modeguard.FIELD_RESTORE_PATH
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        age = controller.modeguard.FIELD_RESTORE_MAX_AGE_S
        for until, leased in ((NOW - age + 60, True), (NOW - age - 60, False)):
            with open(path, "w") as f:
                json.dump({"field": "BMSMaxDSGPower", "restore": 12500, "until": until}, f)
            self.assertEqual(controller._limiter_field_leased(), leased, until)
        controller._last_applied[controller.LIMIT_FIELD] = 6000
        c = self._tick(steady(last=self.GONE))                  # three days old: released
        c.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})

    def test_not_configured_does_nothing(self):
        self.assertFalse(self._tick(steady(last=self.GONE), pol=Policy()).apply_config.called)

    def test_the_main_loop_calls_it_every_sub_tick(self):
        import inspect
        src = inspect.getsource(controller.main)
        self.assertIn("limiter_tick(con, client, pol, args.live)", src)
        self.assertLess(src.index("limiter_tick(con, client, pol, args.live)"),
                        src.index("prepos_tick(con, pp, client"))


class TheStrategyTick(unittest.TestCase):
    """The slow half: the limit goes on through the same write-on-change path as every
    other field, so a unit that already holds it is not written again."""

    def setUp(self):
        self.addCleanup(controller._limiter.update, tries=0, day=None, on=0)
        controller._limiter.update(tries=0, day=None, on=0)

    def _run(self, unit_reads, rows, pol=None, no_read=False, keep=None):
        self.addCleanup(controller._live_floor.update, raw=controller._live_floor["raw"])
        self.addCleanup(setattr, controller, "_follow_hold", controller._follow_hold)
        self.addCleanup(setattr, controller, "_export_block", controller._export_block)
        controller._last_applied.clear()
        controller._last_applied.update(keep or {})
        self.addCleanup(controller._last_applied.clear)
        cfg = {"OnGridLoadDSGSOC": 1000, "OnGridLoadStopDSGSOC": 300}   # Policy()'s floor
        d = SimpleNamespace(mode="OFFPEAK_SOLAR", reason="r", config=dict(cfg), state={})
        t = SimpleNamespace(soc_pct=90.0, solar_w=0.0)
        ext = SimpleNamespace(solar_forecast_kwh_today=None, hvac_running=False)
        unit = mock.Mock()
        unit.get_config.return_value = None if no_read else dict(cfg, **unit_reads)
        con = _db(rows)
        with mock.patch.object(controller, "read_telemetry", return_value=(t, "db")), \
                mock.patch.object(controller, "log_shadow_modes"), \
                mock.patch.object(controller._signals, "build_signals", return_value=ext), \
                mock.patch.object(controller.engine, "decide", return_value=d), \
                mock.patch.object(controller.lp_live, "lp_decide",
                                  return_value=(None, "", None)), \
                mock.patch.object(controller.time, "time", lambda: NOW), \
                mock.patch("builtins.print"):
            controller.tick(con, mock.Mock(), pol or POL, {}, unit, True, "rule", "off")
        return unit

    def test_a_unit_at_the_shipped_value_is_brought_to_the_limit(self):
        unit = self._run({"BMSMaxDSGPower": 12500}, steady())
        unit.apply_config.assert_called_once_with({"BMSMaxDSGPower": 6000})

    def test_a_unit_already_at_the_limit_is_not_written(self):
        self.assertFalse(self._run({"BMSMaxDSGPower": 6000}, steady()).apply_config.called)

    def test_with_the_grid_gone_the_slow_tick_releases_too(self):
        gone = dict(ON_GRID, grid_v=0.0)
        unit = self._run({"BMSMaxDSGPower": 6000}, steady(last=[gone, gone]))
        unit.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})

    def test_setting_the_limit_to_the_shipped_value_is_the_way_to_switch_it_off(self):
        # A user who wants the limit off sets pack_max_discharge_w to
        # 12500 and restarts: that must bring a unit holding 6000 back to 12500 through the
        # ordinary write, cost nothing against the day's cap, and keep working whether the
        # grid reads present or gone.
        pol = Policy(pack_max_discharge_w=12500.0)
        unit = self._run({"BMSMaxDSGPower": 6000}, steady(), pol=pol)
        unit.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})
        self.assertEqual(controller._limiter["on"], 0)
        gone = dict(ON_GRID, grid_v=0.0)
        unit = self._run({"BMSMaxDSGPower": 6000}, steady(last=[gone, gone]), pol=pol)
        unit.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})
        for _ in range(5):                  # a unit already there is never written again
            self.assertFalse(self._run({"BMSMaxDSGPower": 12500}, steady(),
                                       pol=pol).apply_config.called)
        self.assertEqual(controller._limiter["on"], 0)

    def test_a_do_not_know_leaves_the_field_out_of_the_write(self):
        gone = dict(ON_GRID, grid_v=0.0)
        self.assertFalse(self._run({"BMSMaxDSGPower": 12500},
                                   steady(last=[gone])).apply_config.called)

    def test_a_field_restore_file_naming_the_field_wins_and_they_do_not_take_turns(self):
        # Found in review: the limiter wrote 6000, the file wrote 12500 back, the limiter
        # wrote 6000... a config write (and a 15 s dropout) on every tick, for six hours.
        path = controller.modeguard.FIELD_RESTORE_PATH
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, "w") as f:
            json.dump({"field": "BMSMaxDSGPower", "restore": 12500, "until": NOW - 60}, f)
        with mock.patch.object(controller.modeguard.time, "time", lambda: NOW):
            # The unit already at the file's value: nothing to restore, and the limiter
            # does not put 6000 on over it.
            self.assertFalse(self._run({"BMSMaxDSGPower": 12500}, steady()).apply_config.called)
            # The unit at 6000: the file's 12500 is what is written, once.
            unit = self._run({"BMSMaxDSGPower": 6000}, steady())
        unit.apply_config.assert_called_once_with({"BMSMaxDSGPower": 12500})

    def test_a_failed_read_of_the_unit_does_not_spend_the_days_cap(self):
        # With no read-back the comparison is against what was last applied -- as
        # config_delta's own is -- so a quarter of an hour of a bad link counts nothing.
        self._run({"BMSMaxDSGPower": 6000}, steady())           # in sync: recorded
        self.assertEqual(controller._limiter["on"], 0)
        applied = dict(controller._last_applied)
        for _ in range(5):
            unit = self._run({}, steady(), no_read=True, keep=applied)
            self.assertFalse(unit.apply_config.called)
        self.assertEqual(controller._limiter["on"], 0)

    def test_the_limit_is_put_on_at_most_three_times_a_day(self):
        self.assertEqual(controller.LIMITER_MAX_ON_PER_DAY, 3)
        for _ in range(controller.LIMITER_MAX_ON_PER_DAY):
            self._run({"BMSMaxDSGPower": 12500}, steady()).apply_config \
                .assert_called_once_with({"BMSMaxDSGPower": 6000})
        self.assertFalse(self._run({"BMSMaxDSGPower": 12500}, steady()).apply_config.called)
        # ...but taking it OFF is never capped,
        gone = dict(ON_GRID, grid_v=0.0)
        self._run({"BMSMaxDSGPower": 6000}, steady(last=[gone, gone])).apply_config \
            .assert_called_once_with({"BMSMaxDSGPower": 12500})
        # a unit that already holds the limit costs nothing against the cap,
        controller._limiter.update(on=0)
        for _ in range(10):
            self.assertFalse(self._run({"BMSMaxDSGPower": 6000}, steady()).apply_config.called)
        self.assertEqual(controller._limiter["on"], 0)
        # and tomorrow it may be put on again.
        controller._limiter.update(on=3, day="1999-01-01")
        self._run({"BMSMaxDSGPower": 12500}, steady()).apply_config \
            .assert_called_once_with({"BMSMaxDSGPower": 6000})

    def test_not_configured_the_field_is_never_in_a_write(self):
        self.assertFalse(self._run({"BMSMaxDSGPower": 12500}, steady(),
                                   pol=Policy()).apply_config.called)


if __name__ == "__main__":
    unittest.main()
