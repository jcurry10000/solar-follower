"""State-of-charge continuity: electrons don't disappear at midnight.

The physical system carries charge across every boundary -- midnight, weekend, month,
season -- and never settles, gives back, or zeroes it. A backtest that restarts each day
silently penalises exactly the strategies that bank cheap energy overnight, which is not
hypothetical: it inverted the rule-vs-planner ranking on the real logged days. These
tests pin the property down so a future edit cannot quietly reintroduce a reset.
"""
import datetime as dt, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common.rateplan import (Tariff, RateSeason, RateWindow)
from solar_follower.adaptive import simulate
from solar_follower.adaptive.policy import Policy


def _tariff():
    """Two seasons with different prices, so a season crossing is observable."""
    summer = RateSeason("summer", "05-01", "10-31", [
        RateWindow(17, 20, 0.60, "on-peak", peak=True),
        RateWindow(0, 17, 0.25, "off-peak", peak=False),
        RateWindow(20, 24, 0.25, "off-peak", peak=False)])
    winter = RateSeason("winter", "11-01", "04-30", [
        RateWindow(17, 20, 0.40, "on-peak", peak=True),
        RateWindow(0, 17, 0.20, "off-peak", peak=False),
        RateWindow(20, 24, 0.20, "off-peak", peak=False)])
    return Tariff(name="test", seasons=[summer, winter], nbc_per_kwh=0.0, tax_frac=0.0)


def _rows(start: dt.datetime, minutes: int, load_w=2000.0, solar_w=300.0):
    return [{"ts": int((start + dt.timedelta(minutes=i)).timestamp()),
             "load_w": load_w, "solar_w": solar_w} for i in range(minutes)]


class TestSocContinuity(unittest.TestCase):
    def setUp(self):
        self.t = _tariff()
        self.pol = Policy()

    def _midnight_deltas(self, trace):
        out, prev = [], None
        for r in trace:
            d = dt.datetime.fromtimestamp(r["ts"])
            if prev is not None and d.date() != prev[0].date():
                out.append((prev[0].date(), d.date(), r["soc_pct"] - prev[1]))
            prev = (d, r["soc_pct"])
        return out

    def test_soc_carries_across_midnight(self):
        for strat in ("self_consumption", "rule", "planner"):
            tr = []
            simulate.run(_rows(dt.datetime(2026, 8, 26), 3 * 1440), self.t, self.pol,
                         strat, start_soc_pct=60.0, trace=tr)
            deltas = self._midnight_deltas(tr)
            self.assertTrue(deltas, "expected midnight crossings in a 3-day run")
            for a, b, d in deltas:
                self.assertAlmostEqual(d, 0.0, places=6,
                                       msg=f"{strat}: SoC jumped {d} pp from {a} to {b}")

    def test_soc_carries_across_weekend_seam(self):
        # 2026-08-28 is a Friday: the run covers Fri -> Sat -> Sun, where the summer
        # peak-window price changes between weekday and weekend.
        tr = []
        simulate.run(_rows(dt.datetime(2026, 8, 28), 3 * 1440), self.t, self.pol,
                     "planner", start_soc_pct=55.0, trace=tr)
        for a, b, d in self._midnight_deltas(tr):
            self.assertAlmostEqual(d, 0.0, places=6, msg=f"weekend seam {a}->{b} lost {d} pp")

    def test_soc_carries_across_month_and_season_boundary(self):
        # Oct 31 -> Nov 1 is both a month end and the summer/winter switch.
        tr = []
        simulate.run(_rows(dt.datetime(2026, 10, 31), 3 * 1440), self.t, self.pol,
                     "planner", start_soc_pct=60.0, trace=tr)
        deltas = self._midnight_deltas(tr)
        self.assertEqual(len(deltas), 2)
        for a, b, d in deltas:
            self.assertAlmostEqual(d, 0.0, places=6, msg=f"season seam {a}->{b} lost {d} pp")

    def test_season_price_switches_mid_run(self):
        sep = dt.datetime(2026, 10, 31, 18)
        oct_ = dt.datetime(2026, 11, 1, 18)
        self.assertEqual(self.t.active_season(sep).name, "summer")
        self.assertEqual(self.t.active_season(oct_).name, "winter")
        self.assertNotEqual(self.t.import_price(sep), self.t.import_price(oct_))

    def test_run_never_reassigns_soc_outside_the_accumulator(self):
        """Guard the property structurally, not just by observation: the only statement
        that may set `soc` inside the integration loop is the energy accumulator."""
        with open(os.path.join(os.path.dirname(__file__), "..", "src",
                                "solar_follower", "adaptive", "simulate.py")) as f:
            src = f.read()
        body = src.split("for r in samples:")[1].split("return SimResult")[0]
        assigns = [l.strip() for l in body.splitlines()
                   if l.strip().startswith("soc =") or l.strip().startswith("soc=")]
        self.assertEqual(assigns, ["soc = soc - dis_kwh + chg_kwh_in * chg_eff"],
                         f"unexpected assignment to soc in the loop: {assigns}")

    def test_day_two_starts_where_day_one_ended_not_at_a_fixed_value(self):
        """The whole point of carry-over: day two must begin from day one's END state,
        not from the harness's starting SoC.

        Asserted on the state at the day boundary rather than on the end-of-run SoC --
        under a constant synthetic load every strategy converges to the same daily cycle
        by the end of day two, so comparing end states would pass even if the reset were
        reintroduced."""
        rows = _rows(dt.datetime(2026, 8, 26), 2 * 1440)
        tr = []
        simulate.run(rows, self.t, self.pol, "planner", start_soc_pct=60.0, trace=tr)
        day1_end = [r for r in tr
                    if dt.datetime.fromtimestamp(r["ts"]).date() == dt.date(2026, 8, 26)][-1]
        day2_start = [r for r in tr
                      if dt.datetime.fromtimestamp(r["ts"]).date() == dt.date(2026, 8, 27)][0]
        self.assertAlmostEqual(day2_start["soc_pct"], day1_end["soc_pct"], places=6)
        self.assertNotAlmostEqual(day2_start["soc_pct"], 60.0, places=3,
                                  msg="day two began at the harness start SoC -- "
                                      "the midnight reset is back")


if __name__ == "__main__":
    unittest.main()


class TestIntervalContinuity(unittest.TestCase):
    """Time is continuous too, and a chunked run must price every second of it.

    `simulate.run` sizes each sample's energy as (this ts - previous ts) and falls back
    to one minute for the first sample it sees. Right for a fresh run, silently wrong for
    a chained one: `planner._lp_span` re-solves once per 15-minute bucket and calls
    simulate.run once per bucket, so before the `prev_ts` seed existed every logger gap
    that straddled a bucket boundary was billed as 60 s -- for the LP alone, while the
    three per-step strategies (run end to end in one call) paid for all of it. On one
    logged block that hid 20.8 hours and 22.6 kWh, 6.5% of the net load, and accounted
    for nearly all of the LP's apparent win over the planner.
    """

    def setUp(self):
        self.t = _tariff()
        self.pol = Policy()

    def _gappy_rows(self):
        """Two hours of minute samples with a 25-minute logger outage in the middle."""
        start = dt.datetime(2026, 7, 15, 12, 0)
        rows = _rows(start, 40)
        rows += _rows(start + dt.timedelta(minutes=65), 55)
        return rows

    def _chunk(self, rows, bucket_s=900):
        buckets = {}
        for r in rows:
            buckets.setdefault(r["ts"] - (r["ts"] % bucket_s), []).append(r)
        return [buckets[k] for k in sorted(buckets)]

    def _chained(self, rows, strategy, seed: bool):
        soc, prev_ts, imported = 60.0, None, 0.0
        for chunk in self._chunk(rows):
            res = simulate.run(chunk, self.t, self.pol, strategy, start_soc_pct=soc,
                               prev_ts=(prev_ts if seed else None))
            soc = res.end_soc_kwh / self.pol.battery_capacity_kwh * 100.0
            prev_ts = res.last_ts
            imported += sum(res.buckets.import_kwh.values())
        return imported, soc

    def test_chained_chunks_match_one_continuous_run(self):
        rows = self._gappy_rows()
        # `rule` holds the pack off-peak, so every deficit minute is a grid import and
        # the gap shows up in dollars; `self_consumption` runs it out of the battery, so
        # the same gap shows up in SoC. Between them they cover both accounting paths.
        for strategy in ("rule", "self_consumption"):
            with self.subTest(strategy=strategy):
                whole = simulate.run(rows, self.t, self.pol, strategy, start_soc_pct=60)
                imported, soc = self._chained(rows, strategy, seed=True)
                self.assertAlmostEqual(imported, sum(whole.buckets.import_kwh.values()),
                                       places=6)
                self.assertAlmostEqual(
                    soc, whole.end_soc_kwh / self.pol.battery_capacity_kwh * 100.0, places=6)

    def test_without_the_seed_a_gap_is_undercharged(self):
        """The bug itself, pinned: dropping prev_ts loses energy, and only across a gap."""
        rows = self._gappy_rows()
        whole_imp = sum(simulate.run(rows, self.t, self.pol, "rule",
                                     start_soc_pct=60).buckets.import_kwh.values())
        self.assertLess(self._chained(rows, "rule", seed=False)[0], whole_imp - 0.01)
        self.assertAlmostEqual(self._chained(rows, "rule", seed=True)[0], whole_imp, places=6)

    def test_no_gap_means_the_seed_changes_nothing(self):
        """A continuously logged block chunks identically with or without the seed --
        so the fix cannot be masking a different accounting change."""
        rows = _rows(dt.datetime(2026, 7, 15, 12, 0), 120)
        self.assertAlmostEqual(self._chained(rows, "rule", seed=False)[0],
                               self._chained(rows, "rule", seed=True)[0], places=6)

    def test_last_ts_is_the_last_priced_sample(self):
        rows = _rows(dt.datetime(2026, 7, 15, 12, 0), 10)
        res = simulate.run(rows, self.t, self.pol, "rule", start_soc_pct=50)
        self.assertEqual(res.last_ts, rows[-1]["ts"])
