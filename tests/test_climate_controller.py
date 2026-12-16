"""Offline tests for the climate shadow controller's DB-facing helpers -- a real temp
SQLite DB, no network, no ecobee/device I/O (mirrors test_ecobee.py's end-to-end style)."""
import os, sqlite3, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.climate import controller as C
from solar_follower.climate.policy import ClimatePolicy
from solar_follower.climate.engine import EnergySignals, HoldDecision


def _make_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE sensors (ts INTEGER, sensor_id TEXT, name TEXT, type TEXT, "
               "occupied INTEGER, temp_f REAL, PRIMARY KEY (ts, sensor_id))")
    con.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER, indoor_f REAL, "
               "desired_heat_f REAL, desired_cool_f REAL, hvac_mode TEXT, "
               "any_occupied INTEGER, occupied_count INTEGER)")
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
               "solar_w REAL, load_w REAL)")
    con.commit()
    return con


class TestLatestSensorReadings(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_returns_only_latest_batch(self):
        self.con.execute("INSERT INTO sensors VALUES (100, 's1', 'Old Room', 'x', 0, 70.0)")
        self.con.execute("INSERT INTO sensors VALUES (200, 's1', 'Living Room', 'x', 1, 74.0)")
        self.con.execute("INSERT INTO sensors VALUES (200, 's2', 'Office', 'x', 0, 71.0)")
        self.con.commit()
        out = C.latest_sensor_readings(self.con, now_ts=260)
        self.assertEqual({r.name for r in out}, {"Living Room", "Office"})
        self.assertAlmostEqual(out[0].age_min, 1.0, places=3)

    def test_empty_table_returns_empty_list(self):
        self.assertEqual(C.latest_sensor_readings(self.con, now_ts=100), [])


class TestMinutesSinceOccupied(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_never_occupied_returns_sentinel(self):
        self.con.execute("INSERT INTO sensors VALUES (100, 's1', 'Room', 'x', 0, 70.0)")
        self.con.commit()
        self.assertGreater(C.minutes_since_any_occupied(self.con, now_ts=200), 1000)

    def test_computes_minutes_since_last_occupied(self):
        self.con.execute("INSERT INTO sensors VALUES (100, 's1', 'Room', 'x', 1, 70.0)")
        self.con.execute("INSERT INTO sensors VALUES (400, 's1', 'Room', 'x', 0, 70.0)")
        self.con.commit()
        self.assertAlmostEqual(C.minutes_since_any_occupied(self.con, now_ts=700), 10.0, places=3)


class TestEnergySignals(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_none_tariff_and_empty_samples_all_none(self):
        import datetime as dt
        sig = C.build_energy_signals(self.con, None, dt.datetime(2026, 8, 25, 17, 0))
        self.assertEqual((sig.on_peak, sig.minutes_to_peak, sig.battery_soc_pct,
                         sig.solar_surplus_w), (None, None, None, None))

    def test_soc_and_surplus_from_latest_sample(self):
        import datetime as dt
        self.con.execute("INSERT INTO samples VALUES (100, 1, 62.5, 900, 400)")
        self.con.commit()
        sig = C.build_energy_signals(self.con, None, dt.datetime(2026, 8, 25, 12, 0))
        self.assertEqual(sig.battery_soc_pct, 62.5)
        self.assertEqual(sig.solar_surplus_w, 500)


class TestRecordDecision(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_records_a_real_decision(self):
        d = HoldDecision(cool_f=75.0, heat_f=68.0, hold_type="nextTransition", reason="occupied")
        C.record_decision(self.con, 100, d, {"desired_cool_f": 78.0, "desired_heat_f": 66.0,
                                             "occupied_count": 2}, True, wrote=False)
        row = self.con.execute("SELECT * FROM climate_eval WHERE ts=100").fetchone()
        self.assertEqual((row["cool_f"], row["actual_cool_f"], row["on_peak"], row["wrote"]),
                         (75.0, 78.0, 1, 0))

    def test_records_no_change_as_none_reason(self):
        C.record_decision(self.con, 100, None, {}, None, wrote=False)
        row = self.con.execute("SELECT * FROM climate_eval WHERE ts=100").fetchone()
        self.assertEqual(row["reason"], "no change")
        self.assertIsNone(row["on_peak"])


class TestTickIntegration(unittest.TestCase):
    """tick() end-to-end against the temp DB, no network (live=False -> no ecobee call)."""
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_shadow_tick_never_calls_ecobee(self):
        self.con.execute("INSERT INTO sensors VALUES (?, 's1', 'Living Room', 'x', 1, 80.0)",
                         (int(__import__("time").time()),))
        self.con.execute("INSERT INTO hvac (ts, ok, desired_heat_f, desired_cool_f) "
                         "VALUES (1, 1, 68.0, 74.0)")
        self.con.commit()
        with mock.patch("solar_follower.logger.ecobee.set_hold") as m:
            d = C.tick(self.con, ClimatePolicy(), None, live=False, ecobee_token=None,
                      last_decision=None)
            m.assert_not_called()
        self.assertIsNotNone(d)
        row = self.con.execute("SELECT wrote FROM climate_eval").fetchone()
        self.assertEqual(row["wrote"], 0)

    def test_live_rate_limit_exceeded_is_caught_not_raised(self):
        from solar_follower.common.ratelimit import RateLimitExceeded
        self.con.execute("INSERT INTO sensors VALUES (?, 's1', 'Living Room', 'x', 1, 80.0)",
                         (int(__import__("time").time()),))
        self.con.commit()
        with mock.patch("solar_follower.logger.ecobee._access_token", return_value="tok"), \
             mock.patch("solar_follower.logger.ecobee.set_hold",
                       side_effect=RateLimitExceeded("ecobee_write", 30)):
            d = C.tick(self.con, ClimatePolicy(), None, live=True, ecobee_token="unused",
                      last_decision=None)   # must not raise
        self.assertIsNotNone(d)
        row = self.con.execute("SELECT wrote FROM climate_eval").fetchone()
        self.assertEqual(row["wrote"], 0)   # rate-limited -> did not actually write

    def test_no_sensor_data_records_no_change(self):
        d = C.tick(self.con, ClimatePolicy(), None, live=False, ecobee_token=None,
                  last_decision=None)
        self.assertIsNone(d)
        row = self.con.execute("SELECT reason FROM climate_eval").fetchone()
        self.assertEqual(row["reason"], "no change")


if __name__ == "__main__":
    unittest.main()
