"""The scoring fixes, pinned.

Four separate things were making the tournament say something other than what the data
said, and each is cheap to reintroduce:

  1. `cost.energy_only` -- ACTUAL was priced as a full bill (fixed daily charge, monthly
     credit) and compared against energy-only simulations, inflating every "saves $X vs
     actual" by that difference.
  2. residual value -- charge left in the pack was credited at what it COST to buy
     including round-trip losses, which made the credit exactly equal the purchase price
     of a stored kWh and hoarding therefore free. The tournament could not see a strategy
     over-buying 40 kWh.
  3. per-day attribution -- daily rows carried energy cost only, so a day was charged for
     banking cheap energy and refunded nothing for spending it. The daily winner flipped
     strategy almost at random while the span ranking never moved.
  4. `db.db_path` -- ACTUAL was always priced from the DEFAULT database no matter which
     one the caller passed in.
"""
import datetime as dt, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.common.rateplan import Tariff, RateSeason, RateWindow
from solar_follower.common import db as _db
from solar_follower.adaptive import cost, planner, simulate
from solar_follower.adaptive.policy import Policy


def _tariff():
    summer = RateSeason("summer", "01-01", "12-31", [
        RateWindow(17, 20, 0.60, "on-peak", peak=True, export_price=0.10),
        RateWindow(0, 17, 0.20, "off-peak", peak=False, export_price=0.10),
        RateWindow(20, 24, 0.20, "off-peak", peak=False, export_price=0.10)])
    return Tariff(name="t", seasons=[summer], nbc_per_kwh=0.05, tax_frac=0.10,
                  fixed_daily=1.00, monthly_credit=30.0)


def _make_db(path, days=3, load_w=2500.0, solar_w=500.0, grid_w=2000.0):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER, ok INTEGER, soc_pct REAL, grid_w REAL,"
                " solar_w REAL, load_w REAL, solar_day REAL)")
    start = dt.datetime(2026, 7, 6)          # a Monday
    for d in range(days):
        for m in range(0, 1440, 5):
            when = start + dt.timedelta(days=d, minutes=m)
            sun = solar_w if 9 <= when.hour < 15 else 0.0
            con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                        (int(when.timestamp()), 1, 60.0, grid_w, sun, load_w, sun * 6))
    con.commit(); con.close()


class EnergyOnlyBill(unittest.TestCase):
    def test_excludes_fixed_and_monthly_lines(self):
        t = _tariff()
        b = cost.Buckets(import_kwh={"on-peak": 10.0}, export_kwh={}, days=30.0)
        full = cost.estimate_bill(t, b)
        energy = cost.energy_only(t, b)
        self.assertAlmostEqual(energy, 10.0 * (0.60 + 0.05) * 1.10, places=6)
        # the full bill differs by exactly the two flat lines, grossed up by tax
        self.assertAlmostEqual(full["total"] - energy,
                               (30.0 * 1.00 - 30.0) * 1.10, places=4)

    def test_matches_price_trace_on_the_same_flow(self):
        """The whole point: ACTUAL and a simulated strategy must be priced alike."""
        t = _tariff()
        when = dt.datetime(2026, 7, 6, 17, 0)
        trace = [{"ts": int(when.timestamp()), "grid_kwh": 4.0}]
        cost.price_trace(trace, t)
        b = cost.Buckets(); b.add(t, when, 4.0, 0.0)
        self.assertAlmostEqual(trace[0]["cost"], cost.energy_only(t, b), places=6)


class ResidualValue(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbp = os.path.join(self.dir, "d.db")
        _make_db(self.dbp)
        self.con = _db.connect(self.dbp)
        self.t = _tariff()
        self.pol = Policy(battery_capacity_kwh=20.0, charge_derate=0.8,
                          reserve_floor_pct=15, peak_target_floor_pct=15,
                          full_target_pct=95, safety_soc_pct=0)

    def test_credit_is_the_saving_not_the_purchase_price(self):
        """A stored kWh is worth what it will displace, not what it cost to put there.

        Crediting the purchase price (cheapest import / charge_derate) refunds the
        round-trip losses too, and on this tariff that made the credit exactly equal the
        cost of buying a stored kWh -- so over-buying was free and invisible.
        """
        r = planner.compare_span(self.con, self.t, self.pol, "2026-07-06", "2026-07-08",
                                 with_forecast_lp=False)
        cheapest_import = (0.20 + 0.05) * 1.10
        self.assertAlmostEqual(r["residual_value_per_kwh"], cheapest_import, places=4)
        # strictly less than the cost of putting it there -> hoarding costs something
        self.assertLess(r["residual_value_per_kwh"], cheapest_import / self.pol.charge_derate)

    def test_adjusted_cost_is_energy_less_the_credit(self):
        r = planner.compare_span(self.con, self.t, self.pol, "2026-07-06", "2026-07-08",
                                 with_forecast_lp=False)
        for name, v in r["strategies"].items():
            with self.subTest(strategy=name):
                self.assertAlmostEqual(v["adjusted_cost"],
                                       v["energy_cost"] - v["residual_credit"], places=2)

    def test_per_day_credits_sum_to_the_span_credit(self):
        """Per-day attribution must partition the span, not invent or lose money."""
        r = planner.compare_span(self.con, self.t, self.pol, "2026-07-06", "2026-07-08",
                                 with_forecast_lp=False)
        for name, v in r["strategies"].items():
            with self.subTest(strategy=name):
                self.assertAlmostEqual(sum(v["by_day_residual"].values()),
                                       v["residual_credit"], places=2)
                self.assertAlmostEqual(sum(v["by_day_adjusted"].values()),
                                       v["adjusted_cost"], places=2)
                self.assertAlmostEqual(sum(v["by_day"].values()),
                                       v["energy_cost"], places=2)


class ActualComesFromTheGivenDatabase(unittest.TestCase):
    def test_db_path_round_trips(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "x.db")
        _make_db(p, days=1)
        self.assertEqual(_db.db_path(_db.connect(p)), p)

    def test_actual_is_priced_from_the_caller_s_database(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "x.db")
        # 2000 W of import, 24 h/day, 3 days -> 144 kWh, all of it off-peak except the peak window
        _make_db(p, days=3)
        con = _db.connect(p)
        t = _tariff()
        pol = Policy(battery_capacity_kwh=20.0, reserve_floor_pct=15,
                     peak_target_floor_pct=15, full_target_pct=95, safety_soc_pct=0)
        r = planner.compare_span(con, t, pol, "2026-07-06", "2026-07-08",
                                 with_forecast_lp=False)
        self.assertIsNotNone(r["actual"])
        # 2 kW for ~3 days; the exact figure depends on the trailing sample, so assert the
        # magnitude rather than a brittle constant -- the point is it is NOT the default db
        self.assertGreater(r["actual"]["import_kwh"], 100.0)
        self.assertLess(r["actual"]["import_kwh"], 160.0)
        self.assertIsNotNone(r.get("fixed_charges"))


class Fidelity(unittest.TestCase):
    def test_counts_distinct_minutes_not_samples(self):
        base = dt.datetime(2026, 7, 6, 17, 0)
        # ten retries inside ONE minute must not read as ten minutes of coverage
        rows = [{"ts": int(base.timestamp()) + i} for i in range(10)]
        f = planner.day_fidelity(rows)["2026-07-06"]
        self.assertAlmostEqual(f["peak_cov_pct"], round(100.0 / 180.0, 1), places=3)
        self.assertFalse(f["high_fidelity"])

    def test_a_fully_logged_peak_window_is_high_fidelity(self):
        base = dt.datetime(2026, 7, 6, 17, 0)
        rows = [{"ts": int((base + dt.timedelta(minutes=i)).timestamp())} for i in range(180)]
        f = planner.day_fidelity(rows)["2026-07-06"]
        self.assertEqual(f["peak_cov_pct"], 100.0)
        self.assertTrue(f["high_fidelity"])


if __name__ == "__main__":
    unittest.main()


class EvalOffTheTickLoop(unittest.TestCase):
    """A re-score is minutes of solver time; the control loop must not wait for it.

    Scoring is evidence gathering, control is the job -- and once --strategy lp goes
    live, an inline re-score is tens of minutes in which nothing polls the battery or
    decides anything.
    """

    def setUp(self):
        from solar_follower.adaptive import controller
        self.controller = controller
        controller._eval_thread = None
        self.dir = tempfile.mkdtemp()
        self.dbp = os.path.join(self.dir, "d.db")
        _make_db(self.dbp)
        self.t = _tariff()
        self.pol = Policy(battery_capacity_kwh=20.0, reserve_floor_pct=15,
                          peak_target_floor_pct=15, full_target_pct=95, safety_soc_pct=0)

    def test_returns_immediately_and_scores_in_the_background(self):
        import time as _t
        t0 = _t.time()
        started = self.controller.start_eval_thread(self.dbp, self.t, self.pol, {})
        self.assertTrue(started)
        self.assertLess(_t.time() - t0, 2.0, "start_eval_thread must not block the loop")
        self.controller._eval_thread.join(timeout=120)
        self.assertFalse(self.controller._eval_thread.is_alive())
        con = _db.connect(self.dbp)
        self.assertTrue(_db.has_table(con, "strategy_eval"))

    def test_a_second_run_is_skipped_while_one_is_in_flight(self):
        """Never pile a second solver onto a small machine already running several services."""
        class _Busy:
            def is_alive(self):
                return True
        self.controller._eval_thread = _Busy()
        self.assertFalse(self.controller.start_eval_thread(self.dbp, self.t, self.pol, {}))

    def test_a_failing_score_does_not_escape_the_thread(self):
        """A backtest that cannot score is a gap in the evidence, never a reason to stop
        controlling the battery."""
        self.controller._eval_thread = None
        started = self.controller.start_eval_thread(os.path.join(self.dir, "nope.db"),
                                                    self.t, self.pol, {})
        self.assertTrue(started)
        self.controller._eval_thread.join(timeout=30)
        self.assertFalse(self.controller._eval_thread.is_alive())


class EvalWindowIsBounded(unittest.TestCase):
    def test_max_days_caps_the_scored_span(self):
        """The scored block grows with history; the tick loop's exposure must not."""
        from solar_follower.adaptive import controller
        d = tempfile.mkdtemp(); p = os.path.join(d, "d.db")
        _make_db(p, days=8)
        con = _db.connect(p)
        t = _tariff()
        pol = Policy(battery_capacity_kwh=20.0, reserve_floor_pct=15,
                     peak_target_floor_pct=15, full_target_pct=95, safety_soc_pct=0)
        n_all = controller.evaluate_days(con, t, pol, {}, min_samples=1, max_days=None)
        n_cap = controller.evaluate_days(con, t, pol, {}, min_samples=1, max_days=3)
        self.assertGreater(n_all, n_cap)
        self.assertLessEqual(n_cap, 3)
