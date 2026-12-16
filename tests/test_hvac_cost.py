"""Offline tests for the empirical HVAC cost estimator -- synthetic hvac/samples rows
in a temp SQLite DB, a synthetic Tariff, no network."""
import datetime as dt, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.climate import hvac_cost as H
from solar_follower.common.rateplan import Tariff, RateSeason, RateWindow

FLAT_TARIFF = Tariff(seasons=[RateSeason("annual", "01-01", "12-31", [
    RateWindow(17, 20, 0.60, "on-peak", days="all", peak=True),
    RateWindow(0, 17, 0.20, "off-peak", days="all", peak=False),
    RateWindow(20, 24, 0.20, "off-peak", days="all", peak=False),
])])


def _make_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER, heat_on REAL, "
               "cool_on REAL, fan_on REAL)")
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, load_w REAL)")
    con.commit()
    return con


class TestLoadDeltas(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def _insert(self, ts, heat, cool, fan, load_w):
        self.con.execute("INSERT INTO hvac VALUES (?,1,?,?,?)", (ts, heat, cool, fan))
        self.con.execute("INSERT INTO samples VALUES (?,1,?)", (ts, load_w))

    def test_cool_delta_matches_synthetic_gap(self):
        for i in range(10):
            self._insert(i * 300, 0, 0, 0, 500)       # off: 500W
        for i in range(10, 20):
            self._insert(i * 300, 0, 1, 1, 3500)      # cooling: 3500W
        self.con.commit()
        out = H.load_deltas(self.con)
        self.assertAlmostEqual(out["off"]["avg_w"], 500, places=3)
        self.assertAlmostEqual(out["cool"]["avg_w"], 3500, places=3)
        self.assertAlmostEqual(out["delta_w"]["cool"], 3000, places=3)
        self.assertEqual(out["off"]["n"], 10)
        self.assertEqual(out["cool"]["n"], 10)

    def test_no_off_samples_gives_none_delta(self):
        self._insert(0, 0, 1, 1, 3500)
        self.con.commit()
        out = H.load_deltas(self.con)
        self.assertIsNone(out["delta_w"]["cool"])
        self.assertIsNone(out["off"]["avg_w"])

    def test_missing_load_w_is_skipped_not_zero(self):
        self.con.execute("INSERT INTO hvac VALUES (0,1,0,0,0)")
        self.con.execute("INSERT INTO samples VALUES (0,1,NULL)")
        self.con.commit()
        out = H.load_deltas(self.con)
        self.assertEqual(out["off"]["n"], 0)

    def test_heat_and_fan_only_buckets_independent(self):
        self._insert(0, 0, 0, 0, 500)     # off
        self._insert(300, 1, 0, 1, 2500)  # heat
        self._insert(600, 0, 0, 1, 700)   # fan only
        self.con.commit()
        out = H.load_deltas(self.con)
        self.assertAlmostEqual(out["delta_w"]["heat"], 2000, places=3)
        self.assertAlmostEqual(out["delta_w"]["fan_only"], 200, places=3)


class TestEstimateCost(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.path)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def _insert(self, ts, heat, cool, fan, load_w):
        self.con.execute("INSERT INTO hvac VALUES (?,1,?,?,?)", (ts, heat, cool, fan))
        self.con.execute("INSERT INTO samples VALUES (?,1,?)", (ts, load_w))

    def test_prices_cool_runtime_at_the_active_tariff_window(self):
        # baseline off samples, then a 1-hour block of cooling squarely inside the peak window.
        # cap_gap_s raised so this clean 1h synthetic interval isn't itself clipped by
        # the (realistic, for real ~5min ecobee polling) default gap cap -- capping
        # behavior has its own dedicated test below.
        base = int(dt.datetime(2026, 7, 1, 0, 0).timestamp())
        for i in range(4):
            self._insert(base + i * 900, 0, 0, 0, 500)          # midnight-ish, off
        peak_start = int(dt.datetime(2026, 7, 1, 17, 0).timestamp())
        self._insert(peak_start, 0, 1, 1, 3500)                  # 5:00pm cooling
        self._insert(peak_start + 3600, 0, 0, 0, 500)            # 6:00pm off (closes interval)
        self.con.commit()
        out = H.estimate_cost(self.con, FLAT_TARIFF, cap_gap_s=7200)
        # delta = 3000W over 1h = 3.0 kWh, at $0.60/kWh on-peak (+0 nbc/tax in this tariff)
        self.assertAlmostEqual(out["kwh_by_label"]["on-peak"], 3.0, places=2)
        self.assertAlmostEqual(out["cost_by_label"]["on-peak"], 1.80, places=2)
        self.assertNotIn("off-peak", out["kwh_by_label"])

    def test_off_peak_runtime_priced_cheaper(self):
        base = int(dt.datetime(2026, 7, 1, 0, 0).timestamp())
        for i in range(4):
            self._insert(base + i * 900, 0, 0, 0, 500)
        off_peak_hour = int(dt.datetime(2026, 7, 1, 1, 0).timestamp())
        self._insert(off_peak_hour, 0, 1, 1, 3500)     # 01:00 -> off-peak hour
        self._insert(off_peak_hour + 3600, 0, 0, 0, 500)
        self.con.commit()
        out = H.estimate_cost(self.con, FLAT_TARIFF, cap_gap_s=7200)
        self.assertAlmostEqual(out["kwh_by_label"]["off-peak"], 3.0, places=2)
        self.assertAlmostEqual(out["cost_by_label"]["off-peak"], 0.60, places=2)

    def test_gap_capped_not_misattributed(self):
        self._insert(0, 0, 0, 0, 500)
        self._insert(300, 0, 1, 1, 3500)
        self._insert(300 + 100_000, 0, 0, 0, 500)   # huge gap after -- must be capped
        self.con.commit()
        out = H.estimate_cost(self.con, FLAT_TARIFF, cap_gap_s=900)
        # capped to 900s = 0.25h * 3000W = 0.75 kWh, NOT ~27 kWh from the raw gap
        self.assertAlmostEqual(out["total_kwh"], 0.75, places=2)

    def test_no_tariff_labels_as_unknown(self):
        self._insert(0, 0, 0, 0, 500)
        self._insert(300, 0, 1, 1, 3500)
        self._insert(600, 0, 0, 0, 500)
        self.con.commit()
        out = H.estimate_cost(self.con, None)
        self.assertIn("unknown", out["kwh_by_label"])
        self.assertEqual(out["cost_by_label"]["unknown"], 0.0)

    def test_zero_or_negative_delta_contributes_nothing(self):
        self._insert(0, 0, 0, 0, 500)      # off baseline
        self._insert(300, 0, 1, 1, 400)    # "cooling" reading LOWER than off (noise) -> skip
        self._insert(600, 0, 0, 0, 500)
        self.con.commit()
        out = H.estimate_cost(self.con, FLAT_TARIFF)
        self.assertEqual(out["total_kwh"], 0.0)


class TestFormatReport(unittest.TestCase):
    def test_flags_low_confidence(self):
        deltas = {"off": {"avg_w": 500, "n": 2}, "cool": {"avg_w": 3500, "n": 2},
                 "heat": {"avg_w": None, "n": 0}, "fan_only": {"avg_w": None, "n": 0},
                 "delta_w": {"cool": 3000, "heat": None, "fan_only": None}}
        cost = {"kwh_by_label": {}, "cost_by_label": {}, "total_kwh": 0.0,
               "total_cost": 0.0, "kwh_by_mode": {"cool": 0.0, "heat": 0.0, "fan_only": 0.0}}
        msg = H.format_report(deltas, cost, days=0.1)
        self.assertIn("low", msg.lower())

    def test_no_off_samples_reported_plainly(self):
        deltas = {"off": {"avg_w": None, "n": 0}, "cool": {"avg_w": 3500, "n": 5},
                 "heat": {"avg_w": None, "n": 0}, "fan_only": {"avg_w": None, "n": 0},
                 "delta_w": {"cool": None, "heat": None, "fan_only": None}}
        cost = {"kwh_by_label": {}, "cost_by_label": {}, "total_kwh": 0.0,
               "total_cost": 0.0, "kwh_by_mode": {"cool": 0.0, "heat": 0.0, "fan_only": 0.0}}
        msg = H.format_report(deltas, cost, days=1.0)
        self.assertIn("no off baseline", msg)


if __name__ == "__main__":
    unittest.main()
