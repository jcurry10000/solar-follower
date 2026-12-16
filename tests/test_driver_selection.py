"""The controller runs on any driver: features the driver cannot do are switched off at
start-up, and a whole live tick runs against the fake driver without touching a network."""
import argparse, contextlib, io, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
import _isolate  # noqa: F401,E402
from solar_follower import drivers  # noqa: E402
from solar_follower.adaptive import controller  # noqa: E402
from solar_follower.drivers.base import Capability as C, Setting  # noqa: E402
from solar_follower.drivers.fake import FakeDriver  # noqa: E402
from solar_follower.drivers.pomcube.driver import PomcubeDriver  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _args(**kw):
    a = dict(live=True, prepos="live", follow="live", follow_burst="shadow",
             mode_guard="live")
    a.update(kw)
    return argparse.Namespace(**a)


class ResolveFeatures(unittest.TestCase):
    def test_the_pomcube_driver_keeps_every_feature(self):
        out, notes = controller.resolve_features(PomcubeDriver.CAPABILITIES, _args())
        self.assertEqual(notes, [])
        self.assertEqual(out, {"live": True, "prepos": "live", "follow": "live",
                               "follow_burst": "shadow", "mode_guard": "live",
                               "limiter": True, "clock": True, "field_restore": True})

    def test_shadow_settings_pass_through(self):
        out, _ = controller.resolve_features(PomcubeDriver.CAPABILITIES,
                                             _args(live=False, prepos="shadow",
                                                   follow="off", mode_guard="off"))
        self.assertEqual((out["live"], out["prepos"], out["follow"], out["mode_guard"]),
                         (False, "shadow", "off", "off"))

    def test_a_read_only_driver_runs_nothing_that_writes(self):
        out, notes = controller.resolve_features({C.READ_STATUS}, _args())
        self.assertEqual(out, {"live": False, "prepos": "off", "follow": "off",
                               "follow_burst": "off", "mode_guard": "off",
                               "limiter": False, "clock": False, "field_restore": False})
        self.assertTrue(any("--prepos is off" in n and "ac_output_hold" in n for n in notes))
        self.assertTrue(any("--live is off" in n and "soc_thresholds" in n for n in notes))

    def test_a_feature_already_off_is_not_reported(self):
        _, notes = controller.resolve_features({C.READ_STATUS, C.SOC_THRESHOLDS},
                                               _args(prepos="off", follow="off",
                                                     follow_burst="off", mode_guard="off"))
        self.assertFalse(any("--" in n for n in notes))

    def test_the_fake_driver_has_no_device_clock(self):
        out, notes = controller.resolve_features(FakeDriver.CAPABILITIES, _args())
        self.assertFalse(out["clock"])
        self.assertFalse(out["field_restore"])
        self.assertTrue(out["limiter"])
        self.assertEqual(out["prepos"], "live")


class RequirePomcube(unittest.TestCase):
    def test_the_bridges_refuse_another_driver(self):
        with mock.patch.dict(os.environ, {"SOLAR_FOLLOWER_DRIVER": "fake"}):
            with self.assertRaises(SystemExit) as e:
                drivers.require_pomcube("The MQTT bridge")
        self.assertIn("only with the pomcube driver", str(e.exception))
        self.assertIn("'fake'", str(e.exception))

    def test_the_bridges_accept_pomcube(self):
        with mock.patch.dict(os.environ, {"SOLAR_FOLLOWER_DRIVER": "pomcube"}):
            drivers.require_pomcube("The MQTT bridge")


class ControllerOnTheFake(unittest.TestCase):
    def test_one_live_pass_writes_the_decision_to_the_fake(self):
        # The decision depends on the time of day, so the clock is frozen at an off-peak
        # weekday morning (Tuesday 12 January 2027, 10:00); otherwise the result would depend
        # on when the test runs.
        from _frozen import FrozenClock, local_ts
        from solar_follower.adaptive import engine
        FrozenClock(local_ts(2027, 1, 12, 10)).install(
            self, modules=[m for m in (controller, engine) if hasattr(m, "_dt")])
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        fake = FakeDriver({})
        fake.settings[Setting.DISCHARGE_FLOOR_PCT.value] = 12.0    # drifted
        argv = ["controller", "--driver", "fake", "--allow-simulated", "--once", "--live",
                "--prepos", "live",
                "--follow", "live", "--mode-guard", "live",
                "--db", os.path.join(d, "t.db"), "--state", os.path.join(d, "s.json"),
                "--rate", os.path.join(ROOT, "config", "rateplan.example.json"),
                "--policy", os.path.join(ROOT, "config", "policy.example.json")]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, {"SOLAR_FOLLOWER_DATA_DIR": d}), \
                mock.patch.object(drivers, "load_driver", lambda name, env, **kw: fake), \
                mock.patch.object(controller, "_features", dict(controller._features)), \
                mock.patch.object(controller, "_device", {"codec": None}), \
                mock.patch.object(controller, "_last_applied", {}), \
                mock.patch.object(controller, "_slot_state", {"dir": None}), \
                mock.patch.object(controller, "_live_floor", {"raw": None}), \
                mock.patch.object(controller, "_limiter", dict(controller._limiter)), \
                mock.patch.object(controller, "_clock_said", {"msg": None}), \
                mock.patch.object(controller, "_follow_hold", controller._follow_hold), \
                mock.patch.object(controller, "_export_block", controller._export_block), \
                mock.patch.object(controller, "start_eval_thread", lambda *a: None), \
                contextlib.redirect_stdout(out):
            controller.main()
        text = out.getvalue()
        self.assertIn("driver fake: the clock feature is off", text)
        self.assertIn("SIMULATED DEVICE", text)
        writes = [c for c in fake.calls if c[0] == "write_settings"]
        self.assertEqual(len(writes), 1, text)
        self.assertEqual(fake.settings[Setting.DISCHARGE_FLOOR_PCT.value], 30.0)
        # Only the fake's own vocabulary reached it: no Pomcube field name.
        self.assertTrue(all(k in {s.value for s in Setting} for k in writes[0][1]), writes)


class SimulatedDriverIsRefused(unittest.TestCase):
    def test_every_program_refuses_the_fake_without_the_flag(self):
        with self.assertRaises(SystemExit) as e:
            drivers.check_simulated("fake", False, "the logger")
        self.assertIn("SIMULATED DEVICE", str(e.exception))
        self.assertIn("--allow-simulated", str(e.exception))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            drivers.check_simulated("fake", True, "the logger")
            drivers.check_simulated("pomcube", False, "the logger")
        self.assertEqual(out.getvalue().count("SIMULATED DEVICE"), 1)

    def test_the_entry_points_ask(self):
        import inspect
        from solar_follower.adaptive import engine
        from solar_follower.logger import battery
        from solar_follower.report import watchdog
        for mod in (controller, engine, battery, watchdog):
            src = inspect.getsource(mod)
            self.assertIn("--allow-simulated", src, mod.__name__)
            self.assertIn("check_simulated(", src, mod.__name__)

    def test_the_controller_stops_on_the_fake_without_the_flag(self):
        argv = ["controller", "--driver", "fake", "--once",
                "--rate", os.path.join(ROOT, "config", "rateplan.example.json"),
                "--policy", os.path.join(ROOT, "config", "policy.example.json"),
                "--db", os.path.join(tempfile.mkdtemp(), "t.db")]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(controller, "start_eval_thread", lambda *a: None):
            with self.assertRaises(SystemExit) as e:
                controller.main()
        self.assertIn("SIMULATED DEVICE", str(e.exception))


class LoggerOnTheFake(unittest.TestCase):
    def test_the_logger_stores_a_sample_from_any_driver(self):
        from solar_follower.logger import battery
        db = battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))
        fake = FakeDriver({}, soc_pct=61.5)
        with mock.patch("builtins.print"):
            self.assertTrue(battery.log_once(fake, db, snapshot_config=True))
            self.assertFalse(battery.snapshot_info(fake, db))     # no READ_INFO: skipped
        row = db.execute("SELECT ok, soc_pct, load_w, batt_w FROM samples").fetchone()
        self.assertEqual(tuple(row), (1, 61.5, 500.0, 500.0))
        self.assertEqual(db.execute("SELECT count(*) FROM config_snap WHERE kind='config'")
                         .fetchone()[0], 1)

    def test_an_offline_device_is_a_missed_sample(self):
        from solar_follower.logger import battery
        db = battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))
        fake = FakeDriver({})
        fake.offline(True)
        with mock.patch("builtins.print"):
            self.assertFalse(battery.log_once(fake, db))
        self.assertEqual(db.execute("SELECT ok FROM samples").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
