"""Billing-cycle bucketing with a cycle that starts on the 10th of each month (passed explicitly as
cycle_day=10 in these tests), not on the first of the calendar month.

Rolling costs up on calendar months would split every real bill across two buckets and
make the monthly view impossible to reconcile against the paper bill.
"""
import datetime as dt, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.report.strategy_viz import billing_period, period_key, BILLING_CYCLE_DAY


class TestBillingPeriod(unittest.TestCase):
    def test_a_mid_month_cycle_start(self):
        # a cycle that starts on the 10th runs from 06/10 to 07/09
        a, b = billing_period(dt.datetime(2026, 7, 1), cycle_day=10)
        self.assertEqual(a.date(), dt.date(2026, 6, 10))
        self.assertEqual((b - dt.timedelta(days=1)).date(), dt.date(2026, 7, 9))

    def test_boundary_days_land_in_the_right_cycle(self):
        last = billing_period(dt.datetime(2026, 7, 9), cycle_day=10)[0].date()
        first = billing_period(dt.datetime(2026, 7, 10), cycle_day=10)[0].date()
        self.assertEqual(last, dt.date(2026, 6, 10), "the 9th closes the prior cycle")
        self.assertEqual(first, dt.date(2026, 7, 10), "the 10th opens a new one")

    def test_crosses_the_year_boundary(self):
        a, b = billing_period(dt.datetime(2026, 1, 5), cycle_day=10)
        self.assertEqual(a.date(), dt.date(2025, 12, 10))
        self.assertEqual((b - dt.timedelta(days=1)).date(), dt.date(2026, 1, 9))

    def test_cycle_day_clamps_to_a_short_month(self):
        a, b = billing_period(dt.datetime(2026, 2, 15), cycle_day=31)
        self.assertEqual(a.date(), dt.date(2026, 1, 31))
        self.assertEqual(b.date(), dt.date(2026, 2, 28))   # February has no 31st

    def test_period_keys_are_distinct_granularities(self):
        ts = int(dt.datetime(2026, 8, 31, 12).timestamp())
        self.assertEqual(period_key(ts, "day"), "2026-08-31")
        self.assertEqual(period_key(ts, "week"), "2026-08-31")     # a Monday
        self.assertEqual(period_key(ts, "billing_month", cycle_day=10), "2026-08-10..2026-09-09")

    def test_week_key_is_the_monday_of_that_week(self):
        sun = int(dt.datetime(2026, 8, 30, 12).timestamp())        # Sunday
        self.assertEqual(period_key(sun, "week"), "2026-08-24")    # prior Monday

    def test_the_default_cycle_is_the_calendar_month(self):
        self.assertEqual(BILLING_CYCLE_DAY, 1)


if __name__ == "__main__":
    unittest.main()
