"""Tests for the generic Tariff model and the billing estimator, against the made-up
tariff in tests/fixtures/rateplan.json."""
import os, sys, datetime as dt, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common.rateplan import load_tariff, Tariff, RatePlan
from solar_follower.adaptive.cost import Buckets, estimate_bill, reconcile

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")

class TariffModel(unittest.TestCase):
    def setUp(self):
        self.t = load_tariff(RATE)
    def test_loads_seasons(self):
        self.assertEqual([s.name for s in self.t.seasons], ["summer", "winter"])
        self.assertEqual(self.t.nem["version"], "net_billing")
    def test_the_old_nbt_spelling_is_still_accepted(self):
        import json, tempfile
        d = json.load(open(RATE)); d["nem"]["version"] = "nbt"
        p = os.path.join(tempfile.mkdtemp(), "plan.json")
        json.dump(d, open(p, "w"))
        self.assertEqual(load_tariff(p).nem["version"], "net_billing")
    def test_summer_weekday_peak(self):
        wk = dt.datetime(2026, 7, 22, 18, 0)   # Wed 6pm summer -> on-peak
        self.assertTrue(self.t.is_peak(wk))
        self.assertAlmostEqual(self.t.import_price(wk), 0.50 + 0.02, places=4)
    def test_summer_weekend_is_not_peak(self):
        # In this tariff the peak window applies on weekdays only, so the same hours on a
        # weekend are priced as off-peak and are not peak.
        we = dt.datetime(2026, 7, 25, 18, 0)   # Sat 6pm summer -> off-peak
        self.assertFalse(self.t.is_peak(we))
        self.assertAlmostEqual(self.t.import_price(we), 0.20 + 0.02, places=4)
    def test_offpeak_midday(self):
        self.assertFalse(self.t.is_peak(dt.datetime(2026, 7, 22, 12, 0)))
    def test_to_rateplan_projects_weekday_peak(self):
        rp = self.t.to_rateplan(dt.datetime(2026, 7, 1, 12))
        self.assertTrue(rp.is_peak(dt.datetime(2026, 7, 1, 18)))   # engine sees the peak
        self.assertFalse(rp.is_peak(dt.datetime(2026, 7, 1, 12)))

class BillEstimate(unittest.TestCase):
    def test_estimate_matches_a_hand_worked_summer_bill(self):
        t = load_tariff(RATE)
        b = Buckets(import_kwh={"on-peak": 71, "off-peak": 278},
                    export_kwh={"off-peak": 347}, days=30)
        est = estimate_bill(t, b)
        # Worked by hand: 71 x 0.52 + 278 x 0.22 = 36.92 + 61.16 = 98.08 import energy,
        # + 9.00 fixed - 17.35 export credit = 89.73, + 8% tax = 96.91.
        self.assertAlmostEqual(est["total"], 96.91, delta=0.05)
        self.assertEqual(est["import_kwh"], 349.0)
    def test_reconcile_adjusts_export_scale(self):
        t = load_tariff(RATE)
        b = Buckets(import_kwh={"off-peak": 100}, export_kwh={"off-peak": 100}, days=30)
        est = estimate_bill(t, b)
        # never the real config/rateplan.calib.json: this test used to write it, then delete it
        import tempfile
        from unittest import mock
        from solar_follower.adaptive import cost as _cost
        tmp = os.path.join(tempfile.mkdtemp(), "calib.json")
        with mock.patch.object(_cost, "_calib_path", lambda: tmp):
            r = reconcile(est, est["total"] + 5.0, note="test")   # actual $5 higher
        self.assertLess(r["new_export_scale"], 1.0)            # less credit -> higher bill
        self.assertEqual(r["calib_path"], tmp)

if __name__ == "__main__":
    unittest.main()


class WinterIsTwoTier(unittest.TestCase):
    """Pin the shape of the configured winter in the fixture tariff.

    Winter here has one peak price and ONE off-peak price for every other hour of every
    day, so a `peak` boolean expresses it completely. If a future rate edit introduces a
    midday tier, that is a real change worth noticing deliberately rather than inheriting.
    """

    def setUp(self):
        self.t = load_tariff(os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json"))
        self.winter = next(s for s in self.t.seasons if s.name == "winter")

    def test_exactly_two_distinct_prices(self):
        prices = {round(w.price, 5) for w in self.winter.windows}
        self.assertEqual(len(prices), 2, f"winter should be two-tier, got prices {prices}")

    def test_every_non_peak_hour_costs_the_same(self):
        off = {round(w.price, 5) for w in self.winter.windows if not w.peak}
        self.assertEqual(len(off), 1,
                         "a cheap midday winter window does not exist in this tariff")

    def test_winter_has_no_weekday_weekend_split(self):
        """Summer's peak applies on weekdays only; winter's applies on every day.
        That is why winter is an EASIER problem for a boolean, not a harder one."""
        for w in self.winter.windows:
            with self.subTest(label=w.label, start=w.start_h):
                self.assertEqual(w.days, "all")

    def test_summer_peak_is_weekday_only(self):
        summer = next(s for s in self.t.seasons if s.name == "summer")
        peak_days = {w.days for w in summer.windows if w.peak}
        self.assertEqual(peak_days, {"weekday"})
