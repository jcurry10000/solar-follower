"""The unit's clock follows daylight saving.

The unit keeps local time as UTC plus its `TimeZone` config field and does not apply
daylight saving itself. After the clocks go back it still holds the summer offset, so its
built-in 17:00-20:00 peak window runs an hour early, and the grid carries the home for the
last hour of the peak at the peak price. Commands must not send a fixed `Timezone`.

What has to be true:
  1. The offset is the one in effect NOW in the unit's own zone (`Location`), so a zone
     with daylight saving changes twice a year and a zone without it never does.
  2. No read, or no `TimeZone` in the read, asks for no write.
  3. A zone the whole-hour field cannot hold is reported and left alone.
  4. The correction rides in the tick's own write, and stops for the day after the cap.
  5. Each command carries this machine's current offset, not a fixed offset.
"""
import datetime as dt, json, os, sys, time, unittest
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.drivers.pomcube import unitclock
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
BERLIN = "Europe/Berlin"


def at(y, mo, d, h=12, mi=0, zone=BERLIN):
    return dt.datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(zone))


class TheOffset(unittest.TestCase):
    def test_berlin_is_plus_1_in_winter_and_plus_2_in_summer(self):
        self.assertEqual(unitclock.offset_hours(BERLIN, at(2027, 1, 15)), 1)
        self.assertEqual(unitclock.offset_hours(BERLIN, at(2026, 7, 15)), 2)

    def test_it_changes_at_the_moment_the_clocks_do(self):
        # 2026-10-25 03:00 CEST = 01:00 UTC; 2027-03-28 02:00 CET = 01:00 UTC.
        self.assertEqual(unitclock.offset_hours(BERLIN, dt.datetime(2026, 10, 25, 0, 59, tzinfo=UTC)), 2)
        self.assertEqual(unitclock.offset_hours(BERLIN, dt.datetime(2026, 10, 25, 1, 0, tzinfo=UTC)), 1)
        self.assertEqual(unitclock.offset_hours(BERLIN, dt.datetime(2027, 3, 28, 0, 59, tzinfo=UTC)), 1)
        self.assertEqual(unitclock.offset_hours(BERLIN, dt.datetime(2027, 3, 28, 1, 0, tzinfo=UTC)), 2)

    def test_a_zone_without_daylight_saving_never_changes(self):
        for when in (at(2027, 1, 15), at(2026, 7, 15)):
            self.assertEqual(unitclock.offset_hours("Asia/Dubai", when), 4)

    def test_the_southern_hemisphere_changes_the_other_way(self):
        self.assertEqual(unitclock.offset_hours("Australia/Sydney", at(2027, 1, 15)), 11)
        self.assertEqual(unitclock.offset_hours("Australia/Sydney", at(2026, 7, 15)), 10)


class TheCorrection(unittest.TestCase):
    NOV = at(2026, 10, 26, 19)            # the first day after the clocks went back
    JUL = at(2027, 7, 1)

    def test_the_unit_as_found_is_corrected_to_plus_1(self):
        cfg = {"TimeZone": 2, "DST": 1, "Location": BERLIN}
        fix, why = unitclock.correction(cfg, self.NOV)
        self.assertEqual(fix, {"TimeZone": 1})
        self.assertIn("2", why)

    def test_and_back_to_plus_2_in_march(self):
        cfg = {"TimeZone": 1, "DST": 1, "Location": BERLIN}
        self.assertEqual(unitclock.correction(cfg, self.JUL)[0], {"TimeZone": 2})

    def test_a_correct_unit_is_left_alone(self):
        self.assertEqual(unitclock.correction({"TimeZone": 1, "Location": BERLIN}, self.NOV),
                         ({}, None))
        self.assertEqual(unitclock.correction({"TimeZone": "1", "Location": BERLIN}, self.NOV),
                         ({}, None))

    def test_no_read_or_no_field_asks_for_nothing(self):
        for cfg in (None, {}, {"Location": BERLIN, "DST": 1}):
            self.assertEqual(unitclock.correction(cfg, self.NOV), ({}, None), cfg)

    def test_a_garbled_value_is_corrected(self):
        # The app's local settings screen would write getRawOffset()/3600 = 1000.
        self.assertEqual(unitclock.correction({"TimeZone": 1000, "Location": BERLIN},
                                              self.NOV)[0], {"TimeZone": 1})

    def test_a_half_hour_zone_is_reported_and_left_alone(self):
        fix, why = unitclock.correction({"TimeZone": 5, "Location": "Asia/Kolkata"},
                                        self.NOV)
        self.assertEqual(fix, {})
        self.assertIn("cannot hold", why)

    def test_no_usable_location_is_never_corrected_from_this_machines_zone(self):
        # A machine left on UTC would have written TimeZone 0 and moved the unit's peak
        # window by several hours.
        for loc in (None, "", "Not/A_Zone"):
            cfg = {"TimeZone": 1}
            if loc is not None:
                cfg["Location"] = loc
            with mock.patch.dict(os.environ, {"TZ": "UTC"}):
                time.tzset()
                fix, why = unitclock.correction(cfg, self.NOV)
            time.tzset()
            self.assertEqual(fix, {}, loc)
            self.assertIn("not correcting", why)


class EachCommand(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = BERLIN
        time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def setUp_location(self, loc):
        unitclock._known["location"] = None
        self.addCleanup(unitclock._known.update, location=None)
        try:
            os.remove(unitclock.LOCATION_PATH)
        except OSError:
            pass
        self.addCleanup(lambda: os.path.exists(unitclock.LOCATION_PATH)
                        and os.remove(unitclock.LOCATION_PATH))
        if loc:
            unitclock.remember_location({"Location": loc})

    def test_the_command_offset_follows_the_units_location_once_read(self):
        self.setUp_location("America/New_York")      # this machine is on Berlin (setUp)
        when = dt.datetime(2027, 1, 15, 20, 0, tzinfo=UTC)
        self.assertEqual(unitclock.command_offset(when), -5)
        unitclock._known["location"] = None          # another process: reads the file
        self.assertEqual(unitclock.command_offset(when), -5)

    def test_an_unknown_location_is_not_remembered(self):
        self.setUp_location(None)
        unitclock.remember_location({"Location": "Not/A_Zone"})
        unitclock.remember_location(None)
        self.assertIsNone(unitclock.known_location())

    def test_the_command_offset_is_this_machines_current_one(self):
        self.setUp_location(None)                    # never read: this machine's zone
        self.assertEqual(unitclock.command_offset(dt.datetime(2027, 1, 15, 20, 0, tzinfo=UTC)), 1)
        self.assertEqual(unitclock.command_offset(dt.datetime(2026, 7, 15, 20, 0, tzinfo=UTC)), 2)

    def test_local_control_sends_it_instead_of_a_fixed_offset(self):
        from solar_follower.drivers.pomcube import protocol as L
        sent = []

        class Sock:
            def __init__(self, *a): pass
            def setsockopt(self, *a): pass
            def bind(self, *a): pass
            def settimeout(self, *a): pass
            def connect(self, *a): pass
            def getsockname(self): return ("127.0.0.1", 0)
            def close(self): pass
            def sendto(self, data, addr): sent.append(json.loads(data))
            def recvfrom(self, n): raise L.socket.timeout()

        lc = L.LocalControl({"POMCUBE_DEV_SN": "x", "POMCUBE_DEV_CODE": "y",
                             "POMCUBE_LOCAL_IP": "127.0.0.1"})
        with mock.patch.object(L.socket, "socket", Sock), \
                mock.patch.object(L._unitclock, "command_offset", return_value=1):
            lc._call_once(0x64, timeout=0.01)
        self.assertEqual(sent[0]["Timezone"], 1)
        lc_fixed = L.LocalControl({"POMCUBE_DEV_SN": "x", "POMCUBE_DEV_CODE": "y",
                                   "POMCUBE_LOCAL_IP": "127.0.0.1"}, tz=3)
        with mock.patch.object(L.socket, "socket", Sock):
            lc_fixed._call_once(0x64, timeout=0.01)
        self.assertEqual(sent[1]["Timezone"], 3)       # an explicit tz is still honoured


class TheStrategyTick(unittest.TestCase):
    """The correction goes out in the tick's ordinary write, and is capped per day."""

    def setUp(self):
        from solar_follower.adaptive import controller
        from test_limiter import NOW
        self.c = controller
        self.NOW = NOW                  # the tick runs at this time; the cap is per day of it
        self._clear()
        self.addCleanup(self._clear)

    def _clear(self):
        try:
            os.remove(self.c.CLOCK_STATE_PATH)
        except OSError:
            pass

    def _run(self, unit_reads, offset=1.0, peak=False, unit=None):
        from test_limiter import _db, steady, POL, NOW
        c = self.c
        self.addCleanup(c._live_floor.update, raw=c._live_floor["raw"])
        self.addCleanup(setattr, c, "_follow_hold", c._follow_hold)
        self.addCleanup(setattr, c, "_export_block", c._export_block)
        c._last_applied.clear()
        self.addCleanup(c._last_applied.clear)
        cfg = {"OnGridLoadDSGSOC": 1000, "OnGridLoadStopDSGSOC": 300, "BMSMaxDSGPower": 6000}
        d = SimpleNamespace(mode="OFFPEAK_SOLAR", reason="r", config=dict(cfg), state={})
        t = SimpleNamespace(soc_pct=90.0, solar_w=0.0)
        ext = SimpleNamespace(solar_forecast_kwh_today=None, hvac_running=False)
        unit = unit or mock.Mock()
        unit.get_config.return_value = None if unit_reads is None else dict(cfg, **unit_reads)
        tariff = mock.Mock()
        tariff.to_rateplan.return_value.is_peak.return_value = peak
        with mock.patch.object(c, "read_telemetry", return_value=(t, "db")), \
                mock.patch.object(c, "log_shadow_modes"), \
                mock.patch.object(c._signals, "build_signals", return_value=ext), \
                mock.patch.object(c.engine, "decide", return_value=d), \
                mock.patch.object(c.lp_live, "lp_decide", return_value=(None, "", None)), \
                mock.patch.object(c.time, "time", lambda: NOW), \
                mock.patch.object(c._unitclock, "offset_hours", return_value=offset), \
                mock.patch("builtins.print"):
            c.tick(_db(steady()), tariff, POL, {}, unit, True, "rule", "off")
        return unit

    def test_the_unit_as_found_is_written_minus_8(self):
        unit = self._run({"TimeZone": 2, "DST": 1, "Location": BERLIN})
        unit.apply_config.assert_called_once_with({"TimeZone": 1})

    def test_a_correct_unit_is_not_written(self):
        self.assertFalse(self._run({"TimeZone": 1, "Location": BERLIN}).apply_config.called)

    def test_it_shares_the_write_with_another_field(self):
        unit = self._run({"TimeZone": 2, "Location": BERLIN, "BMSMaxDSGPower": 12500})
        unit.apply_config.assert_called_once_with({"BMSMaxDSGPower": 6000, "TimeZone": 1})

    def test_a_failed_read_writes_no_clock(self):
        unit = self._run(None)
        for call in unit.apply_config.call_args_list:
            self.assertNotIn("TimeZone", call[0][0])

    def test_a_unit_that_ignores_it_is_tried_three_times_a_day(self):
        writes = 0
        for _ in range(6):
            unit = self._run({"TimeZone": 2, "Location": BERLIN})
            writes += unit.apply_config.called
        self.assertEqual(writes, self.c.CLOCK_MAX_PER_DAY)

    def test_the_cap_survives_a_restart(self):
        for _ in range(self.c.CLOCK_MAX_PER_DAY):
            self._run({"TimeZone": 2, "Location": BERLIN})
        # A new process starts with nothing in memory; the count is on disk.
        self.assertFalse(self._run({"TimeZone": 2, "Location": BERLIN}).apply_config.called)

    def test_a_gated_client_does_not_spend_the_cap(self):
        unit = mock.Mock()
        unit.allow_writes = False
        for _ in range(self.c.CLOCK_MAX_PER_DAY + 1):
            self._run({"TimeZone": 2, "Location": BERLIN}, unit=unit)
        self.assertTrue(self.c.clock_may_correct(self.NOW))

    def test_a_lasting_notice_is_printed_once(self):
        from solar_follower.adaptive import controller as c
        c._clock_said["msg"] = None
        with mock.patch("builtins.print") as p:
            for _ in range(5):
                c._clock_say("no usable Location")
        self.assertEqual(p.call_count, 1)

    def test_never_in_the_peak(self):
        self.assertFalse(self._run({"TimeZone": 2, "Location": BERLIN},
                                   peak=True).apply_config.called)
        self.assertTrue(self.c.clock_may_correct(self.NOW))     # waiting spends nothing

    def test_a_rate_limited_write_does_not_spend_the_cap(self):
        from solar_follower.common.ratelimit import RateLimitExceeded
        unit = mock.Mock()
        unit.apply_config.side_effect = RateLimitExceeded("battery_set_config", 30.0)
        for _ in range(self.c.CLOCK_MAX_PER_DAY + 2):
            self._run({"TimeZone": 2, "Location": BERLIN}, unit=unit)
        self.assertTrue(self.c.clock_may_correct(self.NOW))

    def test_a_lost_ack_does_spend_it(self):
        unit = mock.Mock()
        unit.apply_config.side_effect = RuntimeError("no ack")
        for _ in range(self.c.CLOCK_MAX_PER_DAY):
            with self.assertRaises(RuntimeError):
                self._run({"TimeZone": 2, "Location": BERLIN}, unit=unit)
        self.assertFalse(self.c.clock_may_correct(self.NOW))


if __name__ == "__main__":
    unittest.main()
