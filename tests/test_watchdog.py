"""The read-only watchdog: operating-mode alarm and idle-array-at-full detector.

The detector's thresholds were fitted to the real 08-22..09-10 episodes (see watchdog.py);
what is pinned here is the logic around them -- the thing that separates the fault from
Self Sufficiency's normal curtailment, the duration floor that keeps write blips and
compressor starts out, gaps ending an episode, the pack draining below 99% not ending one,
and a persisting fault paging once rather than every ten minutes.
"""
import json, os, sqlite3, sys, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.logger import battery, weather
from solar_follower.report import watchdog as W

NOON = int(time.mktime((2026, 8, 27, 12, 0, 0, 0, 0, -1)))


def _db(samples=(), snaps=(), sun=850.0):
    """samples = [(ts, soc, pv, load, grid)]; snaps = [(ts, DumpEnergy_En, Meter_En)]."""
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    db = battery.init_db(path)
    weather.init_db(path).close()
    for ts, soc, pv, load, grid in samples:
        vals = {c: 0.0 for c in battery.SAMPLE_COLS}
        vals.update(soc_pct=soc, solar_w=pv, load_w=load, grid_w=grid)
        cols = ", ".join(battery.SAMPLE_COLS)
        db.execute(f"INSERT INTO samples (ts, ok, {cols}) VALUES (?, 1, {', '.join('?' * len(battery.SAMPLE_COLS))})",
                   [ts] + [vals[c] for c in battery.SAMPLE_COLS])
    for ts, dump, meter in snaps:
        db.execute("INSERT INTO config_snap (ts, kind, json) VALUES (?, 'config', ?)",
                   (ts, json.dumps({"DumpEnergy_En": dump, "Meter_En": meter})))
    t0 = min([s[0] for s in samples] + [NOON])
    for k in range(0, 8 * 3600, 900):
        db.execute("INSERT INTO weather (ts, ok, shortwave_wm2) VALUES (?, 1, ?)", (t0 - 900 + k, sun))
    db.commit()
    return sqlite3.connect(path)


def _run(start, minutes, soc=100.0, pv=5.0, load=1425.0, grid=1388.0, step=60):
    return [(start + i * step, soc, pv, load, grid) for i in range(int(minutes * 60 / step) + 1)]


class IdleDetector(unittest.TestCase):
    def test_measured_idle_signature_is_an_episode(self):
        con = _db(_run(NOON, 45))
        eps = W.idle_episodes(con, NOON - 60, NOON + 3600)
        self.assertEqual(len(eps), 1)
        self.assertAlmostEqual(eps[0]["minutes"], 45, delta=1)
        self.assertAlmostEqual(eps[0]["grid_kwh"], 1.388 * 45 / 60, delta=0.05)

    def test_self_sufficiency_curtailment_is_not_idle(self):
        # full pack, PV curtailed down to the load, grid ~0: normal, must not fire
        con = _db(_run(NOON, 120, pv=1400.0, load=1425.0, grid=25.0))
        self.assertEqual(W.idle_episodes(con, NOON - 60, NOON + 8000), [])

    def test_short_blip_is_ignored(self):
        con = _db(_run(NOON, 15))
        self.assertEqual(W.idle_episodes(con, NOON - 60, NOON + 3600), [])

    def test_pack_draining_below_99_does_not_end_it(self):
        rows = _run(NOON, 20, soc=100.0) + _run(NOON + 1260, 20, soc=97.0)
        eps = W.idle_episodes(_db(rows), NOON - 60, NOON + 7200)
        self.assertEqual(len(eps), 1)
        self.assertGreaterEqual(eps[0]["minutes"], 40)

    def test_quiet_house_between_cycles_does_not_split_it(self):
        rows = _run(NOON, 15) + _run(NOON + 960, 15, load=380.0, grid=340.0)
        self.assertEqual(len(W.idle_episodes(_db(rows), NOON - 60, NOON + 7200)), 1)

    def test_sample_gap_ends_an_episode(self):
        rows = _run(NOON, 25) + _run(NOON + 25 * 60 + 900, 25)
        self.assertEqual(len(W.idle_episodes(_db(rows), NOON - 60, NOON + 7200)), 2)

    def test_needs_sun(self):
        con = _db(_run(NOON, 60), sun=120.0)
        self.assertEqual(W.idle_episodes(con, NOON - 60, NOON + 7200), [])

    def test_pack_with_room_is_not_idle_at_full(self):
        con = _db(_run(NOON, 60, soc=80.0))
        self.assertEqual(W.idle_episodes(con, NOON - 60, NOON + 7200), [])


class ModeAlarm(unittest.TestCase):
    def test_self_sufficiency_is_quiet(self):
        con = _db(snaps=[(NOON, 0, 0)])
        self.assertEqual(W.check(con, now=NOON + 60), [])

    def test_excess_solar_to_grid_alarms_with_start_of_run(self):
        con = _db(snaps=[(NOON - 7200, 0, 0), (NOON - 3600, 1, 1), (NOON, 1, 1)])
        alerts = W.check(con, now=NOON + 60)
        self.assertEqual([a[0] for a in alerts], ["mode"])
        self.assertIn("EXCESS_SOLAR_TO_GRID", alerts[0][1])
        self.assertIn(W._hm(NOON - 3600), alerts[0][1])

    def test_no_snapshot_is_not_an_alarm(self):
        self.assertEqual(W.check(_db(), now=NOON), [])

    def test_idle_alarm_only_while_recent(self):
        con = _db(_run(NOON, 45), snaps=[(NOON, 0, 0)])
        self.assertEqual([a[0] for a in W.check(con, now=NOON + 46 * 60)], ["idle"])
        # three hours on the episode is no longer live; what IS wrong now is that the
        # logger has written nothing since, and that is said instead of silence
        self.assertEqual([a[0] for a in W.check(con, now=NOON + 3 * 3600)], ["logger_stale"])


PEAK_T = int(time.mktime((2026, 10, 4, 18, 0, 0, 0, 0, -1)))


def _batt_db(rows):
    """rows = [(ts, soc, batt_w, grid_w)]; batt_w is + discharge."""
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    db = battery.init_db(path)
    weather.init_db(path).close()
    for ts, soc, batt, grid in rows:
        vals = {c: 0.0 for c in battery.SAMPLE_COLS}
        vals.update(soc_pct=soc, batt_w=batt, grid_w=grid, load_w=400.0)
        cols = ", ".join(battery.SAMPLE_COLS)
        db.execute(f"INSERT INTO samples (ts, ok, {cols}) VALUES (?, 1, {', '.join('?' * len(battery.SAMPLE_COLS))})",
                   [ts] + [vals[c] for c in battery.SAMPLE_COLS])
    db.commit()
    return sqlite3.connect(path)


class PeakGridCharge(unittest.TestCase):
    def _names(self, rows, now):
        return [a[0] for a in W.check(_batt_db(rows), now=now)]

    def test_grid_charging_through_the_peak_pages(self):
        rows = [(PEAK_T - 540 + i * 60, 60.0, -6000.0, 6400.0) for i in range(10)]
        self.assertEqual(self._names(rows, PEAK_T), ["peak_grid_charge"])

    def test_discharging_in_the_peak_is_normal(self):
        rows = [(PEAK_T - 540 + i * 60, 60.0, 3500.0, 50.0) for i in range(10)]
        self.assertEqual(self._names(rows, PEAK_T), [])

    def test_pv_charging_with_no_grid_import_is_not_it(self):
        rows = [(PEAK_T - 540 + i * 60, 60.0, -2000.0, -100.0) for i in range(10)]
        self.assertEqual(self._names(rows, PEAK_T), [])

    def test_the_same_charge_off_peak_is_the_top_up_working(self):
        t = PEAK_T - 3 * 3600                      # 14:00
        rows = [(t - 540 + i * 60, 60.0, -6000.0, 6400.0) for i in range(10)]
        self.assertEqual(self._names(rows, t), [])

    def test_one_blip_is_not_an_alarm(self):
        rows = [(PEAK_T - 540 + i * 60, 60.0, 3000.0, 50.0) for i in range(9)]
        rows.append((PEAK_T, 60.0, -6000.0, 6400.0))
        self.assertEqual(self._names(rows, PEAK_T), [])

    def test_silent_logger_pages(self):
        rows = [(PEAK_T - 3600, 60.0, 3000.0, 50.0)]
        self.assertEqual(self._names(rows, PEAK_T), ["logger_stale"])

    def test_digest_section_flags_both(self):
        con = _db(_run(NOON, 45), snaps=[(NOON, 1, 1)])
        text = "\n".join(W.digest_section(con, now=NOON + 3600))
        self.assertIn("NOT SELF SUFFICIENCY", text)
        self.assertIn("IDLE ARRAY AT FULL CHARGE", text)

    def test_digest_section_never_raises(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE config_snap (ts INTEGER, kind TEXT, json TEXT)")
        text = "\n".join(W.digest_section(con, now=NOON))
        self.assertIn("could not check", text)   # no samples table


class Dedup(unittest.TestCase):
    def test_pages_once_per_window(self):
        con = _db(snaps=[(int(time.time()) - 60, 1, 1)])
        d = tempfile.mkdtemp()
        notify = os.path.join(d, "notify.json")
        json.dump({"ntfy_topic": "t"}, open(notify, "w"))
        state = os.path.join(d, "state.json")
        argv = ["watchdog", "--db", ":unused:", "--notify-config", notify, "--state", state]
        with mock.patch.object(W._db, "connect", return_value=con), \
             mock.patch.object(W, "send_ntfy", return_value=True) as send, \
             mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            W.main(); W.main()
        self.assertEqual(send.call_count, 1)

    def test_failed_send_retries_next_run(self):
        con = _db(snaps=[(int(time.time()) - 60, 1, 1)])
        d = tempfile.mkdtemp()
        notify = os.path.join(d, "notify.json")
        json.dump({"ntfy_topic": "t"}, open(notify, "w"))
        argv = ["watchdog", "--db", ":unused:", "--notify-config", notify,
                "--state", os.path.join(d, "state.json")]
        with mock.patch.object(W._db, "connect", return_value=con), \
             mock.patch.object(W, "send_ntfy", return_value=False) as send, \
             mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            W.main(); W.main()
        self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()


class ControllerLiveness(unittest.TestCase):
    def _hb(self, age_s):
        path = os.path.join(tempfile.mkdtemp(), "hb.json")
        json.dump({"ts": PEAK_T - age_s, "mode": "tick"}, open(path, "w"))
        return path

    def _names(self, hb, rows=None, snaps=()):
        rows = rows or [(PEAK_T - 60, 60.0, 3000.0, 50.0)]
        con = _batt_db(rows)
        for ts, thr, en in snaps:
            con.execute("INSERT INTO config_snap (ts, kind, json) VALUES (?, 'config', ?)",
                        (ts, json.dumps({"ForceGridCHG_SOC": thr, "ACDCForceCHGEN": en,
                                         "DumpEnergy_En": 0, "Meter_En": 0})))
        con.commit()
        return [a[0] for a in W.check(con, now=PEAK_T, heartbeat_path=hb)]

    def test_a_fresh_heartbeat_is_quiet(self):
        self.assertEqual(self._names(self._hb(200)), [])

    def test_a_stale_heartbeat_pages(self):
        self.assertEqual(self._names(self._hb(25 * 60)), ["controller_stale"])

    def test_no_heartbeat_file_is_an_old_deployment_not_an_alarm(self):
        self.assertEqual(self._names(os.path.join(tempfile.mkdtemp(), "none")), [])

    def test_a_charge_target_left_on_in_the_peak_pages(self):
        self.assertEqual(self._names(self._hb(200), snaps=[(PEAK_T - 600, 950, 0)]),
                         ["force_charge_in_peak"])

    def test_the_rescue_window_in_the_peak_is_normal(self):
        self.assertEqual(self._names(self._hb(200), snaps=[(PEAK_T - 600, 100, 0)]), [])

    def test_a_charge_target_seen_before_the_peak_is_the_top_up(self):
        self.assertEqual(self._names(self._hb(200), snaps=[(PEAK_T - 2 * 3600, 950, 1)]), [])


class HeartbeatAfterADeliberateStop(unittest.TestCase):
    """A deliberate stop of the controller must not end in a false controller_stale page."""

    def test_a_stamp_resets_the_clock(self):
        path = os.path.join(tempfile.mkdtemp(), "hb.json")
        json.dump({"ts": PEAK_T - 40 * 60, "mode": "tick"}, open(path, "w"))
        con = _batt_db([(PEAK_T - 60, 60.0, 3000.0, 50.0)])
        self.assertEqual([a[0] for a in W.check(con, now=PEAK_T, heartbeat_path=path)], ["controller_stale"])
        self.assertTrue(W.stamp_heartbeat("released by an experiment tool", now=PEAK_T - 5, path=path))
        self.assertEqual(W.check(con, now=PEAK_T, heartbeat_path=path), [])
        # ...and a controller that then never ticks is still caught
        self.assertIn("controller_stale",
                      [a[0] for a in W.check(con, now=PEAK_T + 25 * 60, heartbeat_path=path)])

    def test_an_unwritable_heartbeat_does_not_raise(self):
        self.assertFalse(W.stamp_heartbeat("x", path="/nonexistent-dir/hb.json"))

    def test_a_crash_loop_of_starts_still_goes_stale(self):
        from solar_follower.adaptive import controller as C
        path = os.path.join(tempfile.mkdtemp(), "hb.json")
        con = _batt_db([(PEAK_T - 60, 60.0, 3000.0, 50.0)])
        self.assertTrue(C.write_start_heartbeat(PEAK_T - 21 * 60, path))       # first start
        for k in range(1, 40):                                                # systemd restarts it every 30 s
            self.assertFalse(C.write_start_heartbeat(PEAK_T - 21 * 60 + 30 * k, path))
        self.assertEqual([a[0] for a in W.check(con, now=PEAK_T, heartbeat_path=path)], ["controller_stale"])

    def test_a_start_after_a_tick_or_a_release_does_reset_the_clock(self):
        from solar_follower.adaptive import controller as C
        path = os.path.join(tempfile.mkdtemp(), "hb.json")
        con = _batt_db([(PEAK_T - 60, 60.0, 3000.0, 50.0)])
        for mode in ("tick", "released by an experiment tool"):
            json.dump({"ts": PEAK_T - 40 * 60, "mode": mode}, open(path, "w"))
            self.assertTrue(C.write_start_heartbeat(PEAK_T - 10, path))
            self.assertEqual(W.check(con, now=PEAK_T, heartbeat_path=path), [])
        os.remove(path)
        self.assertTrue(C.write_start_heartbeat(PEAK_T - 10, path))            # no file yet: stamp

