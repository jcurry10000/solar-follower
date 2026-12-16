"""The controller's fast sub-tick: DB row in, slot decision out, budget counted.

`prepos.Prepositioner` is tested on its own in test_prepos.py. What is tested here is
the wiring around it, which is where the interesting mistakes live: reading the logger's
newest row rather than polling the unit, refusing to decide on a stale row, keeping the
device id the unit hands back so the next decision can address the same slot, and
counting shadow decisions so a shadow run answers the question it exists to answer --
how many writes would a real day make?
"""
import datetime as _dt
import os, sqlite3, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller, prepos
from solar_follower.logger import battery


class AlwaysPeak:
    name = "always-peak"

    def is_peak(self, now):
        return True


class RecordingClient:
    """Counts what the controller asked the device to do. Never a real unit."""

    def __init__(self, create_ok=True):
        self.calls = []
        self.create_ok = create_ok

    def create_slot(self, start_ts, end_ts, watts):
        self.calls.append(("create", watts))
        return (True, "dev-77") if self.create_ok else (False, None)

    def modify_slot(self, timer_id, start_ts, end_ts, watts):
        self.calls.append(("modify", timer_id, watts))
        return True

    def delete_slot(self, timer_id):
        self.calls.append(("delete", timer_id))
        return True


class ExplodingClient(RecordingClient):
    def create_slot(self, *a):
        raise RuntimeError("no ack from the unit")


def _db_with(rows):
    """A real logger database holding `rows` = [(age_s, load_w)]."""
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    db = battery.init_db(path)
    now = int(time.time())
    for age, load in rows:
        vals = {c: 0.0 for c in battery.SAMPLE_COLS}
        vals.update({"soc_pct": 80.0, "load_w": load, "solar_w": 0.0, "batt_w": 0.0})
        cols = ", ".join(battery.SAMPLE_COLS)
        qs = ", ".join("?" * len(battery.SAMPLE_COLS))
        db.execute(f"INSERT OR REPLACE INTO samples (ts, ok, {cols}) VALUES (?, 1, {qs})",
                   [now - age] + [vals[c] for c in battery.SAMPLE_COLS])
    db.commit()
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _pp():
    return prepos.Prepositioner(AlwaysPeak(), reserve_floor_pct=20.0)


def _quiet_then_step(pp, con, client, live, quiet_s=300, load=400.0, step=4000.0):
    """Feed the pre-positioner a quiet stretch then a compressor start, through the
    controller's own sub-tick, by moving the DB row under it."""
    now = _dt.datetime.now()
    for i in range(quiet_s // 15):
        pp.observe(now - _dt.timedelta(seconds=quiet_s - i * 15), load, 0.0, 80.0)
    controller.prepos_tick(con, pp, client, live)


class SubTick(unittest.TestCase):
    def test_a_compressor_start_creates_one_slot_and_keeps_the_device_id(self):
        con = _db_with([(5, 4400.0)])
        pp, client = _pp(), RecordingClient()
        _quiet_then_step(pp, con, client, live=True)
        self.assertEqual([c[0] for c in client.calls], ["create"])
        self.assertEqual(pp.slot["timer_id"], "dev-77",
                         "the id the UNIT assigned must be what we address next")
        self.assertEqual(pp.writes_used, 1)

    def test_a_second_sub_tick_on_the_same_cycle_writes_nothing_more(self):
        con = _db_with([(5, 4400.0)])
        pp, client = _pp(), RecordingClient()
        _quiet_then_step(pp, con, client, live=True)
        for _ in range(10):
            controller.prepos_tick(con, pp, client, live=True)
        self.assertEqual(len(client.calls), 1, f"write storm: {client.calls}")

    def test_shadow_touches_no_client_but_still_counts_the_write(self):
        con = _db_with([(5, 4400.0)])
        pp, client = _pp(), RecordingClient()
        _quiet_then_step(pp, con, client, live=False)
        self.assertEqual(client.calls, [], "shadow must not reach the device")
        self.assertEqual(pp.writes_used, 1, "but the would-be write must be counted")
        self.assertIsNotNone(pp.slot["timer_id"], "shadow needs an id to track the cycle")

    def test_a_stale_row_decides_nothing(self):
        con = _db_with([(controller.PREPOS_MAX_AGE_S + 60, 4400.0)])
        pp, client = _pp(), RecordingClient()
        _quiet_then_step(pp, con, client, live=True)
        self.assertEqual(client.calls, [])

    def test_an_empty_database_is_not_an_error(self):
        con = _db_with([])
        controller.prepos_tick(con, _pp(), RecordingClient(), live=True)

    def test_a_failed_write_is_survived_and_not_retried_into_a_storm(self):
        con = _db_with([(5, 4400.0)])
        pp, client = _pp(), ExplodingClient()
        _quiet_then_step(pp, con, client, live=True)
        for _ in range(5):
            controller.prepos_tick(con, pp, client, live=True)
        self.assertEqual(pp.writes_used, 1, "one attempt, then leave it to the unit")


class RestartIsNotBlind(unittest.TestCase):
    """A fresh Prepositioner takes its baseline from the logger, not from nothing.

    `Restart=always` means restarts are routine, and a controller that has to spend a
    minute or two accumulating its own history is blind for exactly that long. A restart
    landing mid-cycle is worse than blind: it absorbs the running compressor as the
    house's normal level and cannot see that cycle at all.
    """

    def test_a_cold_start_detects_a_cycle_on_the_first_sub_tick(self):
        quiet = [(600 - i * 15, 400.0) for i in range(40)]      # 10 quiet minutes
        con = _db_with(quiet + [(5, 4400.0)])                   # then a compressor
        pp, client = _pp(), RecordingClient()
        controller.prepos_tick(con, pp, client, live=True)
        self.assertEqual([c[0] for c in client.calls], ["create"],
                         "a seeded baseline should make the very first sub-tick decisive")

    def test_seeding_happens_once_and_does_not_overwrite_live_history(self):
        con = _db_with([(600 - i * 15, 400.0) for i in range(40)] + [(5, 400.0)])
        pp = _pp()
        controller.prepos_tick(con, pp, RecordingClient(), live=True)
        self.assertTrue(pp.has_history)
        before = len(pp._hist)
        controller.prepos_tick(con, pp, RecordingClient(), live=True)
        self.assertGreaterEqual(len(pp._hist), before)

    def test_a_restart_mid_cycle_misses_that_cycle_but_recovers_for_the_next(self):
        """Restarting five minutes into a cycle, the seeded history is dominated by the
        compressor, so that cycle is missed -- correctly: it is half over and the prize
        is in the first six minutes. What matters is that the stale high baseline does
        not then blind it. A sustained DROP re-baselines in two minutes, not twenty."""
        quiet = [(900 - i * 15, 400.0) for i in range(40)]
        running = [(300 - i * 15, 4400.0) for i in range(20)]
        con = _db_with(quiet + running)
        pp, client = _pp(), RecordingClient()
        controller.prepos_tick(con, pp, client, live=True)
        self.assertEqual(client.calls, [], "the in-progress cycle is not chased")

        now = _dt.datetime.now()
        for i in range(int(prepos.DROP_REBASELINE_S / 15) + 4):   # compressor stops
            pp.observe(now + _dt.timedelta(seconds=i * 15), 400.0, 0.0, 80.0)
        a = pp.observe(now + _dt.timedelta(seconds=600), 4400.0, 0.0, 80.0)
        self.assertEqual(a.kind, "create",
                         f"still blind after the pack went quiet: {a.reason}")


class DigestReporting(unittest.TestCase):
    """The decision has to survive into the daily digest, because the shadow period is
    judged on a COUNT and journald rotates."""

    def test_a_shadow_decision_is_persisted_and_reported(self):
        from solar_follower.report import daily
        con = _db_with([(5, 4400.0)])
        pp, client = _pp(), RecordingClient()
        _quiet_then_step(pp, con, client, live=False)
        rows = con.execute("SELECT kind, watts, live FROM prepos_log").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "create")
        self.assertEqual(rows[0]["live"], 0)
        text = "\n".join(daily._prepos_section(con))
        self.assertIn("1 create", text)
        self.assertIn("shadow", text)

    def test_a_live_failure_is_called_out_rather_than_counted_as_success(self):
        from solar_follower.report import daily
        con = _db_with([(5, 4400.0)])
        pp, client = _pp(), ExplodingClient()
        _quiet_then_step(pp, con, client, live=True)
        text = "\n".join(daily._prepos_section(con))
        self.assertIn("FAILED", text)

    def test_the_section_is_calm_when_there_is_nothing_to_say(self):
        from solar_follower.report import daily
        con = _db_with([])
        text = "\n".join(daily._prepos_section(con))
        self.assertIn("no decisions logged yet", text)


if __name__ == "__main__":
    unittest.main()


class WritePermission(unittest.TestCase):
    """Any live path must unlock the transport on its own.

    Tied to --live alone, running pre-positioning live without a live strategy meant
    every slot write came back gated and was recorded as a FAILED write -- a log that
    reads like a link problem rather than a flag nobody set. --follow live is the same
    lever and the same trap, so it is on the same rule.
    """
    def _allow(self, live, prepos_mode, follow_mode="shadow"):
        return bool(live or prepos_mode == "live" or follow_mode == "live")

    def test_prepos_live_alone_unlocks_writes(self):
        self.assertTrue(self._allow(False, "live"))

    def test_follow_live_alone_unlocks_writes(self):
        self.assertTrue(self._allow(False, "off", "live"))

    def test_strategy_live_alone_still_unlocks_writes(self):
        self.assertTrue(self._allow(True, "shadow"))

    def test_all_shadow_stays_locked(self):
        self.assertFalse(self._allow(False, "shadow", "shadow"))
        self.assertFalse(self._allow(False, "off", "off"))

    def test_the_controller_uses_exactly_this_rule(self):
        """Pin it to the source so the two cannot drift apart."""
        import inspect
        src = inspect.getsource(controller.main)
        self.assertIn('allow_writes=(args.live or args.prepos == "live"', src)
        self.assertIn('or args.follow == "live")', src)


class OffPeakHandover(unittest.TestCase):
    """Exactly one module may write slots off-peak, and which one depends on --follow.

    Both write to the same lever. Two slots discharging at once double-count straight
    into an export, which is the failure the whole follow module exists to avoid.
    """
    def _prepos_offpeak(self, follow_mode):
        return follow_mode != "live"

    def test_a_live_follower_takes_the_off_peak_branch(self):
        self.assertFalse(self._prepos_offpeak("live"))

    def test_a_shadow_follower_leaves_prepos_alone(self):
        # Switching prepos's LIVE off-peak coverage off to make room for a module that
        # is not writing yet would be a regression dressed up as an experiment.
        self.assertTrue(self._prepos_offpeak("shadow"))
        self.assertTrue(self._prepos_offpeak("off"))

    def test_the_controller_uses_exactly_this_rule(self):
        import inspect
        src = inspect.getsource(controller.main)
        self.assertIn('offpeak=(args.follow != "live")', src)

    def test_prepos_declines_off_peak_when_the_branch_is_handed_over(self):
        from solar_follower.adaptive.prepos import Prepositioner

        class T:
            name = "t"
            def is_peak(self, now):
                return 17 <= now.hour < 20

        pp = Prepositioner(T(), 20.0, offpeak=False)
        now = _dt.datetime(2026, 9, 21, 12, 0, 0)
        for i in range(40):                     # quiet history, full pack, bright sun
            pp.observe(now + _dt.timedelta(seconds=15 * i), 400.0, 3000.0, 100.0)
        a = pp.observe(now + _dt.timedelta(seconds=600), 4000.0, 3000.0, 100.0)
        self.assertEqual(a.kind, "none")
        self.assertIn("handed to the load follower", a.reason)
