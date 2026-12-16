"""Offline tests for climate/battery auto-tune (bounded, logged, whitelist-only) and
the daily report builder. Temp SQLite DB + temp policy JSON files, no network."""
import json, os, sqlite3, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.climate import autotune as CA
from solar_follower.adaptive import autotune as BA
from solar_follower.common.notify import send_ntfy
from solar_follower.report import daily as D


def _make_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER, "
               "desired_cool_f REAL, desired_heat_f REAL, any_occupied INTEGER)")
    con.execute("CREATE TABLE strategy_eval (ts INTEGER, day TEXT, strategy TEXT, "
               "import_kwh REAL, export_kwh REAL, cost REAL, detail TEXT, "
               "PRIMARY KEY (day, strategy))")
    con.commit()
    return con


class TestClimateAutotune(unittest.TestCase):
    def setUp(self):
        self.dbpath = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.dbpath)
        self.policy_path = tempfile.mktemp(suffix=".json")
        self.addCleanup(self.con.close)
        for p in (self.dbpath, self.policy_path):
            self.addCleanup(lambda p=p: os.path.exists(p) and os.remove(p))

    def _seed_occupied(self, n, cool, heat):
        for i in range(n):
            self.con.execute("INSERT INTO hvac VALUES (?,1,?,?,1)", (i, cool, heat))
        self.con.commit()

    def test_not_enough_samples_no_change(self):
        self._seed_occupied(10, 76.0, 70.0)
        result = CA.apply_climate_autotune(self.con, self.policy_path, min_samples=50)
        self.assertEqual(result["changed"], {})
        self.assertIsNone(result["learned"])

    def test_nudges_gradually_not_instantly(self):
        with open(self.policy_path, "w") as f:
            json.dump({"occupied_cool_f": 74.0, "_comment": "keep me"}, f)
        self._seed_occupied(60, 78.0, 70.0)   # household actually runs it at 78F
        result = CA.apply_climate_autotune(self.con, self.policy_path, min_samples=50, max_step_f=1.0)
        self.assertEqual(result["changed"]["occupied_cool_f"], (74.0, 75.0))  # +1 step, not jump to 78

    def test_preserves_comment_keys_in_file(self):
        with open(self.policy_path, "w") as f:
            json.dump({"occupied_cool_f": 74.0, "_comment": "keep me"}, f)
        self._seed_occupied(60, 78.0, 70.0)
        CA.apply_climate_autotune(self.con, self.policy_path, min_samples=50)
        with open(self.policy_path) as f:
            raw = json.load(f)
        self.assertEqual(raw["_comment"], "keep me")

    def test_never_exceeds_safety_ceiling(self):
        with open(self.policy_path, "w") as f:
            json.dump({"occupied_cool_f": 89.5, "safety_ceiling_f": 90.0}, f)
        self._seed_occupied(60, 200.0, 70.0)   # absurd target, safety must clamp
        result = CA.apply_climate_autotune(self.con, self.policy_path, min_samples=50, max_step_f=5.0)
        self.assertLessEqual(result["changed"]["occupied_cool_f"][1], 90.0)

    def test_logs_to_autotune_log(self):
        with open(self.policy_path, "w") as f:
            json.dump({"occupied_cool_f": 74.0}, f)
        self._seed_occupied(60, 78.0, 70.0)
        CA.apply_climate_autotune(self.con, self.policy_path, min_samples=50)
        row = self.con.execute("SELECT * FROM autotune_log WHERE domain='climate'").fetchone()
        self.assertEqual(row["field"], "occupied_cool_f")

    def test_deadband_suppresses_tiny_change(self):
        with open(self.policy_path, "w") as f:
            json.dump({"occupied_cool_f": 74.0}, f)
        self._seed_occupied(60, 74.1, 70.0)   # barely different
        result = CA.apply_climate_autotune(self.con, self.policy_path, min_samples=50)
        self.assertEqual(result["changed"], {})


class TestBatteryAutotune(unittest.TestCase):
    def setUp(self):
        self.dbpath = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.dbpath)
        self.policy_path = tempfile.mktemp(suffix=".json")
        self.addCleanup(self.con.close)
        for p in (self.dbpath, self.policy_path):
            self.addCleanup(lambda p=p: os.path.exists(p) and os.remove(p))

    def _seed_days(self, rule_costs, planner_costs):
        import datetime as dt
        n = len(rule_costs)
        for i, (r, p) in enumerate(zip(rule_costs, planner_costs)):
            day = (dt.date.today() - dt.timedelta(days=n - i)).isoformat()
            self.con.execute("INSERT INTO strategy_eval VALUES (0,?,?,0,0,?,'{}')", (day, "rule", r))
            self.con.execute("INSERT INTO strategy_eval VALUES (0,?,?,0,0,?,'{}')", (day, "planner", p))
        self.con.commit()

    def test_never_touches_safety_fields(self):
        # whitelist-by-construction: confirm the module CANNOT reference a safety field
        for f in ("safety_soc_pct", "reserve_floor_pct", "peak_target_floor_pct",
                 "full_target_pct", "grid_charge_emergency_pct"):
            self.assertNotIn(f, BA.TUNABLE_FIELDS)
        self.assertEqual(BA.TUNABLE_FIELDS, ("prepeak_topup_enabled",))

    def test_not_enough_days_no_change(self):
        self._seed_days([5.0], [4.0])   # only 1 day each, need MIN_DAYS
        result = BA.apply_battery_autotune(self.con, self.policy_path)
        self.assertEqual(result["changed"], {})

    def test_planner_wins_clearly_enables_topup(self):
        with open(self.policy_path, "w") as f:
            json.dump({"prepeak_topup_enabled": False}, f)
        self._seed_days([10, 10, 10, 10], [7, 7, 7, 7])   # planner clearly cheaper
        result = BA.apply_battery_autotune(self.con, self.policy_path)
        self.assertEqual(result["changed"]["prepeak_topup_enabled"], (False, True))

    def test_rule_wins_clearly_disables_topup(self):
        with open(self.policy_path, "w") as f:
            json.dump({"prepeak_topup_enabled": True}, f)
        self._seed_days([7, 7, 7, 7], [10, 10, 10, 10])   # rule clearly cheaper
        result = BA.apply_battery_autotune(self.con, self.policy_path)
        self.assertEqual(result["changed"]["prepeak_topup_enabled"], (True, False))

    def test_marginal_difference_does_not_flip_flop(self):
        with open(self.policy_path, "w") as f:
            json.dump({"prepeak_topup_enabled": True}, f)
        self._seed_days([10.0, 10.0, 10.0], [9.9, 9.9, 9.9])   # <5% -- below MARGIN_FRAC
        result = BA.apply_battery_autotune(self.con, self.policy_path)
        self.assertEqual(result["changed"], {})

    def test_evidence_recorded_with_full_comparison(self):
        with open(self.policy_path, "w") as f:
            json.dump({"prepeak_topup_enabled": False}, f)
        self._seed_days([10, 10, 10], [7, 7, 7])
        BA.apply_battery_autotune(self.con, self.policy_path)
        row = self.con.execute("SELECT * FROM autotune_log WHERE domain='battery'").fetchone()
        ev = json.loads(row["evidence_json"])
        self.assertIn("rule_cost", ev)
        self.assertIn("planner_cost", ev)


class TestNotify(unittest.TestCase):
    def test_returns_false_on_network_error_not_raise(self):
        with mock.patch("solar_follower.common.notify.urllib.request.urlopen",
                       side_effect=OSError("no network")):
            ok = send_ntfy("some-topic", "hello")
        self.assertFalse(ok)

    def test_returns_true_on_2xx(self):
        cm = mock.MagicMock()
        cm.__enter__.return_value = mock.Mock(status=200)
        with mock.patch("solar_follower.common.notify.urllib.request.urlopen", return_value=cm):
            ok = send_ntfy("some-topic", "hello")
        self.assertTrue(ok)


class TestHealthSection(unittest.TestCase):
    def setUp(self):
        self.dbpath = tempfile.mktemp(suffix=".db")
        self.con = sqlite3.connect(self.dbpath)
        self.con.row_factory = sqlite3.Row
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.dbpath) and os.remove(self.dbpath))

    def test_missing_table_flagged(self):
        lines = D._health_section(self.con)
        self.assertTrue(any("table missing entirely" in l for l in lines))

    def test_fresh_table_reported_ok(self):
        import time
        self.con.execute("CREATE TABLE samples (ts INTEGER)")
        self.con.execute("INSERT INTO samples VALUES (?)", (int(time.time()),))
        self.con.commit()
        lines = D._health_section(self.con)
        self.assertTrue(any("battery logger: OK" in l for l in lines))

    def test_stale_table_flagged(self):
        self.con.execute("CREATE TABLE samples (ts INTEGER)")
        self.con.execute("INSERT INTO samples VALUES (0)")   # epoch -- ancient
        self.con.commit()
        lines = D._health_section(self.con)
        self.assertTrue(any("STALE" in l for l in lines))


    def test_fresh_but_only_failure_rows_flagged(self):
        """A collector that keeps running but only writes ok=0 miss rows (e.g. an expired
        ecobee token) must NOT read as healthy -- the exact failure that once hid a
        thermostat outage until the process happened to die outright. Freshness on an ok-bearing
        table counts only successful rows."""
        import time
        now = int(time.time())
        self.con.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER)")
        # a fresh MISS row (ok=0) plus an old success -> should still be STALE
        self.con.execute("INSERT INTO hvac (ts, ok) VALUES (?, 0)", (now,))
        self.con.execute("INSERT INTO hvac (ts, ok) VALUES (?, 1)", (0,))  # ancient success
        self.con.commit()
        lines = D._health_section(self.con)
        self.assertTrue(any("ecobee collector: STALE" in l for l in lines),
                        f"ok=0 stream should read stale, got: {lines}")

    def test_fresh_success_row_reported_ok(self):
        import time
        now = int(time.time())
        self.con.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER)")
        self.con.execute("INSERT INTO hvac (ts, ok) VALUES (?, 1)", (now,))
        self.con.commit()
        lines = D._health_section(self.con)
        self.assertTrue(any("ecobee collector: OK" in l for l in lines))


class TestTopupAssessmentReason(unittest.TestCase):
    """The digest must distinguish "not enough days" from "days, but no clear winner" --
    conflating them hid that the real blocker was the 5% margin, not data."""
    def setUp(self):
        self.dbpath = tempfile.mktemp(suffix=".db")
        self.con = _make_db(self.dbpath)
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.dbpath) and os.remove(self.dbpath))

    def _seed_days(self, rule_costs, planner_costs):
        import datetime as dt
        n = len(rule_costs)
        for i, (r, p) in enumerate(zip(rule_costs, planner_costs)):
            day = (dt.date.today() - dt.timedelta(days=n - i)).isoformat()
            self.con.execute("INSERT INTO strategy_eval VALUES (0,?,?,0,0,?,'{}')", (day, "rule", r))
            self.con.execute("INSERT INTO strategy_eval VALUES (0,?,?,0,0,?,'{}')", (day, "planner", p))
        self.con.commit()

    def test_no_days_says_no_days(self):
        r = BA.assess_topup_toggle(self.con)
        self.assertIsNone(r["evidence"])
        self.assertIn("no backtested days", r["reason"])

    def test_too_few_days_reports_the_count(self):
        self._seed_days([5.0], [4.0])
        r = BA.assess_topup_toggle(self.con)
        self.assertIsNone(r["evidence"])
        self.assertIn("1/3 evaluated days", r["reason"])

    def test_enough_days_but_within_noise_says_so_not_day_shortage(self):
        # plenty of days, margin under the bar
        self._seed_days([10.0, 10.0, 10.0, 10.0], [10.4, 10.4, 10.4, 10.4])
        r = BA.assess_topup_toggle(self.con)
        self.assertIsNone(r["evidence"])
        self.assertIn("within noise", r["reason"])
        self.assertNotIn("evaluated days so far", r["reason"])

    def test_reason_surfaces_in_the_digest_line(self):
        self._seed_days([10.0, 10.0, 10.0, 10.0], [10.4, 10.4, 10.4, 10.4])
        policy_path = tempfile.mktemp(suffix=".json")
        self.addCleanup(lambda: os.path.exists(policy_path) and os.remove(policy_path))
        battery = BA.apply_battery_autotune(self.con, policy_path)
        lines = D._autotune_section({"changed": {}, "learned": None}, battery)
        self.assertTrue(any("within noise" in l for l in lines), lines)


class TestEvalSampleCoverageGate(unittest.TestCase):
    """Which days are eligible to be scored, and how a logger outage splits the record.

    A day the logger mostly missed must not be scored -- the backtest replays only the
    samples it has, so a partial day yields a small, non-comparable bill (an
    earlier mis-tune). And an outage must SPLIT the run rather than being bridged: state of charge
    cannot be carried across a gap where the battery's real behaviour is unknown."""
    def setUp(self):
        self.dbpath = tempfile.mktemp(suffix=".db")
        self.con = sqlite3.connect(self.dbpath)
        self.con.row_factory = sqlite3.Row
        self.con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, "
                        "soc_pct REAL, load_w REAL, solar_w REAL)")
        self.con.commit()
        self.addCleanup(self.con.close)
        self.addCleanup(lambda: os.path.exists(self.dbpath) and os.remove(self.dbpath))

    def _seed_day(self, day, n_ok):
        import datetime as dt
        base = int(dt.datetime.strptime(day, "%Y-%m-%d").timestamp())
        for i in range(n_ok):
            self.con.execute("INSERT OR REPLACE INTO samples VALUES (?,1,50.0,2000.0,0.0)",
                            (base + i * 60,))
        self.con.commit()

    def test_partial_day_is_not_eligible(self):
        from solar_follower.adaptive import controller as C
        self._seed_day("2026-01-04", 122)      # a stub day with few samples
        self._seed_day("2026-01-05", 1153)
        self._seed_day("2026-01-06", 1153)
        blocks = C.contiguous_blocks(self.con)
        flat = [d for b in blocks for d in b]
        self.assertNotIn("2026-01-04", flat, "a 122-sample day must not be scoreable")
        self.assertIn("2026-01-05", flat)

    def test_outage_splits_the_run_rather_than_bridging_it(self):
        from solar_follower.adaptive import controller as C
        # dates well in the past: distinct_days() excludes today, which is incomplete
        for d in ("2026-07-06", "2026-07-07"):
            self._seed_day(d, 1153)
        # 07-08 / 07-09 are a total outage -- no ok rows at all
        for d in ("2026-07-10", "2026-07-11"):
            self._seed_day(d, 1153)
        blocks = C.contiguous_blocks(self.con)
        self.assertEqual(len(blocks), 2, f"outage should split the record, got {blocks}")
        self.assertEqual(blocks[0], ["2026-07-06", "2026-07-07"])
        self.assertEqual(blocks[1], ["2026-07-10", "2026-07-11"])

    def test_contiguous_days_form_one_block(self):
        from solar_follower.adaptive import controller as C
        for d in ("2026-07-06", "2026-07-07", "2026-07-08"):
            self._seed_day(d, 1153)
        self.assertEqual(C.contiguous_blocks(self.con),
                         [["2026-07-06", "2026-07-07", "2026-07-08"]])

    def test_span_is_seeded_from_real_logged_soc_not_a_constant(self):
        from solar_follower.adaptive import planner as P
        import datetime as dt
        base = int(dt.datetime.strptime("2026-01-05", "%Y-%m-%d").timestamp())
        self.con.execute("INSERT OR REPLACE INTO samples VALUES (?,1,73.5,2000.0,0.0)", (base,))
        self.con.commit()
        got = P.first_logged_soc(self.con, base - 10, base + 86400)
        self.assertEqual(got, 73.5, "the simulation must start from the pack's real SoC")


class TestPortLock(unittest.TestCase):
    """The UDP 11018 mutex: mutual exclusion when it can, never a hard failure."""
    def test_second_holder_waits_then_times_out_fail_open(self):
        from solar_follower.common import portlock
        d = tempfile.mkdtemp()
        with portlock.hold("t", lock_dir=d) as first:
            self.assertTrue(first)
            with portlock.hold("t", timeout_s=0.2, lock_dir=d) as second:
                self.assertFalse(second, "must not acquire while held")

    def test_lock_released_after_block(self):
        from solar_follower.common import portlock
        d = tempfile.mkdtemp()
        with portlock.hold("t", lock_dir=d):
            pass
        with portlock.hold("t", timeout_s=0.5, lock_dir=d) as again:
            self.assertTrue(again)

    def test_unwritable_lock_dir_fails_open_rather_than_raising(self):
        from solar_follower.common import portlock
        with portlock.hold("t", lock_dir="/proc/nonexistent/nope") as got:
            self.assertFalse(got)


if __name__ == "__main__":
    unittest.main()
