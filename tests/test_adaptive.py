"""Offline tests for the adaptive layer: simulator, strategy tournament, guardrails."""
import os, sys, sqlite3, tempfile, datetime as dt, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.common.rateplan import load_tariff
from solar_follower.adaptive.policy import Policy
from solar_follower.adaptive import simulate, planner, profiles, controller
from solar_follower.common import db as _db

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")

def make_day_db(path, day="2026-07-22"):
    """A summer weekday: high morning load, modest midday solar, big peak-window load.
    Baseline drains the pack in the morning; the TOU rule holds it for peak."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, load_w REAL, "
                "solar_w REAL, grid_w REAL, solar_day REAL)")
    base = dt.datetime.strptime(day, "%Y-%m-%d")
    for step in range(96):                       # 15-min steps
        when = base + dt.timedelta(minutes=15 * step)
        h = when.hour
        if 8 <= h < 17:
            load, solar = 1000.0, 1500.0         # midday: small surplus
        elif 17 <= h < 20:
            load, solar = 3000.0, 0.0            # peak: heavy load, no sun
        else:
            load, solar = 1000.0, 0.0            # off-peak night/morning
        ts = int(when.timestamp())
        con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)",
                    (ts, 1, load, solar, load - solar, solar * 0.25))
    con.commit(); con.close()

class Simulator(unittest.TestCase):
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db")
        make_day_db(self.dbp)
        self.t = load_tariff(RATE)
        self.pol = Policy(reserve_floor_pct=15, peak_target_floor_pct=15,
                          full_target_pct=95, safety_soc_pct=0, battery_capacity_kwh=20.0)

    def test_rule_beats_self_consumption_and_planner_best(self):
        """`self_consumption` is a candidate policy, not the yardstick -- the yardstick is
        the ACTUAL measured bill (see planner.compare_span). This only asserts the ordering
        between the three simulated policies."""
        r = planner.compare_day(_db.connect(self.dbp), self.t, self.pol, "2026-07-22")
        s = r["strategies"]
        self.assertLessEqual(s["rule"]["cost"], s["self_consumption"]["cost"] + 1e-6)
        self.assertLessEqual(s["planner"]["cost"], s["rule"]["cost"] + 1e-6)
        # `lp` joins the field whenever scipy is importable, and it should never lose to
        # a heuristic on a single day it can see end to end -- so the assertion is on the
        # ordering of the three heuristics, plus "no heuristic beats the optimum".
        self.assertIn(r["winner"], ("rule", "planner", "lp"))
        if "lp" in s:
            self.assertLessEqual(s["lp"]["cost"], s["planner"]["cost"] + 1e-6)

    def test_sim_conserves_and_respects_floor(self):
        rows = _db.samples(_db.connect(self.dbp))
        res = simulate.run(rows, self.t, self.pol, "rule", start_soc_pct=50)
        self.assertGreaterEqual(res.min_soc_pct, -0.1)     # never below 0
        self.assertLessEqual(res.end_soc_pct, 95.1)        # never above ceiling

class Guardrails(unittest.TestCase):
    def test_clamp_floor_ceiling_safety(self):
        pol = Policy(reserve_floor_pct=15, full_target_pct=95, safety_soc_pct=0)
        cfg = {"ACDCStopCHGSOC": 50, "OnGridLoadStopDSGSOC": 100,  # below 15% floor (150)
               "ForceGridStopCHG_SOC": 1000}                       # above 95% ceiling (950)
        out, notes = controller.clamp_cfg(cfg, pol)
        self.assertEqual(out["ACDCStopCHGSOC"], 150)
        self.assertEqual(out["OnGridLoadStopDSGSOC"], 150)
        self.assertEqual(out["ForceGridStopCHG_SOC"], 950)
        self.assertTrue(notes)

class Profiles(unittest.TestCase):
    def test_load_profile(self):
        dbp = os.path.join(tempfile.mkdtemp(), "d.db"); make_day_db(dbp)
        prof = profiles.load_profile(_db.connect(dbp))
        self.assertAlmostEqual(prof[(True, 17)], 3000.0, delta=1)   # weekday 5pm = peak load

if __name__ == "__main__":
    unittest.main()
