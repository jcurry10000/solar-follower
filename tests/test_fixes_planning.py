"""The planning/scoring/reporting fixes, one class per finding.

Each class holds tests that fail on the code as it stood before its fix (checked by
running this file against the pre-fix tree), next to a few that pin behaviour the fix
must NOT change. Offline: temp SQLite files, temp JSON, no network, no device. The LP
tests need scipy and skip without it; everything else runs on the bare stdlib.
"""
import datetime as dt, glob, json, os, sqlite3, sys, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.common import db as _db
from solar_follower.common.rateplan import load_tariff, Tariff, RateSeason, RateWindow
from solar_follower.adaptive import (autotune, cost, dispatch, forecast, lp_live, planner,
                              profiles)
from solar_follower.adaptive.policy import Policy, load_policy
from solar_follower.report import daily as D
from solar_follower.report import strategy_viz, watchdog as W

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")
POLICY = os.path.join(os.path.dirname(__file__), "fixtures", "policy.json")


def _ts(day: str, hour: float = 0.0) -> int:
    return int((dt.datetime.strptime(day, "%Y-%m-%d") + dt.timedelta(hours=hour)).timestamp())


def _day(start: str, offset: int) -> str:
    return (dt.datetime.strptime(start, "%Y-%m-%d") + dt.timedelta(days=offset)).strftime("%Y-%m-%d")


# =====================================================================================
# 1. dispatch: a pack below the reserve is a solvable state
# =====================================================================================
@unittest.skipUnless(dispatch.HAVE_SOLVER, "scipy not installed")
class BelowReservePackIsSolvable(unittest.TestCase):
    def setUp(self):
        self.pol = load_policy(POLICY)
        self.tariff = load_tariff(RATE)
        self.cap = self.pol.battery_capacity_kwh
        self.reserve = max(self.pol.reserve_floor_pct, self.pol.safety_soc_pct)

    def _solve(self, soc_pct, start=dt.datetime(2026, 10, 3, 19, 45), n=96):
        steps = []
        for i in range(n):
            when = start + dt.timedelta(minutes=15 * i)
            steps.append(dispatch.Step(ts=int(when.timestamp()), dt_h=0.25, load_kw=1.0,
                                       solar_kw=4.0 if 10 <= when.hour < 15 else 0.0))
        return dispatch.solve(steps, self.tariff, self.pol, soc0_kwh=soc_pct / 100.0 * self.cap)

    def test_every_start_below_the_reserve_solves(self):
        """The live failure shape: 'LP solve failed (status=infeasible)'."""
        self.assertGreater(self.reserve, 12.0, "fixture assumes a reserve above the test SoCs")
        for soc in (0.0, 5.0, 10.0, 13.8, 14.0, 17.0, self.reserve):
            with self.subTest(soc=soc):
                self.assertEqual(self._solve(soc).status, "optimal")

    def test_a_low_pack_is_not_forced_to_grid_charge_on_peak(self):
        """Between ~13.9% and the reserve the old floor left one feasible point: charge
        NOW, from the grid, at 19:45 on-peak."""
        for soc in (14.0, 17.0, 19.0):
            with self.subTest(soc=soc):
                p = self._solve(soc)
                self.assertAlmostEqual(p.charge_kw[0], 0.0, places=6)

    def test_a_low_pack_is_never_discharged_further(self):
        for soc in (5.0, 14.0):
            with self.subTest(soc=soc):
                p = self._solve(soc)
                self.assertAlmostEqual(p.discharge_kw[0], 0.0, places=6)
                self.assertGreaterEqual(min(p.soc_kwh), soc / 100.0 * self.cap - 1e-6)

    def test_a_low_pack_still_recharges_from_tomorrows_sun(self):
        p = self._solve(10.0)
        self.assertGreater(max(p.soc_kwh), self.reserve / 100.0 * self.cap)

    def test_the_reserve_still_binds_a_pack_that_is_above_it(self):
        p = self._solve(60.0)
        self.assertGreaterEqual(min(p.soc_kwh), self.reserve / 100.0 * self.cap - 1e-6)


# =====================================================================================
# 2. solar model: complete days before the as-of day, robust to curtailment
# =====================================================================================
def _solar_db(path, days, extra_weather=()):
    """days: list of dicts {day, kwh, mj, until (hour the logger stopped, default 24),
    curtail (factor applied to PV from 13:00, default 1.0)}. PV is flat 06:00-18:00, so an
    uncurtailed day's hourly shape is uniform over those twelve hours."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                "load_w REAL, solar_w REAL, grid_w REAL, solar_day REAL)")
    con.execute("CREATE TABLE weather (ts INTEGER PRIMARY KEY, ok INTEGER, "
                "today_radiation_mj REAL, tomorrow_radiation_mj REAL)")
    for d in days:
        p_w = d["kwh"] * 1000.0 / 12.0
        cum = 0.0
        for m in range(0, int(d.get("until", 24) * 60), 30):
            h = m / 60.0
            w = p_w if 6 <= h < 18 else 0.0
            if h >= 13:
                w *= d.get("curtail", 1.0)
            con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                        (_ts(d["day"], h), 1, 60.0, 1000.0, w, 0.0, cum))
            cum += w * 0.5
        con.execute("INSERT INTO weather VALUES (?,?,?,?)",
                    (_ts(d["day"], 6), 1, d["mj"], d["mj"]))
    for ts, mj in extra_weather:
        con.execute("INSERT INTO weather VALUES (?,?,?,?)", (ts, 1, mj, mj))
    con.commit(); con.close()
    return _db.connect(path)


class SolarModel(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        forecast._MODEL_CACHE.clear()

    def _con(self, days, **kw):
        return _solar_db(os.path.join(self.dir, f"s{len(os.listdir(self.dir))}.db"), days, **kw)

    def test_the_as_of_day_s_partial_total_is_not_a_day(self):
        full = [{"day": _day("2026-07-06", i), "kwh": 20.0, "mj": 20.0} for i in range(3)]
        today = {"day": "2026-07-09", "kwh": 20.0, "mj": 20.0, "until": 10}   # 4 h of sun so far
        con = self._con(full + [today])
        r = profiles.solar_kwh_per_mj(con, as_of_ts=_ts("2026-07-09", 10))
        self.assertAlmostEqual(r, 1.0, places=6)      # was (1+1+1+0.29)/4 = 0.82

    def test_a_day_the_logger_lost_before_sunset_is_left_out(self):
        days = [{"day": _day("2026-07-06", i), "kwh": 20.0, "mj": 20.0} for i in range(3)]
        days.append({"day": "2026-07-09", "kwh": 20.0, "mj": 20.0, "until": 11})
        con = self._con(days)
        ratios = profiles.solar_day_ratios(con, as_of_ts=_ts("2026-07-12"))
        self.assertNotIn("2026-07-09", ratios)
        self.assertEqual(len(ratios), 3)

    def test_curtailed_days_do_not_drag_the_ratio_down(self):
        """Seven full-pack days logging 40% of what the array could make, three free
        days. The mean said 0.58 kWh/MJ; the array's real ratio is 1.0."""
        days = [{"day": _day("2026-07-06", i), "kwh": 8.0 if i < 7 else 20.0, "mj": 20.0}
                for i in range(10)]
        con = self._con(days)
        as_of = _ts("2026-07-20")
        self.assertAlmostEqual(profiles.solar_kwh_per_mj(con, as_of), 1.0, places=6)
        self.assertAlmostEqual(profiles.predict_solar_kwh(con, 21.5, as_of), 21.5, places=1)

    def test_nothing_after_the_as_of_instant_reaches_the_fit(self):
        past = [{"day": _day("2026-07-06", i), "kwh": 20.0, "mj": 20.0} for i in range(3)]
        future = [{"day": _day("2026-07-10", i), "kwh": 60.0, "mj": 20.0} for i in range(3)]
        as_of = _ts("2026-07-09", 12)
        with_future = self._con(past + future)
        without = self._con(past)
        self.assertEqual(profiles.solar_kwh_per_mj(with_future, as_of),
                         profiles.solar_kwh_per_mj(without, as_of))
        self.assertEqual(forecast.solar_shape_by_hour(with_future, as_of),
                         forecast.solar_shape_by_hour(without, as_of))
        # ...and with no cap the later days ARE used (so the cap is what excluded them)
        self.assertGreater(profiles.solar_kwh_per_mj(with_future), 1.0)

    def test_fewer_than_two_complete_days_is_no_estimate(self):
        con = self._con([{"day": "2026-07-06", "kwh": 20.0, "mj": 20.0}])
        self.assertIsNone(profiles.solar_kwh_per_mj(con, _ts("2026-07-20")))

    def test_forecast_shape_is_the_mean_across_days_not_an_upper_quantile(self):
        """The peak-need forecast keeps the MEAN shape on purpose: an upper quantile of raw
        hourly watts over-predicts late-afternoon PV and under-states the peak's need (see
        forecast.solar_shape_by_hour). Two of five days curtailed to 10% from 13:00."""
        days = [{"day": _day("2026-07-06", i), "kwh": 20.0, "mj": 20.0,
                 "curtail": 0.1 if i in (1, 3) else 1.0} for i in range(5)]
        shape = forecast.solar_shape_by_hour(self._con(days), _ts("2026-07-20"))
        self.assertAlmostEqual(sum(shape.values()), 1.0, places=6)
        self.assertAlmostEqual(shape[15] / shape[9], (3 * 1.0 + 2 * 0.1) / 5, places=6)

    def test_shape_ignores_the_as_of_day(self):
        full = [{"day": _day("2026-07-06", i), "kwh": 20.0, "mj": 20.0} for i in range(3)]
        today = {"day": "2026-07-09", "kwh": 200.0, "mj": 20.0, "until": 9}   # a wild morning
        a = forecast.solar_shape_by_hour(self._con(full + [today]), _ts("2026-07-09", 9))
        b = forecast.solar_shape_by_hour(self._con(full), _ts("2026-07-09", 9))
        self.assertEqual(a, b)

    def test_forecast_model_keeps_the_mean_ratio_and_the_day_predictor_the_quantile(self):
        days = [{"day": _day("2026-07-06", i), "kwh": 8.0 if i < 7 else 20.0, "mj": 20.0}
                for i in range(10)]
        con = self._con(days)
        m = forecast.ForecastModel(con, as_of_ts=_ts("2026-07-20"))
        self.assertAlmostEqual(m.kwh_per_mj, (7 * 0.4 + 3 * 1.0) / 10, places=6)
        self.assertAlmostEqual(profiles.solar_kwh_per_mj(con, _ts("2026-07-20")), 1.0, places=6)


# =====================================================================================
# 3. cost: ACTUAL is priced by the season each kWh was used in
# =====================================================================================
def _grid_db(path, rows):
    """rows: (ts, grid_w[, soc_pct[, load_w, solar_w]])"""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                "grid_w REAL, solar_w REAL, load_w REAL, solar_day REAL)")
    for r in rows:
        ts, gw = r[0], r[1]
        soc = r[2] if len(r) > 2 else 60.0
        load, solar = (r[3], r[4]) if len(r) > 4 else (max(gw, 0.0), max(-gw, 0.0))
        con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)", (ts, 1, soc, gw, solar, load, 0.0))
    con.commit(); con.close()


def _meter_rows(day_from, n_days, step_min=5):
    """Import 2 kW except 10:00-14:00, which exports 1.5 kW."""
    rows = []
    for d in range(n_days):
        for m in range(0, 1440, step_min):
            h = m / 60.0
            rows.append((_ts(_day(day_from, d), h), -1500.0 if 10 <= h < 14 else 2000.0))
    return rows


def _trace_like_the_meter(rows):
    """The same integration cost.buckets_from_samples does, as a price_trace input."""
    out, prev = [], None
    for ts, gw in rows:
        dt_h = min((ts - prev) / 3600.0, 0.5) if prev is not None else 1 / 60.0
        out.append({"ts": ts, "grid_kwh": gw * dt_h / 1000.0})
        prev = ts
    return out


class ActualIsPricedBySeason(unittest.TestCase):
    def setUp(self):
        self.t = load_tariff(RATE)
        self.dir = tempfile.mkdtemp()

    def _buckets(self, day_from, n_days):
        rows = _meter_rows(day_from, n_days)
        p = os.path.join(self.dir, f"{day_from}.db")
        _grid_db(p, rows)
        lo, hi = _ts(day_from), _ts(_day(day_from, n_days))
        return rows, cost.buckets_from_samples(p, self.t, lo, hi)

    def test_fixture_tariff_really_has_two_differently_priced_seasons(self):
        s, w = dt.datetime(2026, 10, 31, 12), dt.datetime(2026, 11, 1, 12)
        self.assertNotEqual(self.t.import_price(s), self.t.import_price(w))
        self.assertNotEqual(self.t.export_price(s), self.t.export_price(w))

    def test_a_winter_day_is_priced_at_winter_rates(self):
        rows, b = self._buckets("2026-11-01", 1)
        trace = _trace_like_the_meter(rows)
        cost.price_trace(trace, self.t)
        self.assertAlmostEqual(cost.energy_only(self.t, b), sum(r["cost"] for r in trace),
                               places=3)
        # the export line is the WINTER credit, not the first "off-peak" window's
        noon = dt.datetime(2026, 11, 1, 12)
        est = cost.estimate_bill(self.t, b)
        self.assertAlmostEqual(-est["export_credit"],
                               sum(b.export_kwh.values()) * self.t.export_price(noon), places=2)

    def test_a_span_crossing_the_season_change_matches_price_trace(self):
        rows, b = self._buckets("2026-10-30", 4)          # 10-30, 10-31 | 11-01, 11-02
        trace = _trace_like_the_meter(rows)
        cost.price_trace(trace, self.t)
        self.assertAlmostEqual(cost.energy_only(self.t, b), sum(r["cost"] for r in trace),
                               places=3)
        est = cost.estimate_bill(self.t, b)
        energy = est["energy_import"] + est["export_credit"]
        self.assertAlmostEqual(energy * (1 + self.t.tax_frac),
                               sum(r["cost"] for r in trace), delta=0.02)
        # label totals are still there for display, and still add up
        self.assertAlmostEqual(sum(b.import_priced.values()), sum(b.import_kwh.values()))

    def test_label_only_buckets_are_still_priced(self):
        """A Buckets typed in from a paper bill has no timestamps; it keeps working."""
        b = cost.Buckets(import_kwh={"off-peak": 100.0}, export_kwh={"off-peak": 10.0}, days=30)
        first = self.t.seasons[0].windows
        off = next(w for w in first if w.label == "off-peak")
        want = (100.0 * (off.price + self.t.nbc_per_kwh) - 10.0 * off.export_price) \
            * (1 + self.t.tax_frac)
        self.assertAlmostEqual(cost.energy_only(self.t, b), want, places=6)

    def test_merge_keeps_the_prices(self):
        a = cost.Buckets(); b = cost.Buckets()
        a.add(self.t, dt.datetime(2026, 10, 31, 12), 1.0, 0.0)
        b.add(self.t, dt.datetime(2026, 11, 1, 12), 1.0, 0.5)
        a.merge(b)
        want = (self.t.import_price(dt.datetime(2026, 10, 31, 12))
                + self.t.import_price(dt.datetime(2026, 11, 1, 12))
                - 0.5 * self.t.export_price(dt.datetime(2026, 11, 1, 12))) * (1 + self.t.tax_frac)
        self.assertAlmostEqual(cost.energy_only(self.t, a), want, places=6)

    def test_the_closing_midnight_sample_is_not_in_the_span(self):
        rows = _meter_rows("2026-11-10", 2)
        p = os.path.join(self.dir, "edge.db"); _grid_db(p, rows)
        one_day = cost.buckets_from_samples(p, self.t, _ts("2026-11-10"), _ts("2026-11-11"))
        # 288 five-minute samples; the first is 1 minute wide, the rest 5
        self.assertAlmostEqual(one_day.days, (287 * 300) / 86400.0, places=6)


# =====================================================================================
# 4. forecast: one fit per (database, day, as-of), narrow scans
# =====================================================================================
class ForecastModelIsReused(unittest.TestCase):
    def setUp(self):
        forecast._MODEL_CACHE.clear()
        self.dir = tempfile.mkdtemp()
        self.days = [{"day": _day("2026-07-06", i), "kwh": 20.0, "mj": 20.0} for i in range(4)]
        self.con = _solar_db(os.path.join(self.dir, "f.db"), self.days)
        self.now = dt.datetime(2026, 7, 10, 8, 0)

    def _counting(self):
        return mock.patch.object(forecast, "ForecastModel", wraps=forecast.ForecastModel)

    def test_repeated_live_calls_fit_once(self):
        with self._counting() as ctor:
            a = forecast.forecast_steps(self.con, self.now, 1.0)
            b = forecast.forecast_steps(self.con, self.now, 1.25, uplift_z=0.5)
            c = forecast.forecast_steps(self.con, self.now, 1.0)
        self.assertEqual(ctor.call_count, 1)
        self.assertTrue(a and b)
        self.assertEqual([(s.ts, s.load_kw, s.solar_kw) for s in a],
                         [(s.ts, s.load_kw, s.solar_kw) for s in c])

    def test_a_second_connection_to_the_same_file_shares_the_fit(self):
        other = _db.connect(os.path.join(self.dir, "f.db"))
        with self._counting() as ctor:
            forecast.forecast_steps(self.con, self.now, 1.0)
            forecast.forecast_steps(other, self.now, 1.0)
        self.assertEqual(ctor.call_count, 1)

    def test_the_weather_row_is_still_re_read_every_call(self):
        before = forecast.forecast_steps(self.con, self.now, 0.5)
        self.con.execute("INSERT INTO weather VALUES (?,?,?,?)",
                         (_ts("2026-07-10", 7), 1, 40.0, 40.0))       # forecast doubled
        self.con.commit()
        with self._counting() as ctor:
            after = forecast.forecast_steps(self.con, self.now, 0.5)
        self.assertEqual(ctor.call_count, 0)
        self.assertAlmostEqual(sum(s.solar_kw for s in after),
                               2.0 * sum(s.solar_kw for s in before), delta=0.05)
        self.assertGreater(sum(s.solar_kw for s in before), 0.0)

    def test_an_explicit_as_of_gets_its_own_correct_model(self):
        """A backtest instant must never be served the live model, or another instant's."""
        early = _ts("2026-07-08", 10)
        forecast.forecast_steps(self.con, self.now, 1.0)                 # live model cached
        got = forecast.forecast_steps(self.con, dt.datetime(2026, 7, 8, 10), 1.0, as_of_ts=early)
        want = forecast.steps_from_model(forecast.ForecastModel(self.con, early),
                                         dt.datetime(2026, 7, 8, 10), 1.0)
        self.assertEqual([(s.ts, s.load_kw, s.solar_kw) for s in got],
                         [(s.ts, s.load_kw, s.solar_kw) for s in want])
        m = forecast.cached_model(self.con, early)
        self.assertEqual(m.for_day, dt.date(2026, 7, 8))
        self.assertIsNot(m, forecast.cached_model(self.con, None))
        self.assertIsNot(m, forecast.cached_model(self.con, early + 3600))

    def test_an_empty_model_is_not_cached(self):
        p = os.path.join(self.dir, "empty.db")
        con = _solar_db(p, [])
        self.assertEqual(forecast.forecast_steps(con, self.now, 1.0), [])
        self.assertEqual(len(forecast._MODEL_CACHE), 0)

    def test_the_cache_is_bounded(self):
        for i in range(forecast._MODEL_CACHE_MAX + 5):
            forecast.cached_model(self.con, _ts("2026-07-09") + i)
        self.assertLessEqual(len(forecast._MODEL_CACHE), forecast._MODEL_CACHE_MAX)

    def test_an_in_memory_database_is_never_cached(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE samples (ts INTEGER, ok INTEGER, load_w REAL, solar_w REAL,"
                    " solar_day REAL)")
        con.execute("INSERT INTO samples VALUES (?,?,?,?,?)", (_ts("2026-07-06", 12), 1, 900.0, 0.0, 0.0))
        self.assertTrue(forecast.forecast_steps(con, self.now, 0.25))
        self.assertEqual(len(forecast._MODEL_CACHE), 0)

    def test_the_fit_never_loads_whole_rows(self):
        """db.samples is SELECT * + fetchall of every column, the raw JSON included."""
        with mock.patch.object(_db, "samples", side_effect=AssertionError("SELECT * scan")), \
             mock.patch.object(_db, "daily_solar", side_effect=AssertionError("fetchall scan")):
            m = forecast.ForecastModel(self.con)
        self.assertTrue(m)
        self.assertIsNotNone(m.kwh_per_mj)


# =====================================================================================
# 5 + 6. autotune: rank on adjusted cost over high-fidelity days; write atomically
# =====================================================================================
def _eval_db(path, old_schema=False):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    if old_schema:
        con.execute("CREATE TABLE strategy_eval (ts INTEGER, day TEXT, strategy TEXT, "
                    "import_kwh REAL, export_kwh REAL, cost REAL, detail TEXT, "
                    "PRIMARY KEY (day, strategy))")
        con.commit()
    else:
        _db.ensure_strategy_eval(con)
    return con


def _recent_day(i):
    return (dt.date.today() - dt.timedelta(days=i)).isoformat()


class AutotuneRanksOnTheRightNumber(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = _eval_db(os.path.join(self.dir, "e.db"))
        self.addCleanup(self.con.close)

    def _row(self, day, strat, raw, adjusted, hifi):
        _db.record_eval(self.con, day, strat, 0, 0.0, 0.0, raw, adjusted_cost=adjusted,
                        high_fidelity=hifi)

    def test_totals_use_adjusted_cost(self):
        """planner banks cheap energy: dearer on raw cost, cheaper once the charge it
        left in the pack is credited. Raw cost picked the wrong winner."""
        for i in (1, 2, 3):
            self._row(_recent_day(i), "rule", 8.0, 9.0, True)
            self._row(_recent_day(i), "planner", 10.0, 7.0, True)
        t = autotune._recent_strategy_totals(self.con, 7)["totals"]
        self.assertAlmostEqual(t["rule"], 27.0)
        self.assertAlmostEqual(t["planner"], 21.0)
        self.assertEqual(autotune.assess_topup_toggle(self.con)["evidence"]["winner"], "planner")

    def test_low_fidelity_days_are_not_evidence(self):
        for i in (1, 2, 3):
            self._row(_recent_day(i), "rule", 9.0, 9.0, True)
            self._row(_recent_day(i), "planner", 7.0, 7.0, True)
        self._row(_recent_day(4), "rule", 1.0, 1.0, False)       # half-logged day
        self._row(_recent_day(4), "planner", 90.0, 90.0, False)
        d = autotune._recent_strategy_totals(self.con, 7)
        self.assertEqual(d["days"], {"rule": 3, "planner": 3})
        self.assertAlmostEqual(d["totals"]["planner"], 21.0)

    def test_a_row_without_an_adjusted_cost_falls_back_to_cost(self):
        self._row(_recent_day(1), "rule", 5.0, None, True)
        self.assertAlmostEqual(autotune._recent_strategy_totals(self.con, 7)["totals"]["rule"], 5.0)

    def test_a_database_from_before_the_columns_still_works(self):
        con = _eval_db(os.path.join(self.dir, "old.db"), old_schema=True)
        for i in (1, 2, 3):
            con.execute("INSERT INTO strategy_eval VALUES (0,?,?,0,0,?,'{}')", (_recent_day(i), "rule", 10.0))
            con.execute("INSERT INTO strategy_eval VALUES (0,?,?,0,0,?,'{}')", (_recent_day(i), "planner", 7.0))
        con.commit()
        d = autotune._recent_strategy_totals(con, 7)
        self.assertAlmostEqual(d["totals"]["rule"], 30.0)
        self.assertEqual(d["days"]["planner"], 3)

    def test_no_table_at_all_is_no_evidence_not_a_crash(self):
        con = sqlite3.connect(":memory:"); con.row_factory = sqlite3.Row
        self.assertIsNone(autotune.assess_topup_toggle(con)["evidence"])


class PolicyAndCalibAreWrittenAtomically(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = _eval_db(os.path.join(self.dir, "e.db"))
        self.addCleanup(self.con.close)
        for i in (1, 2, 3):
            for strat, c in (("rule", 10.0), ("planner", 7.0)):
                _db.record_eval(self.con, _recent_day(i), strat, 0, 0.0, 0.0, c,
                                adjusted_cost=c, high_fidelity=True)
        self.policy = os.path.join(self.dir, "policy.json")
        self.original = {"_comment": "keep me", "prepeak_topup_enabled": False,
                         "reserve_floor_pct": 20.0}
        with open(self.policy, "w") as f:
            json.dump(self.original, f)

    def _audit_rows(self):
        return _db.recent_autotune(self.con, 0)

    def test_a_failed_write_leaves_the_old_policy_and_no_audit_row(self):
        with mock.patch.object(cost.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                autotune.apply_battery_autotune(self.con, self.policy)
        with open(self.policy) as f:
            self.assertEqual(json.load(f), self.original)          # not truncated
        self.assertEqual(self._audit_rows(), [])                   # nothing claimed
        self.assertEqual(glob.glob(os.path.join(self.dir, ".policy.json.*")), [])

    def test_a_crash_while_serialising_never_touches_the_policy(self):
        with mock.patch.object(cost.json, "dump", side_effect=RuntimeError("killed")):
            with self.assertRaises(RuntimeError):
                autotune.apply_battery_autotune(self.con, self.policy)
        with open(self.policy) as f:
            self.assertEqual(json.load(f), self.original)
        self.assertEqual(self._audit_rows(), [])

    def test_a_good_write_changes_the_file_then_records_it(self):
        order = []
        real_write, real_rec = cost.write_json_atomic, _db.record_autotune
        with mock.patch.object(autotune, "write_json_atomic",
                               side_effect=lambda *a: (order.append("file"), real_write(*a))[1]), \
             mock.patch.object(autotune._db, "record_autotune",
                               side_effect=lambda *a, **k: (order.append("audit"), real_rec(*a, **k))[1]):
            res = autotune.apply_battery_autotune(self.con, self.policy)
        self.assertEqual(order, ["file", "audit"])
        self.assertEqual(res["changed"], {"prepeak_topup_enabled": (False, True)})
        with open(self.policy) as f:
            got = json.load(f)
        self.assertEqual(got, dict(self.original, prepeak_topup_enabled=True))
        self.assertEqual(len(self._audit_rows()), 1)
        self.assertEqual(os.listdir(self.dir).count("policy.json"), 1)
        self.assertEqual(glob.glob(os.path.join(self.dir, ".policy.json.*")), [])

    def test_write_json_atomic_keeps_the_file_mode(self):
        os.chmod(self.policy, 0o640)
        cost.write_json_atomic(self.policy, {"a": 1})
        self.assertEqual(os.stat(self.policy).st_mode & 0o777, 0o640)
        with open(self.policy) as f:
            self.assertEqual(json.load(f), {"a": 1})


# =====================================================================================
# 14 (+6). reconcile: bounded, skipped when exports are not what the miss is about
# =====================================================================================
class ReconcileIsBounded(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "rateplan.calib.json")
        p = mock.patch.object(cost, "_calib_path", return_value=self.path)
        p.start(); self.addCleanup(p.stop)

    def _est(self, total, credit, tax_frac=0.05):
        subtotal = total / (1 + tax_frac)
        return {"total": total, "subtotal": subtotal, "tax": subtotal * tax_frac,
                "export_credit": -credit}

    def test_a_small_miss_moves_the_scale_proportionally(self):
        r = cost.reconcile(self._est(100.0, 20.0), 102.1)        # $2 less credit needed
        self.assertAlmostEqual(r["new_export_scale"], 0.9, places=3)
        self.assertIsNone(r["skipped"])

    def test_the_scale_is_clamped_at_both_ends(self):
        lo = cost.reconcile(self._est(100.0, 20.0), 150.0)       # would be negative
        self.assertEqual(lo["new_export_scale"], cost.EXPORT_SCALE_MIN)
        os.remove(self.path)
        hi = cost.reconcile(self._est(100.0, 20.0), 30.0)        # would be ~4.3x
        self.assertEqual(hi["new_export_scale"], cost.EXPORT_SCALE_MAX)

    def test_no_update_when_the_export_credit_is_under_five_percent_of_the_bill(self):
        with open(self.path, "w") as f:
            json.dump({"export_scale": 1.2, "import_scale": 1.0, "history": []}, f)
        r = cost.reconcile(self._est(100.0, 3.0), 110.0)
        self.assertEqual(r["new_export_scale"], 1.2)
        self.assertIn("under 5%", r["skipped"])
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved["export_scale"], 1.2)
        self.assertIn("skipped", saved["history"][-1])           # still on the record

    def test_the_calibration_file_is_replaced_not_truncated(self):
        with open(self.path, "w") as f:
            json.dump({"export_scale": 1.0, "import_scale": 1.0, "history": []}, f)
        with mock.patch.object(cost.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                cost.reconcile(self._est(100.0, 20.0), 102.1)
        with open(self.path) as f:
            self.assertEqual(json.load(f)["export_scale"], 1.0)
        self.assertEqual([n for n in os.listdir(self.dir) if n != "rateplan.calib.json"], [])


# =====================================================================================
# 7. lp_live: a charge is a grid charge when it exceeds PV SURPLUS, as in the backtest
# =====================================================================================
class LiveIntentMatchesTheBacktest(unittest.TestCase):
    def _decide(self, solar_kw, load_kw, chg_kw):
        pol = Policy(reserve_floor_pct=20, safety_soc_pct=0, full_target_pct=95,
                     battery_capacity_kwh=20.0)
        step = dispatch.Step(ts=_ts("2026-10-01", 12), dt_h=0.25, load_kw=load_kw, solar_kw=solar_kw)
        plan = dispatch.DispatchPlan(steps=[step], charge_kw=[chg_kw], discharge_kw=[0.0],
                                     soc_kwh=[10.5], status="optimal")
        with mock.patch.object(lp_live.dispatch, "HAVE_SOLVER", True), \
             mock.patch.object(lp_live.forecast, "forecast_steps", return_value=[step]), \
             mock.patch.object(lp_live.dispatch, "solve", return_value=plan):
            return lp_live.lp_decide(None, None, pol, dt.datetime(2026, 10, 1, 12), 50.0)

    def test_a_charge_bigger_than_the_surplus_is_a_grid_charge(self):
        """3 kW of sun, a 2.5 kW house: 0.5 kW of surplus. A 2 kW charge is 1.5 kW of grid
        -- the backtest executes it as GRID-CHARGE; live called it PV-CHARGE (2 < 3)."""
        cfg, reason, intent = self._decide(solar_kw=3.0, load_kw=2.5, chg_kw=2.0)
        self.assertEqual(intent, "GRID-CHARGE")
        self.assertEqual(cfg["ACDCForceCHGEN"], 1)
        self.assertIn("pv_surplus=0.50kW", reason)

    def test_a_charge_within_the_surplus_is_a_pv_charge(self):
        cfg, _reason, intent = self._decide(solar_kw=3.0, load_kw=0.5, chg_kw=2.0)
        self.assertEqual(intent, "PV-CHARGE")
        self.assertEqual(cfg["ACDCForceCHGEN"], 0)

    def test_live_and_backtest_agree_on_the_same_bucket(self):
        """simulate.intent_strategy is what the tournament runs; same inputs, same call."""
        from solar_follower.adaptive import simulate
        for solar, load, chg in ((3.0, 2.5, 2.0), (3.0, 0.5, 2.0), (0.0, 1.0, 4.0), (5.0, 4.9, 0.2)):
            with self.subTest(solar=solar, load=load, chg=chg):
                ts = _ts("2026-10-01", 12)
                surplus_w = max(0.0, solar - load) * 1000.0
                strat = simulate.intent_strategy({ts: (chg * 1000.0, 0.0, surplus_w)}, 900)
                _dis, chg_w = strat(dt.datetime.fromtimestamp(ts), False, (load - solar) * 1000.0,
                                    10.0, 20.0, None)
                backtest_grid = chg_w >= chg * 1000.0 and chg * 1000.0 > surplus_w + 50.0
                _cfg, _r, intent = self._decide(solar, load, chg)
                self.assertEqual(intent == "GRID-CHARGE", backtest_grid)


# =====================================================================================
# 8 + 9. planner: ACTUAL gets the residual credit; the span is half-open
# =====================================================================================
def _span_tariff():
    s = RateSeason("all", "01-01", "12-31", [
        RateWindow(17, 20, 0.60, "on-peak", peak=True, export_price=0.10),
        RateWindow(0, 17, 0.20, "off-peak", peak=False, export_price=0.10),
        RateWindow(20, 24, 0.20, "off-peak", peak=False, export_price=0.10)])
    return Tariff(name="t", seasons=[s], nbc_per_kwh=0.05, tax_frac=0.10,
                  fixed_daily=1.00, monthly_credit=30.0)


class SpanScoring(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.t = _span_tariff()
        self.pol = Policy(battery_capacity_kwh=20.0, charge_derate=0.8, reserve_floor_pct=15,
                          peak_target_floor_pct=15, full_target_pct=95, safety_soc_pct=0)
        p = mock.patch.object(dispatch, "HAVE_SOLVER", False)      # heuristics are enough here
        p.start(); self.addCleanup(p.stop)

    def _db(self, soc_from, soc_to, n_days=2, trailing_midnight=False):
        rows = []
        total = n_days * 288
        for i in range(total):
            ts = _ts("2026-07-06") + i * 300
            soc = soc_from + (soc_to - soc_from) * i / (total - 1)
            rows.append((ts, 2000.0, soc, 2500.0, 500.0))
        if trailing_midnight:
            rows.append((_ts(_day("2026-07-06", n_days)), 2000.0, soc_to, 2500.0, 500.0))
        p = os.path.join(self.dir, f"s{len(os.listdir(self.dir))}.db")
        _grid_db(p, rows)
        return _db.connect(p)

    def _span(self, con, n_days=2):
        return planner.compare_span(con, self.t, self.pol, "2026-07-06",
                                    _day("2026-07-06", n_days - 1), with_forecast_lp=False)

    def test_actual_is_credited_for_the_charge_the_real_pack_gained(self):
        r = self._span(self._db(40.0, 80.0))
        a = r["actual"]
        want = (80.0 - 40.0) / 100.0 * 20.0 * r["residual_value_per_kwh"]
        self.assertAlmostEqual(a["residual_credit"], want, places=2)
        self.assertGreater(a["residual_credit"], 2.0)
        self.assertAlmostEqual(a["cost"], a["energy_cost"] - a["residual_credit"], places=2)
        self.assertEqual(a["cost"], a["adjusted_cost"])
        self.assertEqual((a["measured_start_soc_pct"], a["measured_end_soc_pct"]), (40.0, 80.0))
        # and savings are quoted against the credited figure, not the raw meter cost
        for name, v in r["strategies"].items():
            with self.subTest(strategy=name):
                self.assertAlmostEqual(r["saves_vs_actual"][name],
                                       a["adjusted_cost"] - v["adjusted_cost"], places=2)

    def test_a_pack_that_drained_is_charged_for_it(self):
        a = self._span(self._db(80.0, 40.0))["actual"]
        self.assertLess(a["residual_credit"], -2.0)
        self.assertGreater(a["cost"], a["energy_cost"])

    def test_a_flat_pack_changes_nothing(self):
        a = self._span(self._db(60.0, 60.0))["actual"]
        self.assertEqual(a["residual_credit"], 0.0)
        self.assertEqual(a["cost"], a["energy_cost"])

    def test_the_sample_on_the_closing_midnight_is_not_part_of_the_span(self):
        con = self._db(60.0, 60.0, trailing_midnight=True)
        r = self._span(con)
        self.assertEqual(r["n_samples"], 2 * 288)
        for name, v in r["strategies"].items():
            with self.subTest(strategy=name):
                self.assertEqual(sorted(v["by_day"]), ["2026-07-06", "2026-07-07"])
                self.assertEqual(sorted(v["by_day_adjusted"]), ["2026-07-06", "2026-07-07"])
        self.assertEqual(sorted(r["fidelity"]), ["2026-07-06", "2026-07-07"])

    def test_compare_day_drops_it_too(self):
        con = self._db(60.0, 60.0, n_days=1, trailing_midnight=True)
        self.assertEqual(planner.compare_day(con, self.t, self.pol, "2026-07-06")["n_samples"], 288)

    def test_lp_spans_carry_priced_buckets(self):
        """The merged LP buckets go through Buckets.merge, so they keep their prices."""
        src = cost.Buckets(); src.add(self.t, dt.datetime(2026, 7, 6, 17), 2.0, 0.0)
        merged = cost.Buckets(); merged.merge(src); merged.merge(src)
        self.assertEqual(merged.import_priced, {("on-peak", 0.60): 4.0})
        self.assertEqual(merged.import_kwh, {"on-peak": 4.0})


# =====================================================================================
# 10. "complete day" is minutes covered, not rows
# =====================================================================================
def _cadence_db(path, days):
    """days: {day: (first_hour, last_hour, step_s)}"""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                "grid_w REAL, solar_w REAL, load_w REAL, solar_day REAL, load_day REAL, "
                "grid_day REAL, batt_dsg_day REAL, batt_chg_day REAL)")
    for day, (h0, h1, step) in days.items():
        con.executemany("INSERT INTO samples VALUES (?,1,60.0,2000.0,0.0,2000.0,0,0,0,0,0)",
                        [(t,) for t in range(_ts(day, h0), _ts(day, h1), step)])
    con.commit(); con.close()
    return _db.connect(path)


class CompleteDayIsMinutesNotRows(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = _cadence_db(os.path.join(self.dir, "c.db"), {
            "2026-08-01": (0, 3, 15),        # 720 rows = THREE HOURS at 15 s
            "2026-08-02": (0, 13, 60),       # 780 rows = 13 h at 60 s
            "2026-08-03": (0, 24, 15),       # a whole day at 15 s
        })

    def test_three_hours_of_fast_logging_is_not_a_complete_day(self):
        n = self.con.execute("SELECT COUNT(*) FROM samples WHERE ts < ?",
                             (_ts("2026-08-02"),)).fetchone()[0]
        self.assertEqual(n, 720)                                    # passed the old gate
        self.assertAlmostEqual(planner.day_coverage_pct(self.con, "2026-08-01"), 12.5, places=1)
        self.assertFalse(planner.is_complete_day(self.con, "2026-08-01"))

    def test_coverage_does_not_depend_on_cadence(self):
        self.assertAlmostEqual(planner.day_coverage_pct(self.con, "2026-08-02"), 100 * 13 / 24, places=1)
        self.assertTrue(planner.is_complete_day(self.con, "2026-08-02"))
        self.assertAlmostEqual(planner.day_coverage_pct(self.con, "2026-08-03"), 100.0, places=1)

    def test_the_digest_span_skips_the_three_hour_day(self):
        seen = {}
        def fake(con, tariff, pol, d0, d1, **kw):
            seen["span"] = (d0, d1); return {}
        with mock.patch.object(D.planner, "compare_span", side_effect=fake):
            D._span_section(self.con, _span_tariff())
        self.assertEqual(seen["span"], ("2026-08-02", "2026-08-03"))

    def test_strategy_viz_excludes_it_and_reports_coverage(self):
        with mock.patch.object(strategy_viz.planner, "compare_span", return_value={}):
            out = strategy_viz.build(os.path.join(self.dir, "c.db"), RATE, POLICY, days_back=36500)
        self.assertEqual([e["day"] for e in out["excluded_days"]], ["2026-08-01"])
        self.assertAlmostEqual(out["excluded_days"][0]["cov_pct"], 12.5, places=1)
        self.assertEqual(out["min_cov_pct"], planner.MIN_DAY_COV_PCT)

    def test_strategy_viz_coverage_fraction_is_never_above_one(self):
        self.assertAlmostEqual(strategy_viz._coverage(self.con, "2026-08-03")["frac"], 1.0, places=2)
        self.assertAlmostEqual(strategy_viz._coverage(self.con, "2026-08-01")["frac"], 0.125, places=3)


# =====================================================================================
# 12. the digest ranks on the newest block, capped
# =====================================================================================
class DigestSpanIsRecentAndCapped(unittest.TestCase):
    def _span(self, days):
        d = tempfile.mkdtemp()
        con = _cadence_db(os.path.join(d, "c.db"), {day: (0, 24, 60) for day in days})
        seen = {}
        def fake(c, tariff, pol, d0, d1, **kw):
            seen["span"] = (d0, d1); return {}
        with mock.patch.object(D.planner, "compare_span", side_effect=fake):
            lines = D._span_section(con, _span_tariff())
        return seen.get("span"), lines

    def test_the_newest_block_wins_over_a_longer_old_one(self):
        old = [_day("2026-07-01", i) for i in range(6)]          # 07-01..07-06, six days
        new = [_day("2026-07-10", i) for i in range(3)]          # 07-10..07-12, three days
        span, _ = self._span(old + new)
        self.assertEqual(span, ("2026-07-10", "2026-07-12"))

    def test_the_block_is_capped_at_the_controller_window(self):
        days = [_day("2026-07-01", i) for i in range(30)]
        span, _ = self._span(days)
        self.assertEqual(D.SPAN_MAX_DAYS, 21)
        self.assertEqual(span, (_day("2026-07-01", 9), _day("2026-07-01", 29)))

    def test_a_lone_newest_day_does_not_fall_back_to_old_history(self):
        old = [_day("2026-07-01", i) for i in range(6)]
        span, lines = self._span(old + ["2026-07-20"])
        self.assertIsNone(span)
        self.assertTrue(any("2026-07-20" in l and "stands alone" in l for l in lines), lines)

    def test_cap_matches_the_controller(self):
        from solar_follower.adaptive import controller
        self.assertEqual(D.SPAN_MAX_DAYS, controller.MAX_EVAL_DAYS)


# =====================================================================================
# 11. the digest: --print-only applies nothing; one bad section does not sink the rest
# =====================================================================================
class DigestIsRobust(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.con = _eval_db(os.path.join(self.dir, "d.db"))
        self.con.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER, "
                         "desired_cool_f REAL, desired_heat_f REAL, any_occupied INTEGER)")
        for i in range(60):
            self.con.execute("INSERT INTO hvac VALUES (?,1,70.0,60.0,1)", (i,))
        for i in (1, 2, 3):
            for strat, c in (("rule", 10.0), ("planner", 7.0)):
                _db.record_eval(self.con, _recent_day(i), strat, 0, 0.0, 0.0, c,
                                adjusted_cost=c, high_fidelity=True)
        self.addCleanup(self.con.close)
        self.battery = os.path.join(self.dir, "policy.json")
        self.climate = os.path.join(self.dir, "climate_policy.json")
        with open(self.battery, "w") as f:
            json.dump({"prepeak_topup_enabled": False}, f)
        with open(self.climate, "w") as f:
            json.dump({"occupied_cool_f": 76.0, "occupied_heat_f": 66.0}, f)

    def _files(self):
        with open(self.battery) as b, open(self.climate) as c:
            return b.read(), c.read()

    def test_print_only_writes_nothing(self):
        before = self._files()
        report = D.build_report(self.con, None, self.climate, self.battery, apply_autotune=False)
        self.assertEqual(self._files(), before)
        self.assertEqual(_db.recent_autotune(self.con, 0), [])
        self.assertIn("NOT applied", report)
        self.assertIn("planner leads", report)       # still says what it sees

    def test_the_flag_reaches_build_report(self):
        argv = ["daily", "--db", os.path.join(self.dir, "d.db"), "--print-only",
                "--climate-policy", self.climate, "--battery-policy", self.battery]
        before = self._files()
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"), \
             mock.patch.object(D, "send_ntfy") as send:
            D.main()
        self.assertEqual(self._files(), before)
        send.assert_not_called()

    def test_a_normal_run_still_applies_both(self):
        report = D.build_report(self.con, None, self.climate, self.battery)
        with open(self.battery) as f:
            self.assertTrue(json.load(f)["prepeak_topup_enabled"])
        with open(self.climate) as f:
            self.assertEqual(json.load(f)["occupied_cool_f"], 75.0)
        self.assertIn("battery.prepeak_topup_enabled: False -> True", report)

    def test_one_failing_section_does_not_hide_the_rest(self):
        for name in ("_span_section", "_hvac_cost_section", "_climate_section", "_ev_section"):
            with self.subTest(section=name):
                with open(self.battery, "w") as f:
                    json.dump({"prepeak_topup_enabled": False}, f)
                with mock.patch.object(D, name, side_effect=RuntimeError("boom")):
                    report = D.build_report(self.con, None, self.climate, self.battery)
                self.assertIn("SECTION FAILED: RuntimeError: boom", report)
                self.assertIn("== System health ==", report)
                self.assertIn("battery.prepeak_topup_enabled: False -> True", report)

    def test_a_failing_autotune_is_reported_not_raised(self):
        with mock.patch.object(D, "apply_battery_autotune", side_effect=OSError("disk full")):
            report = D.build_report(self.con, None, self.climate, self.battery)
        self.assertIn("battery: AUTO-TUNE FAILED -- OSError: disk full", report)
        self.assertIn("== System health ==", report)

    def test_changes_from_the_last_48_hours_are_listed(self):
        now = int(time.time())
        _db.record_autotune(self.con, now - 20 * 3600, "battery", "prepeak_topup_enabled",
                            True, False, "yesterday's flip", "{}")
        _db.record_autotune(self.con, now - 72 * 3600, "climate", "occupied_cool_f",
                            77.0, 76.0, "three days ago", "{}")
        report = D.build_report(self.con, None, self.climate, self.battery, apply_autotune=False)
        self.assertIn("yesterday's flip", report)
        self.assertNotIn("three days ago", report)
        self.assertIn("changes in the last 48 h (1):", report)


# =====================================================================================
# 13. watchdog dedupe: an episode that ends takes its stamp with it
# =====================================================================================
class WatchdogDedupe(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "state.json")
        notify = os.path.join(self.dir, "notify.json")
        with open(notify, "w") as f:
            json.dump({"ntfy_topic": "t"}, f)
        self.argv = ["watchdog", "--db", ":unused:", "--notify-config", notify,
                     "--state", self.state]

    def _runs(self, per_run_alerts, extra_argv=()):
        """Run main() once per entry; returns the list of alert names paged, in order."""
        with mock.patch.object(W._db, "connect", return_value=None), \
             mock.patch.object(W, "check", side_effect=per_run_alerts), \
             mock.patch.object(W, "send_ntfy", return_value=True) as send, \
             mock.patch.object(sys, "argv", self.argv + list(extra_argv)), \
             mock.patch("builtins.print"):
            for _ in per_run_alerts:
                W.main()
        return [c.kwargs["title"].split(": ")[1] for c in send.call_args_list]

    def _stamps(self):
        with open(self.state) as f:
            return json.load(f)

    def test_a_persisting_fault_still_pages_once(self):
        idle = [("idle", "array idle 20 min")]
        self.assertEqual(self._runs([idle, [("idle", "array idle 30 min")], idle]), ["idle"])

    def test_a_new_episode_within_the_repeat_window_pages_again(self):
        idle = [("idle", "array idle")]
        self.assertEqual(self._runs([idle, [], idle]), ["idle", "idle"])

    def test_a_cleared_alert_leaves_no_stamp(self):
        self._runs([[("idle", "x"), ("mode", "y")], [("mode", "y")]])
        self.assertEqual(list(self._stamps()), ["mode"])
        self._runs([[]])
        self.assertEqual(self._stamps(), {})

    def test_each_mode_reassert_event_pages(self):
        first = ("mode_reassert", "At 10-04 09:05 the unit read back ESTG ...")
        second = ("mode_reassert", "At 10-04 09:25 the unit read back ESTG ...")
        paged = self._runs([[first], [first, second], [first, second]])
        self.assertEqual(paged, ["mode_reassert", "mode_reassert"])

    def test_a_stamp_from_the_future_does_not_suppress(self):
        """No RTC: a stamp written while the clock ran ahead is not 'paged recently'."""
        with open(self.state, "w") as f:
            json.dump({"idle": time.time() + 30 * 86400}, f)
        self.assertTrue(W._due("idle", self.state))
        self.assertEqual(self._runs([[("idle", "x")]]), ["idle"])
        self.assertLessEqual(self._stamps()["idle"], time.time())    # and it is corrected

    def test_a_recent_stamp_still_suppresses_and_an_old_one_does_not(self):
        with open(self.state, "w") as f:
            json.dump({"a": time.time() - 60, "b": time.time() - W.ALERT_REPEAT_S - 1}, f)
        self.assertFalse(W._due("a", self.state))
        self.assertTrue(W._due("b", self.state))
        self.assertTrue(W._due("never-seen", self.state))

    def test_print_only_touches_no_state(self):
        with open(self.state, "w") as f:
            json.dump({"idle": 123.0}, f)
        self.assertEqual(self._runs([[]], extra_argv=["--print-only"]), [])
        self.assertEqual(self._stamps(), {"idle": 123.0})

    def test_a_corrupt_state_file_is_treated_as_empty(self):
        with open(self.state, "w") as f:
            f.write("[1, 2")
        self.assertEqual(self._runs([[("idle", "x")]]), ["idle"])
        self.assertIn("idle", self._stamps())


if __name__ == "__main__":
    unittest.main()
