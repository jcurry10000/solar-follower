"""The mode guard: re-assert Self Sufficiency, only on evidence, capped, in the tick's own write.

What matters is the wiring in controller.tick as much as modeguard.plan: the two fields must
ride in the SAME setDeviceConfig as the tick's config (one output blip, not two), a failed
read must never produce a mode write, a lost ack must still count against the cap, and
shadow must write nothing while still leaving a row to count.
"""
import json, os, sqlite3, sys, tempfile, time, unittest
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller, modeguard
from solar_follower.adaptive.policy import Policy
from solar_follower.logger import battery

SS = {"DumpEnergy_En": 0, "Meter_En": 0}
ESTG = {"DumpEnergy_En": 1, "Meter_En": 1}


def _con():
    return battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))


def _rows(con, live=1, ages=()):
    from solar_follower.common import db
    db.ensure_mode_guard_log(con)
    now = int(time.time())
    for i, age in enumerate(ages):
        con.execute("INSERT INTO mode_guard_log (ts, from_mode, live, ok, reason) VALUES (?,?,?,?,?)",
                    (now - age - i, "EXCESS_SOLAR_TO_GRID", live, 1, "t"))
    con.commit()


class Plan(unittest.TestCase):
    def test_self_sufficiency_needs_nothing(self):
        self.assertEqual(modeguard.plan(_con(), dict(SS))[0], {})

    def test_other_mode_gets_self_sufficiency(self):
        fields, why, have = modeguard.plan(_con(), {**ESTG, "X": 1})
        self.assertEqual((fields, have), (SS, "EXCESS_SOLAR_TO_GRID"))
        self.assertIn("1/4", why)

    def test_no_read_back_never_writes(self):
        self.assertEqual(modeguard.plan(_con(), None), ({}, None, "UNKNOWN"))

    def test_cap_stops_it(self):
        con = _con(); _rows(con, ages=(60, 600, 3600, 7200))
        fields, why, _ = modeguard.plan(con, dict(ESTG))
        self.assertEqual(fields, {})
        self.assertIn("STOPPED", why)

    def test_shadow_and_old_rows_do_not_count(self):
        con = _con(); _rows(con, live=0, ages=(60, 120, 180, 240)); _rows(con, ages=(90000, 95000))
        self.assertEqual(modeguard.plan(con, dict(ESTG))[0], SS)


class Client:
    def __init__(self, cfg=None, read_fails=False, apply_exc=None):
        self.cfg, self.read_fails, self.apply_exc, self.applied = cfg, read_fails, apply_exc, []

    def get_config(self):
        if self.read_fails:
            raise RuntimeError("no reply")
        return dict(self.cfg)

    def apply_config(self, delta):
        self.applied.append(dict(delta))
        if self.apply_exc:
            raise self.apply_exc


TARGET = {"OnGridLoadDSGSOC": 1000, "OnGridLoadStopDSGSOC": 300}


class TickWiring(unittest.TestCase):
    def setUp(self):
        controller._last_applied.clear()
        self.addCleanup(controller._last_applied.clear)
        d = SimpleNamespace(mode="RULE", reason="r", config=dict(TARGET), state={})
        t = SimpleNamespace(soc_pct=90.0, solar_w=0.0)
        ext = SimpleNamespace(solar_forecast_kwh_today=None, hvac_running=False)
        for name, val in (("read_telemetry", mock.Mock(return_value=(t, "db"))),
                          ("log_shadow_modes", mock.Mock()),
                          # tick() rewrites these module globals; patching them puts back
                          # the values they had before this test.
                          ("_follow_hold", controller._follow_hold),
                          ("_export_block", controller._export_block),
                          ("_live_floor", dict(controller._live_floor))):
            p = mock.patch.object(controller, name, val); p.start(); self.addCleanup(p.stop)
        for obj, name, val in ((controller._signals, "build_signals", mock.Mock(return_value=ext)),
                               (controller.engine, "decide", mock.Mock(return_value=d)),
                               (controller.lp_live, "lp_decide", mock.Mock(return_value=(None, "", None)))):
            p = mock.patch.object(obj, name, val); p.start(); self.addCleanup(p.stop)
        p = mock.patch("builtins.print"); p.start(); self.addCleanup(p.stop)
        self.tariff = mock.Mock()
        self.con = _con()

    def _tick(self, client, guard="live"):
        controller.tick(self.con, self.tariff, Policy(), {}, client, True, "rule", guard)

    def _log(self):
        if not controller._db.has_table(self.con, "mode_guard_log"):
            return []
        return self.con.execute("SELECT from_mode, live, ok FROM mode_guard_log").fetchall()

    def test_flip_is_fixed_in_the_same_write(self):
        c = Client({**ESTG, "OnGridLoadDSGSOC": 0, "OnGridLoadStopDSGSOC": 300})
        self._tick(c)
        self.assertEqual(len(c.applied), 1)
        self.assertEqual({k: c.applied[0][k] for k in SS}, SS)
        self.assertEqual(c.applied[0]["OnGridLoadDSGSOC"], 1000)
        self.assertEqual(self._log(), [("EXCESS_SOLAR_TO_GRID", 1, 1)])

    def test_flip_alone_is_still_one_write(self):
        c = Client({**ESTG, **TARGET})
        self._tick(c)
        self.assertEqual(c.applied, [SS])

    def test_in_sync_writes_nothing(self):
        c = Client({**SS, **TARGET})
        self._tick(c)
        self.assertEqual((c.applied, self._log()), ([], []))

    def test_failed_read_never_writes_the_mode(self):
        c = Client(read_fails=True)
        self._tick(c)
        self.assertTrue(c.applied)
        self.assertFalse(any(k in c.applied[0] for k in SS))
        self.assertEqual(self._log(), [])

    def test_lost_ack_counts_and_propagates(self):
        from solar_follower.common.errors import NoAckError
        c = Client({**ESTG, **TARGET}, apply_exc=NoAckError("no ack"))
        with self.assertRaises(NoAckError):
            self._tick(c)
        self.assertEqual(self._log(), [("EXCESS_SOLAR_TO_GRID", 1, 0)])

    def test_shadow_writes_no_mode_but_logs(self):
        c = Client({**ESTG, "OnGridLoadDSGSOC": 0, "OnGridLoadStopDSGSOC": 300})
        self._tick(c, guard="shadow")
        self.assertFalse(any(k in c.applied[0] for k in SS))
        self.assertEqual(self._log(), [("EXCESS_SOLAR_TO_GRID", 0, None)])

    def test_off_does_nothing(self):
        c = Client({**ESTG, **TARGET})
        self._tick(c, guard="off")
        self.assertEqual((c.applied, self._log()), ([], []))


class Pause(unittest.TestCase):
    def _file(self, until):
        p = os.path.join(tempfile.mkdtemp(), "pause.json")
        with open(p, "w") as f:
            json.dump({"until": until, "why": "test"}, f)
        return p

    def test_active_and_expired(self):
        now = time.time()
        self.assertIsNotNone(modeguard.paused(now, self._file(now + 600)))
        self.assertIsNone(modeguard.paused(now, self._file(now - 1)))   # expires by itself

    def test_missing_or_garbage_is_not_a_pause(self):
        self.assertIsNone(modeguard.paused(path="/nonexistent/pause.json"))
        p = os.path.join(tempfile.mkdtemp(), "bad.json"); open(p, "w").write("{not json")
        self.assertIsNone(modeguard.paused(path=p))


class PausedTick(TickWiring):
    def test_paused_guard_writes_no_mode(self):
        with mock.patch.object(controller.modeguard, "paused",
                               return_value={"until": time.time() + 600, "why": "t"}):
            c = Client({**ESTG, "OnGridLoadDSGSOC": 0, "OnGridLoadStopDSGSOC": 300})
            self._tick(c)
        self.assertFalse(any(k in c.applied[0] for k in SS))
        self.assertEqual(self._log(), [("EXCESS_SOLAR_TO_GRID", 0, None)])   # shadow row

    def test_watchdog_quiet_while_paused(self):
        from solar_follower.report import watchdog as W
        from solar_follower.common import db
        con = _con()
        con.execute("INSERT INTO config_snap (ts, kind, json) VALUES (?, 'config', ?)",
                    (int(time.time()), json.dumps(ESTG)))
        con.commit()
        with mock.patch.object(W.modeguard, "paused", return_value={"until": time.time() + 60}):
            self.assertNotIn("mode", [a[0] for a in W.check(con)])
        self.assertIn("mode", [a[0] for a in W.check(con)])


def _snap(con, ts, cfg):
    con.execute("INSERT INTO config_snap (ts, kind, json) VALUES (?, 'config', ?)",
                (int(ts), json.dumps(cfg)))
    con.commit()


def _snaps(con):
    return [json.loads(r[0]) for r in
            con.execute("SELECT json FROM config_snap ORDER BY ts")]


class NoteRead(unittest.TestCase):
    """The controller's 5-min read keeps the watchdog's mode alarm fresh (the hourly
    snapshot once kept an ESTG alarm up for about an hour after the switch back)."""

    def test_records_only_a_change(self):
        con = _con(); _snap(con, time.time() - 3000, ESTG)
        self.assertTrue(modeguard.note_read(con, {**SS, **TARGET}))
        self.assertFalse(modeguard.note_read(con, {**SS, **TARGET}))
        self.assertEqual(len(_snaps(con)), 2)

    def test_first_read_is_recorded_and_ids_stripped(self):
        con = _con()
        self.assertTrue(modeguard.note_read(con, {**SS, "DevSN": "x", "IP": "y"}))
        self.assertEqual(_snaps(con), [SS])

    def test_modem_credentials_are_never_stored(self):
        con = _con()
        cred = {"apn": "a", "imsi": "i", "user": "u", "password": "p"}
        self.assertTrue(modeguard.note_read(con, {**SS, **cred}))
        self.assertEqual(_snaps(con), [SS])

    def test_logger_strips_the_same_fields(self):
        cfg = {**SS, "apn": "a", "imsi": "i", "user": "u", "password": "p", "DevSN": "x"}
        self.assertEqual(battery._strip_ids(cfg), SS)

    def test_failed_read_records_nothing(self):
        con = _con()
        self.assertFalse(modeguard.note_read(con, None))
        self.assertEqual(_snaps(con), [])


class WatchdogFreshness(TickWiring):
    def _alerts(self):
        from solar_follower.report import watchdog as W
        with mock.patch.object(W.modeguard, "paused", return_value=None):
            return [a[0] for a in W.check(self.con)]

    def test_switch_back_clears_the_alarm_on_the_next_tick(self):
        _snap(self.con, time.time() - 1800, ESTG)       # the stale hourly snapshot
        self.assertIn("mode", self._alerts())
        self._tick(Client({**SS, **TARGET}))
        self.assertNotIn("mode", self._alerts())

    def test_flip_alarms_on_the_next_tick(self):
        _snap(self.con, time.time() - 1800, SS)
        self._tick(Client({**ESTG, **TARGET}), guard="off")
        self.assertIn("mode", self._alerts())

    def test_flip_the_guard_undid_pages_as_reassert_not_mode(self):
        _snap(self.con, time.time() - 1800, SS)
        self._tick(Client({**ESTG, **TARGET}))
        self.assertEqual(self._alerts(), ["mode_reassert"])

    def test_unacked_guard_write_still_pages_mode(self):
        from solar_follower.common.errors import NoAckError
        _snap(self.con, time.time() - 1800, SS)
        with self.assertRaises(NoAckError):
            self._tick(Client({**ESTG, **TARGET}, apply_exc=NoAckError("no ack")))
        self.assertIn("mode", self._alerts())


class WatchdogPages(unittest.TestCase):
    def test_reassert_and_fight_page(self):
        from solar_follower.report import watchdog as W
        con = _con(); _rows(con, ages=(60,))
        self.assertIn("mode_reassert", [a[0] for a in W.check(con)])
        _rows(con, ages=(120, 600, 900))
        names = [a[0] for a in W.check(con)]
        self.assertIn("mode_fight", names)


if __name__ == "__main__":
    unittest.main()


class FieldRestore(unittest.TestCase):
    def _file(self, until, field="PCSLoadTrace_En", restore=1):
        p = os.path.join(tempfile.mkdtemp(), "r.json")
        with open(p, "w") as f:
            json.dump({"field": field, "restore": restore, "until": until}, f)
        return p

    def test_restores_only_after_until_and_only_on_a_bad_read_back(self):
        now = time.time()
        cfg = {"PCSLoadTrace_En": 0}
        self.assertEqual(modeguard.field_restore(cfg, now, self._file(now + 60))[0], {})
        self.assertEqual(modeguard.field_restore(cfg, now, self._file(now - 1))[0],
                         {"PCSLoadTrace_En": 1})
        self.assertEqual(modeguard.field_restore({"PCSLoadTrace_En": 1}, now,
                                                 self._file(now - 1))[0], {})

    def test_no_read_back_no_write_and_garbage_is_ignored(self):
        now = time.time()
        self.assertEqual(modeguard.field_restore(None, now, self._file(now - 1))[0], {})
        self.assertEqual(modeguard.field_restore({}, now, self._file(now - 1))[0], {})
        self.assertEqual(modeguard.field_restore({"PCSLoadTrace_En": 0}, now,
                                                 "/nonexistent/r.json")[0], {})


class FieldRestoreMany(unittest.TestCase):
    def test_multi_field_file_restores_only_the_fields_that_are_off(self):
        now = time.time()
        p = os.path.join(tempfile.mkdtemp(), "r.json")
        with open(p, "w") as f:
            json.dump({"fields": {"PVLoadTrace_En": -1, "PCSPowerMode": -1, "Meter_En": 0}, "until": now - 1}, f)
        cfg = {"PVLoadTrace_En": 1, "PCSPowerMode": -1, "Meter_En": 1}
        fields, why = modeguard.field_restore(cfg, now, p)
        self.assertEqual(fields, {"PVLoadTrace_En": -1, "Meter_En": 0})
        self.assertIn("restoring", why)
        self.assertEqual(modeguard.field_restore({"PVLoadTrace_En": -1, "PCSPowerMode": -1, "Meter_En": 0}, now, p)[0], {})
        with open(p, "w") as f:
            json.dump({"fields": {"Meter_En": 0}, "until": now + 600}, f)
        self.assertEqual(modeguard.field_restore(cfg, now, p)[0], {})       # not before `until`


class FieldRestoreStale(unittest.TestCase):
    def test_an_abandoned_file_stops_policing_after_six_hours(self):
        now = time.time()
        p = os.path.join(tempfile.mkdtemp(), "r.json")
        with open(p, "w") as f:
            json.dump({"fields": {"Meter_En": 0}, "until": now - 7 * 3600}, f)
        self.assertEqual(modeguard.field_restore({"Meter_En": 1}, now, p)[0], {})
        with open(p, "w") as f:
            json.dump({"fields": {"Meter_En": 0}, "until": now - 3600}, f)
        self.assertEqual(modeguard.field_restore({"Meter_En": 1}, now, p)[0], {"Meter_En": 0})
