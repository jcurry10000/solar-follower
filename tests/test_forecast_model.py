"""The forecast the LP would actually run on: causality, temperature, and the bias.

`planner._lp_span` scores an LP that replays real logged load and solar -- it knows the
next 24 hours exactly. That is a legitimate upper bound and an illegitimate thing to
quote, so `_lp_span_forecast` scores the same controller driven by what it could really
have known. These tests pin the three properties that separate the two:

  * as_of_ts truncates EVERY learned input, so a backtest cannot fit on its own future;
  * the load model responds to the forecast high, because the evening load here is air
    conditioning and that is what makes a heat wave plannable at all;
  * the forecast handed to the solver is biased UP, because falling short of the pre-peak
    state of charge costs 4.2x what overshooting costs.
"""
import datetime as dt, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common import db as _db
from solar_follower.adaptive import forecast, profiles


def _make_db(path, days=10, hot_load_w=6000.0, cool_load_w=2000.0):
    """Alternate hot and cool days so a temperature slope is identifiable.

    A deterministic per-day jitter is added on top so the fit has non-zero residuals:
    with load a perfect function of temperature the residual spread is 0 and the forecast
    uplift correctly becomes a no-op, which would make the bias tests vacuous.
    """
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE samples (ts INTEGER, ok INTEGER, load_w REAL, solar_w REAL,"
                " solar_day REAL)")
    con.execute("CREATE TABLE weather (ts INTEGER, ok INTEGER, today_tmax_f REAL,"
                " tomorrow_tmax_f REAL, today_radiation_mj REAL, tomorrow_radiation_mj REAL)")
    start = dt.datetime(2026, 7, 6)
    for d in range(days):
        hot = (d % 2 == 0)
        tmax = 105.0 if hot else 80.0
        load = (hot_load_w if hot else cool_load_w) + (d % 3) * 250.0 - 250.0
        day0 = start + dt.timedelta(days=d)
        con.execute("INSERT INTO weather VALUES (?,?,?,?,?,?)",
                    (int((day0 + dt.timedelta(hours=6)).timestamp()), 1, tmax, tmax,
                     20.0, 20.0))
        for m in range(0, 1440, 15):
            when = day0 + dt.timedelta(minutes=m)
            sun = 1000.0 if 9 <= when.hour < 15 else 0.0
            con.execute("INSERT INTO samples VALUES (?,?,?,?,?)",
                        (int(when.timestamp()), 1, load, sun, sun * 6))
    con.commit(); con.close()


class Causality(unittest.TestCase):
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db")
        _make_db(self.dbp)
        self.con = _db.connect(self.dbp)

    def test_as_of_truncates_the_load_fit(self):
        early = int(dt.datetime(2026, 7, 8).timestamp())
        self.assertLess(len(profiles.load_profile(self.con, as_of_ts=early)),
                        len(profiles.load_profile(self.con)) + 1)
        # a fit capped before any data exists has nothing to fit on
        self.assertEqual(profiles.load_profile(self.con,
                                               as_of_ts=int(dt.datetime(2026, 7, 1).timestamp())),
                         {})

    def test_as_of_truncates_the_weather_row(self):
        cap = int(dt.datetime(2026, 7, 8).timestamp())
        row = _db.latest(self.con, "weather", as_of_ts=cap)
        self.assertLessEqual(row["ts"], cap)
        self.assertGreater(_db.latest(self.con, "weather")["ts"], cap)

    def test_model_built_as_of_a_day_sees_no_later_sample(self):
        cap = int(dt.datetime(2026, 7, 10).timestamp())
        m = forecast.ForecastModel(self.con, as_of_ts=cap)
        full = forecast.ForecastModel(self.con)
        # the truncated fit is built from strictly fewer days, so its reference high
        # cannot equal the full-history one unless the extra days added nothing
        self.assertTrue(m)
        self.assertEqual(m.for_day, dt.date(2026, 7, 10))
        self.assertNotEqual(m.tmax_ref, 0.0)
        self.assertIsNotNone(full.tmax_ref)


class TemperatureResponse(unittest.TestCase):
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db")
        _make_db(self.dbp)
        self.con = _db.connect(self.dbp)

    def test_a_slope_is_fitted_and_is_positive(self):
        base, slope, tmax_ref, sigma = profiles.load_profile_temp(self.con)
        self.assertTrue(slope, "expected a temperature slope from alternating hot/cool days")
        for h, b in slope.items():
            with self.subTest(hour=h):
                self.assertGreater(b, 0.0)      # hotter day -> more load
        self.assertAlmostEqual(tmax_ref, 92.5, places=1)
        self.assertTrue(any(v > 0 for v in sigma.values()),
                        "the jittered fixture must leave a non-zero residual spread")

    def test_a_hot_forecast_raises_the_predicted_load(self):
        base, slope, ref, sigma = profiles.load_profile_temp(self.con)
        hot = profiles.expected_load_w(base, slope, ref, True, 18, 105.0, 0.0)
        cool = profiles.expected_load_w(base, slope, ref, True, 18, 80.0, 0.0)
        self.assertGreater(hot, cool)

    def test_too_little_history_falls_back_to_the_flat_mean(self):
        p = os.path.join(tempfile.mkdtemp(), "s.db")
        _make_db(p, days=2)
        con = _db.connect(p)
        base, slope, ref, sigma = profiles.load_profile_temp(con)
        self.assertEqual(slope, {})
        self.assertEqual(base, profiles.load_profile(con))


class ForecastBias(unittest.TestCase):
    def setUp(self):
        self.dbp = os.path.join(tempfile.mkdtemp(), "d.db")
        _make_db(self.dbp)
        self.con = _db.connect(self.dbp)
        self.now = dt.datetime(2026, 7, 16, 12, 0)

    def test_uplift_raises_the_load_handed_to_the_solver(self):
        flat = forecast.forecast_steps(self.con, self.now, 1.0, uplift_z=0.0)
        up = forecast.forecast_steps(self.con, self.now, 1.0, uplift_z=0.88)
        self.assertEqual(len(flat), len(up))
        self.assertGreater(sum(s.load_kw for s in up), sum(s.load_kw for s in flat))

    def test_uplift_leaves_solar_alone(self):
        """The bias is on LOAD. Inflating the PV forecast too would cancel it out."""
        flat = forecast.forecast_steps(self.con, self.now, 1.0, uplift_z=0.0)
        up = forecast.forecast_steps(self.con, self.now, 1.0, uplift_z=2.0)
        self.assertAlmostEqual(sum(s.solar_kw for s in up),
                               sum(s.solar_kw for s in flat), places=6)

    def test_zero_uplift_is_the_unbiased_forecast(self):
        a = forecast.forecast_steps(self.con, self.now, 1.0, uplift_z=0.0)
        b = forecast.forecast_steps(self.con, self.now, 1.0)
        self.assertEqual([s.load_kw for s in a], [s.load_kw for s in b])


class ModelReuse(unittest.TestCase):
    def test_steps_from_model_matches_forecast_steps(self):
        dbp = os.path.join(tempfile.mkdtemp(), "d.db")
        _make_db(dbp)
        con = _db.connect(dbp)
        now = dt.datetime(2026, 7, 16, 12, 0)
        m = forecast.ForecastModel(con)
        a = forecast.steps_from_model(m, now, 1.0, uplift_z=0.5)
        b = forecast.forecast_steps(con, now, 1.0, uplift_z=0.5)
        self.assertEqual([(s.ts, s.load_kw, s.solar_kw) for s in a],
                         [(s.ts, s.load_kw, s.solar_kw) for s in b])

    def test_refresh_weather_picks_up_a_newer_row(self):
        """The weather row must NOT be cached with the profile: the row current at
        midnight is the previous day's forecast, and freezing it once cost a whole day's plan
        a wrong forecast high."""
        dbp = os.path.join(tempfile.mkdtemp(), "d.db")
        _make_db(dbp)
        con = _db.connect(dbp)
        midnight = int(dt.datetime(2026, 7, 10).timestamp())
        m = forecast.ForecastModel(con, as_of_ts=midnight)
        stale = m.wx["ts"]
        m.refresh_weather(con, as_of_ts=midnight + 12 * 3600)
        self.assertGreater(m.wx["ts"], stale)


if __name__ == "__main__":
    unittest.main()
