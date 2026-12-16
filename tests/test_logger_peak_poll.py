"""The logger samples faster inside the peak window, and takes 'peak' from the tariff.

Why faster: the unit re-reads its schedule about every 15 s (measured on one installation), and
HVAC pre-positioning has to see a compressor start early in a ~9 minute cycle. At the old
flat 60 s a start could be noticed a full minute late, which is most of the prize.

Why from the tariff: the controller already decides everything off `rateplan.json`, and a
logger carrying a private copy of "16 to 21" would disagree with it the day the rate plan
changes. The hour fallback is only for when there is no usable rateplan, because nothing
about a rate file should be able to stop the logger sampling.
"""
import datetime as _dt
import json, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.logger import battery


class PeakWindowSource(unittest.TestCase):
    def test_hours_fallback_when_no_rateplan_is_given(self):
        is_peak = battery._peak_test(None, "17-20")
        self.assertFalse(is_peak(_dt.datetime(2026, 9, 20, 16, 59)))
        self.assertTrue(is_peak(_dt.datetime(2026, 9, 20, 17, 0)))
        self.assertTrue(is_peak(_dt.datetime(2026, 9, 20, 19, 59)))
        self.assertFalse(is_peak(_dt.datetime(2026, 9, 20, 20, 0)))

    def test_a_broken_rateplan_falls_back_instead_of_stopping_the_logger(self):
        path = os.path.join(tempfile.mkdtemp(), "not-a-rateplan.json")
        with open(path, "w") as f:
            f.write("{ this is not json")
        is_peak = battery._peak_test(path, "17-20")
        self.assertTrue(is_peak(_dt.datetime(2026, 9, 20, 17, 0)))
        self.assertFalse(is_peak(_dt.datetime(2026, 9, 20, 9, 0)))

    def test_a_malformed_hours_string_still_yields_a_usable_window(self):
        is_peak = battery._peak_test(None, "nonsense")
        self.assertTrue(is_peak(_dt.datetime(2026, 9, 20, 17, 0)))
        self.assertFalse(is_peak(_dt.datetime(2026, 9, 20, 9, 0)))

    def test_the_real_rateplan_is_preferred_over_the_hours(self):
        """Given a tariff, the hours argument must not be what decides."""
        repo = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")
        if not os.path.exists(repo):
            self.skipTest("no config/rateplan.json in this checkout")
        is_peak = battery._peak_test(repo, "00-01")   # deliberately wrong hours
        self.assertTrue(any(is_peak(_dt.datetime(2026, 9, 22, h, 0))
                            for h in range(17, 20)),
                        "the tariff's own peak window should have been used")


class ConfigSnapshotCadence(unittest.TestCase):
    """--config-every is a COUNT for compatibility but must be applied as elapsed time.

    Otherwise speeding the loop to 15 s in the peak window would quietly quadruple the
    number of config reads -- extra device traffic bought by a change that was about
    sampling, not about config.
    """
    def test_the_deployed_settings_still_mean_one_snapshot_an_hour(self):
        self.assertEqual(battery._snap_interval_s(60, 60), 3600)

    def test_the_cadence_does_not_follow_the_fast_loop(self):
        """--fast-interval is not an argument here, and that is the whole point: the
        snapshot cadence is pinned to --interval, so speeding the peak-window loop up
        cannot multiply config reads."""
        self.assertEqual(battery._snap_interval_s(60, 60), 3600)
        self.assertEqual(battery._snap_interval_s(60, 15), 900)

    def test_zero_means_never(self):
        self.assertEqual(battery._snap_interval_s(0, 60), 0)



class FastWindowEligibility(unittest.TestCase):
    """Sampling fast has to follow when the controller can ACT, not just the clock.

    Off-peak compressor cycles can run 3-13 minutes. At 60 s the off-peak
    coverage rule would see one sample of a cycle, or none, and quietly never fire.

    The window is wide because of the load follower, which works the hours this logger used to
    sleep through: its estimator is a quantile over 90 s and its response floor is the
    unit's ~15 s scheduler tick, so on 60 s samples that window holds one or two readings
    and the noise rejection it exists for is fiction. A pack with any headroom at all is
    now reason enough; below that there is nothing either module could do.
    """
    def setUp(self):
        self.peak = lambda now: 17 <= now.hour < 20
        self.fw = battery._FastWindow(self.peak)

    def test_peak_is_always_fast(self):
        self.fw.note(1000, 0.0, 10.0)           # dark, empty pack
        self.assertTrue(self.fw.wanted(_dt.datetime(2026, 9, 20, 17, 0)))

    def test_off_peak_full_pack_in_daylight_is_fast(self):
        self.fw.note(1000, 900.0, 100.0)
        self.assertTrue(self.fw.wanted(_dt.datetime(2026, 9, 20, 15, 0)))

    def test_off_peak_with_a_half_pack_is_fast_for_the_follower(self):
        # Below prepos's 90% off-peak floor, so the old rule said no -- but the follower
        # can still hold a slot here, and this is where most of the bill is.
        self.fw.note(1000, 900.0, 60.0)
        self.assertTrue(self.fw.wanted(_dt.datetime(2026, 9, 20, 15, 0)))

    def test_off_peak_after_dark_is_fast_because_that_is_when_it_works(self):
        self.fw.note(1000, 0.0, 100.0)
        self.assertTrue(self.fw.wanted(_dt.datetime(2026, 9, 20, 23, 0)))

    def test_a_pack_with_no_headroom_is_still_not_fast(self):
        # The guard that survives: at the floor neither module can act, so the extra
        # device reads would buy nothing.
        self.fw.note(1000, 0.0, 20.0)
        self.assertFalse(self.fw.wanted(_dt.datetime(2026, 9, 20, 23, 0)))

    def test_a_throttled_array_does_not_read_as_nightfall(self):
        """At a full pack PV follows the home load: 2 W under 636 W/m2 of sun."""
        self.fw.note(1000, 900.0, 100.0)
        for i in range(10):
            self.fw.note(1000 + 60 * (i + 1), 2.0, 100.0)
        self.assertTrue(self.fw.wanted(_dt.datetime(2026, 9, 20, 15, 0)))

    def test_daylight_does_expire_once_it_is_really_dark(self):
        # Held at a pack too low for the follower branch, so this still tests the
        # DAYLIGHT window rather than being masked by it.
        self.fw.note(1000, 900.0, 22.0)
        self.fw.note(1000 + battery._FAST_DAYLIGHT_LOOKBACK_S + 60, 0.0, 22.0)
        self.assertFalse(self.fw.wanted(_dt.datetime(2026, 9, 20, 22, 0)))

    def test_no_data_yet_is_not_fast(self):
        self.assertFalse(self.fw.wanted(_dt.datetime(2026, 9, 20, 15, 0)))

class PackHealthOnceADay(unittest.TestCase):
    """getDeviceInfo carries the pack's cycle count and state of health. Kept daily, with
    identifiers stripped, so that there is a trend and not one reading."""

    INFO = {"Cmd": 101, "FVer": "FW-TEST-1.0", "HL": 1234567, "FT": 1600000000, "SN": "PC-TEST-0000-0001",
            "DevCode": "SECRET", "Bms": {"Spec": "400V50AH", "Cycles": 123, "Soh": 950,
                                         "Cap": 50, "SN": "BMS-SECRET"}}

    def _db(self):
        import tempfile
        return battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))

    def _lc(self, reply):
        lc = mock.Mock()
        lc.READ_TIMEOUT_S, lc.READ_RETRY_WAIT_S = 3, 3
        lc.call.side_effect = reply if isinstance(reply, Exception) else None
        lc.call.return_value = None if isinstance(reply, Exception) else reply
        return lc

    def test_it_stores_the_reply_without_identifiers(self):
        import copy, json
        db = self._db()
        self.assertEqual(battery.last_info_ts(db), 0.0)
        lc = self._lc(copy.deepcopy(self.INFO))
        with mock.patch("builtins.print"):
            self.assertTrue(battery.snapshot_info(lc, db, ts=1000))
        lc.call.assert_called_once_with(0x65, attempts=3, timeout=3, retry_wait_s=3)
        kind, js = db.execute("SELECT kind, json FROM config_snap WHERE ts=1000").fetchone()
        got = json.loads(js)
        self.assertEqual(kind, "info")
        self.assertEqual((got["Bms"]["Cycles"], got["Bms"]["Soh"], got["Bms"]["Cap"],
                          got["Bms"]["Spec"], got["HL"]), (123, 950, 50, "400V50AH", 1234567))
        self.assertNotIn("SECRET", js)
        self.assertEqual(battery.last_info_ts(db), 1000.0)

    def test_a_silent_unit_a_partial_reply_or_an_error_stores_nothing(self):
        for reply in (None, {}, {"Cmd": 101}, {"Bms": "x"}, OSError("Network is unreachable")):
            db = self._db()
            with mock.patch("builtins.print"):
                self.assertFalse(battery.snapshot_info(self._lc(reply), db, ts=1000))
            self.assertEqual(battery.last_info_ts(db), 0.0)

    def test_it_does_not_disturb_the_hourly_config_rows(self):
        import copy
        db = self._db()
        db.execute("INSERT INTO config_snap (ts, kind, json) VALUES (999, 'config', '{}')")
        with mock.patch("builtins.print"):
            # The same second as the config row: it steps past it, it does not replace it.
            battery.snapshot_info(self._lc(copy.deepcopy(self.INFO)), db, ts=999)
        self.assertEqual([tuple(r) for r in db.execute(
            "SELECT ts, kind FROM config_snap ORDER BY ts")], [(999, "config"), (1000, "info")])
        self.assertEqual(db.execute("SELECT count(*) FROM config_snap WHERE kind='config'")
                         .fetchone()[0], 1)
        self.assertTrue(battery._config_snapped_since(db, 999))
        self.assertFalse(battery._config_snapped_since(db, 1000))   # an info row is not one

    def test_it_is_due_once_a_day_and_the_table_is_what_remembers(self):
        self.assertEqual(battery.INFO_EVERY_S, 86400)
        self.assertEqual(battery.INFO_CMD, 0x65)
        import inspect
        src = inspect.getsource(battery.main)
        self.assertIn("last_info = last_info_ts(db)", src)
        # The sample is taken first; the health read comes after it in the same pass.
        self.assertLess(src.index("log_once(lc, db, snapshot_config=snap)"),
                        src.index("snapshot_info(lc, db, now)"))
        self.assertIn("(now - last_info) >= INFO_EVERY_S and (now - last_info_try) >= "
                      "INFO_RETRY_S", src)


if __name__ == "__main__":
    unittest.main()
