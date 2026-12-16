"""The LP as a receding-horizon controller executed by INTENT must beat both the heuristic
planner and its own open-loop trajectory replay. Needs scipy (skipped when scipy is not installed)."""
import os, sys, sqlite3, tempfile, datetime as dt, random, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common.rateplan import load_tariff
from solar_follower.common import db as _db
from solar_follower.adaptive.policy import Policy
from solar_follower.adaptive import simulate, planner, dispatch, cost

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")


def make_db(path, days=("2026-07-21", "2026-07-22", "2026-07-23"), seed=7):
    """Summer days with a noisy minute-level load: the noise is the point -- a 15-min
    mean trajectory cannot track it, an intent can."""
    rnd = random.Random(seed)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                "load_w REAL, solar_w REAL, grid_w REAL, solar_day REAL)")
    for day in days:
        base = dt.datetime.strptime(day, "%Y-%m-%d")
        for m in range(0, 1440, 1):
            when = base + dt.timedelta(minutes=m); h = when.hour + when.minute / 60
            solar = max(0.0, 6000.0 * (1 - ((h - 12.5) / 5.5) ** 2)) if 7 <= h <= 18 else 0.0
            if 17 <= h < 20:
                load = 2500.0 + rnd.choice([-1500, -800, 0, 800, 2500, 4000])
            elif 6 <= h < 16:
                load = 1200.0 + rnd.choice([-600, 0, 600, 1800])
            else:
                load = 700.0 + rnd.choice([-300, 0, 300])
            load = max(150.0, load)
            con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                        (int(when.timestamp()), 1, 60.0, load, solar, load - solar, solar * 0.25))
    con.commit(); con.close()


@unittest.skipUnless(dispatch.HAVE_SOLVER, "scipy not installed")
class LpAsController(unittest.TestCase):
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db"); make_db(self.dbp)
        self.con = _db.connect(self.dbp); self.tariff = load_tariff(RATE)
        self.pol = Policy(reserve_floor_pct=15, peak_target_floor_pct=15, full_target_pct=95,
                          safety_soc_pct=0, battery_capacity_kwh=20.0, charge_power_kw=6.5)
        lo, _ = planner._day_bounds("2026-07-21"); _, hi = planner._day_bounds("2026-07-23")
        self.rows = _db.samples(self.con, lo, hi)

    def _score(self, tr):
        cost.price_trace(tr, self.tariff, {}); return sum(r["cost"] for r in tr)

    def test_mpc_intent_beats_planner_and_trajectory_replay(self):
        r = planner.compare_span(self.con, self.tariff, self.pol, "2026-07-21", "2026-07-23",
                                 start_soc_pct=60.0)
        s = r["strategies"]
        self.assertIn("lp", s)
        self.assertLess(s["lp"]["adjusted_cost"], s["planner"]["adjusted_cost"])
        self.assertLess(s["lp"]["adjusted_cost"], s["rule"]["adjusted_cost"])
        # Three cloudless days with a small load are the one case plain self-consumption
        # is already near-optimal (nothing to arbitrage); the LP must land within a few
        # percent of it there, while beating it by ~25% on the real logged block.
        self.assertLess(s["lp"]["adjusted_cost"], 1.10 * s["self_consumption"]["adjusted_cost"])
        # the old open-loop replay of a one-shot plan, scored the same way
        steps = dispatch.steps_from_samples(self.rows)
        plan = dispatch.solve(steps, self.tariff, self.pol, soc0_kwh=0.6 * 20.0)
        tr = []
        simulate.run(self.rows, self.tariff, self.pol,
                     simulate.schedule_strategy(plan.as_schedule(), 900), start_soc_pct=60.0, trace=tr)
        self.assertLess(s["lp"]["energy_cost"], self._score(tr))

    def test_mpc_serves_the_peak_and_uses_the_pack(self):
        res, tr = planner._lp_span(self.rows, self.tariff, self.pol, 60.0)
        peak_import = sum(r["grid_kwh"] for r in tr if r["peak"] and r["grid_kwh"] > 0)
        total_import = sum(r["grid_kwh"] for r in tr if r["grid_kwh"] > 0)
        self.assertLess(peak_import, 0.05 * total_import)      # peak is battery-served
        # The pack must not be hoarded at the end of the data. A fixed bound on the final state
        # of charge is not a valid check, because at the last off-peak steps the optimum is a
        # tie. The solver values the energy left in the pack at the lowest import price of the
        # remaining steps, and that equals the price of the grid energy the pack would replace
        # when discharging, so holding and discharging cost exactly the same and the solver
        # may stop at any state of charge in a range. Measured with scipy 1.18 on the final
        # 3 hours: end energy of 7.6, 8.8 and 9.6 kWh all gave the same energy-adjusted cost
        # of -1.6775. That is why a check for a final state of charge below 40 percent failed
        # with 44.8 percent under scipy 1.18, although that result is an optimum. The check
        # below therefore compares the cost with the leftover energy valued at the off-peak
        # price, against a run whose terminal value is slightly lower, which breaks the tie
        # toward discharging. The pack must also end below its starting 60 percent.
        night = dt.datetime(2026, 7, 23, 22, 0)
        price = self.tariff.import_price(night)

        def adjusted(result, trace):
            return self._score(trace) - price * result.end_soc_pct / 100.0 * self.pol.battery_capacity_kwh

        res_low, tr_low = planner._lp_span(self.rows, self.tariff, self.pol, 60.0,
                                           terminal_value=price * 0.99)
        self.assertLess(res.end_soc_pct, 60.0)
        self.assertLessEqual(adjusted(res, tr), adjusted(res_low, tr_low) + 0.10)
        self.assertGreaterEqual(res.min_soc_pct, 14.9)          # floor respected
        # the merged buckets carry the same energy the trace does
        self.assertAlmostEqual(sum(res.buckets.import_kwh.values()), total_import, places=3)

    def test_horizon_barely_matters_once_closed_loop(self):
        a, _ = planner._lp_span(self.rows, self.tariff, self.pol, 60.0, horizon_days=1.0)
        b, _ = planner._lp_span(self.rows, self.tariff, self.pol, 60.0, horizon_days=2.0)
        ca = cost.estimate_bill(self.tariff, a.buckets)["total"]
        cb = cost.estimate_bill(self.tariff, b.buckets)["total"]
        self.assertLess(abs(ca - cb), 0.03 * max(ca, cb))


class IntentStrategy(unittest.TestCase):
    def test_intent_semantics(self):
        pol = Policy()
        k = 900 * 1200; sched = {k: (0.0, 3000.0)}          # plan: discharge in this bucket
        s = simulate.intent_strategy(sched, 900)
        when = dt.datetime.fromtimestamp(k + 100)
        self.assertEqual(s(when, True, 5200.0, 10.0, 20.0, pol), (5200.0, 0.0))   # cover the deficit
        self.assertEqual(s(when, True, -800.0, 10.0, 20.0, pol), (0.0, 800.0))    # soak PV
        s2 = simulate.intent_strategy({k: (6500.0, 0.0, 0.0)}, 900)                # plan: GRID charge (no PV)
        self.assertEqual(s2(when, False, 1000.0, 10.0, 20.0, pol), (0.0, 6500.0))
        s4 = simulate.intent_strategy({k: (2000.0, 0.0, 2000.0)}, 900)             # plan: PV charge
        self.assertEqual(s4(when, False, 1000.0, 10.0, 20.0, pol), (1000.0, 0.0))  # deficit minute: self-consume
        self.assertEqual(s4(when, False, -3000.0, 10.0, 20.0, pol), (0.0, 3000.0)) # surplus minute: soak it
        s3 = simulate.intent_strategy({}, 900)                                     # no plan: hold
        self.assertEqual(s3(when, False, 1000.0, 10.0, 20.0, pol), (0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
