"""forecast.py (day-ahead forecast for the live LP) and lp_live.py (LP intent -> device
config, the same translation controller.tick() uses when --strategy lp)."""
import os, sys, sqlite3, tempfile, datetime as dt, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common.rateplan import load_tariff
from solar_follower.common import db as _db
from solar_follower.adaptive.policy import Policy
from solar_follower.adaptive import forecast, lp_live, dispatch

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")


def make_db(path):
    """A few days of a simple, predictable load/solar shape so the learned profile is
    obvious to assert on: flat 1000 W load all day, a clean noon-centered solar bump."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                "load_w REAL, solar_w REAL, grid_w REAL, solar_day REAL)")
    con.execute("CREATE TABLE weather (ts INTEGER PRIMARY KEY, ok INTEGER, "
                "today_radiation_mj REAL, tomorrow_radiation_mj REAL)")
    for day in ("2026-07-20", "2026-07-21", "2026-07-22"):
        base = dt.datetime.strptime(day, "%Y-%m-%d")
        for m in range(0, 1440, 15):
            when = base + dt.timedelta(minutes=m); h = when.hour + when.minute / 60
            solar = max(0.0, 4000.0 * (1 - ((h - 12.0) / 5.0) ** 2)) if 7 <= h <= 17 else 0.0
            con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                        (int(when.timestamp()), 1, 60.0, 1000.0, solar, 1000.0 - solar,
                         solar * 0.25))
        # a same-total-both-fields weather row per day, so day_total_solar_kwh always
        # has a today+tomorrow pair to resolve regardless of which day is "now"
        con.execute("INSERT INTO weather VALUES (?,?,?,?)",
                    (int(base.timestamp()), 1, 26.0, 26.0))
    con.commit(); con.close()


class ForecastSteps(unittest.TestCase):
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db"); make_db(self.dbp)
        self.con = _db.connect(self.dbp)

    def test_load_profile_recovers_the_flat_load(self):
        now = dt.datetime(2026, 7, 23, 6, 0)   # a 4th day, unseen -- pure forecast
        steps = forecast.forecast_steps(self.con, now, horizon_days=1.0)
        self.assertTrue(steps)
        for s in steps:
            self.assertAlmostEqual(s.load_kw, 1.0, delta=0.05)

    def test_solar_shape_peaks_at_noon_and_is_zero_at_night(self):
        now = dt.datetime(2026, 7, 23, 0, 0)
        steps = forecast.forecast_steps(self.con, now, horizon_days=1.0)
        by_ts = {s.ts: s for s in steps}
        noon_ts = int(dt.datetime(2026, 7, 23, 12, 0).timestamp())
        morning_ts = int(dt.datetime(2026, 7, 23, 8, 0).timestamp())
        midnight_ts = int(dt.datetime(2026, 7, 23, 0, 0).timestamp())
        self.assertGreater(by_ts[noon_ts].solar_kw, by_ts[morning_ts].solar_kw)
        self.assertGreater(by_ts[morning_ts].solar_kw, 0.0)
        self.assertEqual(by_ts[midnight_ts].solar_kw, 0.0)
        self.assertEqual(max(s.solar_kw for s in steps), by_ts[noon_ts].solar_kw)

    def test_forecast_total_matches_predict_solar_kwh_for_the_same_radiation(self):
        # solar_shape_by_hour is built to sum to 1, so integrating the forecast steps
        # back up should exactly reproduce whatever predict_solar_kwh(26 MJ) says --
        # the shape only redistributes that total across buckets, never changes it.
        from solar_follower.adaptive import profiles
        expected = profiles.predict_solar_kwh(self.con, 26.0)
        now = dt.datetime(2026, 7, 23, 0, 0)
        steps = forecast.forecast_steps(self.con, now, horizon_days=1.0)
        total_kwh = sum(s.solar_kw * s.dt_h for s in steps)
        self.assertAlmostEqual(total_kwh, expected, delta=0.1)

    def test_empty_db_returns_no_steps(self):
        dbp2 = os.path.join(tempfile.mkdtemp(), "empty.db")
        con2 = sqlite3.connect(dbp2)
        con2.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, "
                     "soc_pct REAL, load_w REAL, solar_w REAL, grid_w REAL, solar_day REAL)")
        con2.commit(); con2.close()
        con2 = _db.connect(dbp2)
        self.assertEqual(forecast.forecast_steps(con2, dt.datetime.now(), 1.0), [])


class ClassifyIntent(unittest.TestCase):
    def test_discharge(self):
        self.assertEqual(lp_live.classify_intent(0.0, 2.0, 0.0), "DISCHARGE")

    def test_grid_charge_well_above_pv(self):
        self.assertEqual(lp_live.classify_intent(3.0, 0.0, 0.5), "GRID-CHARGE")

    def test_pv_charge_within_pv_margin(self):
        self.assertEqual(lp_live.classify_intent(0.4, 0.0, 0.5), "PV-CHARGE")

    def test_hold(self):
        self.assertEqual(lp_live.classify_intent(0.0, 0.0, 0.0), "HOLD")

    def test_discharge_wins_even_if_charge_also_nonzero(self):
        # dispatch.solve never emits both simultaneously (see dispatch.py docstring),
        # but the classifier should still resolve deterministically if it ever did.
        self.assertEqual(lp_live.classify_intent(1.0, 1.0, 0.0), "DISCHARGE")


class IntentToCfg(unittest.TestCase):
    def setUp(self):
        self.pol = Policy(reserve_floor_pct=20, safety_soc_pct=0, full_target_pct=95,
                          low_alarm_pct=15, battery_capacity_kwh=20.0)

    def test_grid_charge_targets_the_planned_soc_and_enables_force_charge(self):
        cfg, reason = lp_live.intent_to_cfg("GRID-CHARGE", soc_pct=40.0,
                                            plan_soc_kwh=16.0, pol=self.pol)  # 80% of 20kWh
        self.assertEqual(cfg["ACDCForceCHGEN"], 1)
        self.assertEqual(cfg["ForceGridCHG_SOC"], cfg["ForceGridStopCHG_SOC"])
        self.assertAlmostEqual(cfg["ForceGridCHG_SOC"] / 10.0, 80.0, delta=0.6)
        self.assertIn("GRID-CHARGE", reason)

    def test_grid_charge_never_targets_above_full_target(self):
        cfg, _ = lp_live.intent_to_cfg("GRID-CHARGE", soc_pct=90.0,
                                       plan_soc_kwh=20.0, pol=self.pol)  # would be 100%
        self.assertLessEqual(cfg["ForceGridCHG_SOC"] / 10.0, self.pol.full_target_pct)

    def test_discharge_floor_never_below_reserve(self):
        # plan_soc_kwh implies 5% -- well below the 20% reserve floor
        cfg, _ = lp_live.intent_to_cfg("DISCHARGE", soc_pct=50.0,
                                       plan_soc_kwh=1.0, pol=self.pol)
        self.assertEqual(cfg["ACDCForceCHGEN"], 0)
        self.assertGreaterEqual(cfg["OnGridLoadStopDSGSOC"] / 10.0, self.pol.reserve_floor_pct)

    def test_pv_charge_matches_offpeak_self_consumption_shape(self):
        cfg, _ = lp_live.intent_to_cfg("PV-CHARGE", soc_pct=50.0,
                                       plan_soc_kwh=None, pol=self.pol)
        self.assertEqual(cfg["ACDCForceCHGEN"], 0)
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(self.pol.reserve_floor_pct * 10))
        self.assertEqual(cfg["OnGridLoadStopDSGSOC"], int(self.pol.reserve_floor_pct * 10))

    def test_hold_pins_the_discharge_floor_at_current_soc(self):
        cfg, reason = lp_live.intent_to_cfg("HOLD", soc_pct=63.0,
                                            plan_soc_kwh=None, pol=self.pol)
        self.assertEqual(cfg["OnGridLoadStopDSGSOC"], int(63.0 * 10))
        self.assertIn("HOLD", reason)

    def test_hold_floor_never_below_reserve_even_if_soc_is(self):
        cfg, _ = lp_live.intent_to_cfg("HOLD", soc_pct=5.0, plan_soc_kwh=None, pol=self.pol)
        self.assertEqual(cfg["OnGridLoadStopDSGSOC"], int(self.pol.reserve_floor_pct * 10))

    def test_every_branch_sets_low_battery_alarm(self):
        for intent in ("GRID-CHARGE", "DISCHARGE", "PV-CHARGE", "HOLD"):
            cfg, _ = lp_live.intent_to_cfg(intent, soc_pct=50.0, plan_soc_kwh=10.0,
                                           pol=self.pol)
            self.assertEqual(cfg["LowBatterySoc"], int(self.pol.low_alarm_pct * 10))


@unittest.skipUnless(dispatch.HAVE_SOLVER, "scipy not installed")
class LpDecideSmoke(unittest.TestCase):
    """End-to-end: forecast -> solve -> classify -> cfg, against a throwaway DB, no
    real device involved."""
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db"); make_db(self.dbp)
        self.con = _db.connect(self.dbp)
        self.tariff = load_tariff(RATE)
        self.pol = Policy(reserve_floor_pct=15, safety_soc_pct=0, full_target_pct=95,
                          battery_capacity_kwh=20.0, charge_power_kw=6.5)

    def test_returns_a_config_and_a_recognized_intent(self):
        now = dt.datetime(2026, 7, 23, 18, 0)   # evening, some real load, no solar
        cfg, reason, intent = lp_live.lp_decide(self.con, self.tariff, self.pol, now,
                                                soc_pct=70.0)
        self.assertIsNotNone(cfg, reason)
        self.assertIn(intent, ("DISCHARGE", "GRID-CHARGE", "PV-CHARGE", "HOLD"))
        self.assertIn("LowBatterySoc", cfg)

    def test_falls_back_gracefully_with_no_logged_history(self):
        dbp2 = os.path.join(tempfile.mkdtemp(), "empty.db")
        con2 = sqlite3.connect(dbp2)
        con2.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, "
                     "soc_pct REAL, load_w REAL, solar_w REAL, grid_w REAL, solar_day REAL)")
        con2.commit(); con2.close()
        con2 = _db.connect(dbp2)
        cfg, reason, intent = lp_live.lp_decide(con2, self.tariff, self.pol,
                                                dt.datetime.now(), soc_pct=50.0)
        self.assertIsNone(cfg)
        self.assertIsNone(intent)
        self.assertIn("not enough logged history", reason)


if __name__ == "__main__":
    unittest.main()
