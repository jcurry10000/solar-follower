"""The slot-writing path: one class per finding of an independent review.

A timer slot discharges the pack at fixed watts until its EndTime, REGARDLESS of the
discharge floor on the unit. Everything here is about a slot doing that when nobody
intended it: under a floor the modules did not know about, with an id nobody kept, on a
row that was counted twice, or against a reserve that was already out of date.

The classes are numbered in the order the review listed its findings.
"""
import datetime as _dt
import inspect, json, os, sqlite3, sys, tempfile, time, unittest
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller, follow, modeguard, prepos
from solar_follower.adaptive.follow import Follower
from solar_follower.adaptive.policy import Policy
from solar_follower.adaptive.prepos import Prepositioner
from solar_follower.common.ratelimit import RateLimitExceeded
from solar_follower.logger import battery


class FakeTariff:
    """A tariff whose peak is 17:00-20:00."""
    name = "fake"

    def is_peak(self, now):
        return 17 <= now.hour < 20


class AlwaysPeak:
    name = "always-peak"

    def is_peak(self, now):
        return True


class NeverPeak:
    name = "never-peak"

    def is_peak(self, now):
        return False


BASE = 400.0
COMPRESSOR = 3600.0
PEAK = _dt.datetime(2026, 10, 3, 19, 0, 0)
NIGHT = _dt.datetime(2026, 10, 3, 22, 0, 0)


class ScriptedClient:
    """Counts what the controller asked the device to do, and answers as scripted.
    Never a real unit."""

    def __init__(self, create=(True, "dev-77"), modify=True, delete=True):
        self.calls = []
        self.create, self.modify, self.delete = create, modify, delete

    def _answer(self, v):
        if isinstance(v, list):                 # a queue of answers, last one repeats
            v = v.pop(0) if len(v) > 1 else v[0]
        if isinstance(v, Exception):
            raise v
        return v

    def create_slot(self, start_ts, end_ts, watts):
        self.calls.append(("create", watts))
        return self._answer(self.create)

    def modify_slot(self, timer_id, start_ts, end_ts, watts):
        self.calls.append(("modify", timer_id, watts))
        return self._answer(self.modify)

    def delete_slot(self, timer_id):
        self.calls.append(("delete", timer_id))
        return self._answer(self.delete)

    def kinds(self):
        return [c[0] for c in self.calls]


class Db:
    """A real logger database whose newest row the test moves, the way time does."""

    def __init__(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        battery.init_db(self.path).close()
        self.con = sqlite3.connect(self.path)
        self.con.row_factory = sqlite3.Row
        self.t0 = int(time.time())

    def row(self, offset_s, load, soc=80.0, solar=0.0):
        """A sample `offset_s` from the start of the test (a few seconds into the future
        is fine: only rows OLDER than PREPOS_MAX_AGE_S are refused)."""
        vals = {c: 0.0 for c in battery.SAMPLE_COLS}
        vals.update({"soc_pct": soc, "load_w": load, "solar_w": solar, "batt_w": 0.0})
        cols = ", ".join(battery.SAMPLE_COLS)
        qs = ", ".join("?" * len(battery.SAMPLE_COLS))
        self.con.execute(
            f"INSERT OR REPLACE INTO samples (ts, ok, {cols}) VALUES (?, 1, {qs})",
            [self.t0 + offset_s] + [vals[c] for c in battery.SAMPLE_COLS])
        self.con.commit()


def _quiet(pp, db, seconds=300, load=BASE, soc=80.0):
    """Give a pre-positioner a quiet baseline ending just before the test's first row."""
    start = _dt.datetime.fromtimestamp(db.t0 - seconds - 20)
    for i in range(seconds // 15):
        pp.observe(start + _dt.timedelta(seconds=15 * i), load, 0.0, soc)


def _pp(tariff=None, reserve=20.0, **kw):
    return Prepositioner(tariff or AlwaysPeak(), reserve, **kw)


def _fw(tariff=None, reserve=20.0):
    return Follower(tariff or NeverPeak(), reserve, 20.0)


def setUpModule():
    # follow_tick hands the follower whatever hold the last strategy tick left in the
    # controller module -- "no strategy tick yet" on a fresh import. These tests are
    # about the slot path, so the strategy is not holding the pack.
    global _hold_patch
    _hold_patch = mock.patch.object(controller, "_follow_hold", None)
    _hold_patch.start()


def tearDownModule():
    _hold_patch.stop()


def _prepos_cycle(now=PEAK, soc=80.0, **observe_kw):
    """A pre-positioner with a quiet baseline, then one compressor-start sample."""
    pp = Prepositioner(FakeTariff(), 20.0)
    for i in range(20):
        pp.observe(now + _dt.timedelta(seconds=15 * i), BASE, 0.0, soc, **observe_kw)
    at = now + _dt.timedelta(seconds=300)
    return pp, at, pp.observe(at, BASE + COMPRESSOR, 0.0, soc, **observe_kw)


# --------------------------------------------------------------------------------------
# 1. The guards follow the floor the strategy actually wrote, not the static reserve
# --------------------------------------------------------------------------------------
class F1_LiveFloor(unittest.TestCase):
    def test_prepos_declines_a_cycle_inside_the_margin_of_the_written_floor(self):
        # Seen on one installation: OnGridLoadStopDSGSOC=300 on the unit, policy reserve
        # lower, a slot created at 31% ran the pack to 25%.
        _, _, a = _prepos_cycle(soc=31.0, live_floor_pct=30.0)
        self.assertEqual(a.kind, "none")
        self.assertIn("30%", a.reason)
        self.assertIn("strategy set", a.reason)

    def test_the_same_cycle_was_served_against_the_static_reserve(self):
        # The control: without the live floor this is the create that did the damage.
        _, _, a = _prepos_cycle(soc=31.0)
        self.assertEqual(a.kind, "create")

    def test_prepos_gives_the_slot_back_when_soc_reaches_the_written_floor_margin(self):
        pp, at, a = _prepos_cycle(soc=60.0, live_floor_pct=30.0)
        self.assertEqual(a.kind, "create")
        pp.note_write(a._replace(timer_id="s1"), ok=True)
        b = pp.observe(at + _dt.timedelta(seconds=15), BASE + COMPRESSOR, 0.0, 34.0,
                       live_floor_pct=30.0)
        self.assertEqual((b.kind, b.timer_id), ("delete", "s1"))

    def test_a_lower_written_floor_never_undercuts_the_policy_reserve(self):
        _, _, a = _prepos_cycle(soc=24.0, live_floor_pct=5.0)
        self.assertEqual(a.kind, "none", "20% reserve + 5% margin still stands")

    def test_the_follower_stacks_its_gate_on_the_written_floor(self):
        def decide(**kw):
            fw = _fw()
            fw.seed([(NIGHT.timestamp() - 15 * k, 600.0, 0.0) for k in range(1, 6)])
            return fw.observe(NIGHT, 600.0, 0.0, 60.0, 3.0, **kw)
        self.assertEqual(decide().kind, "create")            # 20 + 5 + 14 = 39%
        a = decide(live_floor_pct=50.0)                      # 50 + 5 + 14 = 69%
        self.assertEqual(a.kind, "none")
        self.assertIn("50% discharge floor the strategy set", a.reason)

    def test_live_floor_pct_is_the_higher_of_policy_and_what_was_decided(self):
        pol = SimpleNamespace(reserve_floor_pct=20.0)
        self.addCleanup(controller._live_floor.update, raw=controller._live_floor["raw"])
        for raw, want in ((None, 20.0), (300, 30.0), (150, 20.0), ("junk", 20.0)):
            controller._live_floor["raw"] = raw
            self.assertEqual(controller.live_floor_pct(pol), want, raw)

    def test_the_strategy_tick_records_the_floor_it_decided(self):
        self.addCleanup(controller._live_floor.update, raw=controller._live_floor["raw"])
        self.addCleanup(setattr, controller, "_follow_hold", controller._follow_hold)
        self.addCleanup(setattr, controller, "_export_block", controller._export_block)
        controller._export_block = "no strategy tick yet"
        controller._last_applied.clear()
        self.addCleanup(controller._last_applied.clear)
        cfg = {"OnGridLoadDSGSOC": 1000, "OnGridLoadStopDSGSOC": 450}
        d = SimpleNamespace(mode="PEAK", reason="r", config=dict(cfg), state={})
        t = SimpleNamespace(soc_pct=90.0, solar_w=0.0)
        ext = SimpleNamespace(solar_forecast_kwh_today=None, hvac_running=False)
        unit = mock.Mock()
        unit.get_config.return_value = dict(cfg)
        con = battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))
        with mock.patch.object(controller, "read_telemetry", return_value=(t, "db")), \
                mock.patch.object(controller, "log_shadow_modes"), \
                mock.patch.object(controller._signals, "build_signals", return_value=ext), \
                mock.patch.object(controller.engine, "decide", return_value=d), \
                mock.patch.object(controller.lp_live, "lp_decide",
                                  return_value=(None, "", None)), \
                mock.patch("builtins.print"):
            controller.tick(con, mock.Mock(), Policy(), {}, unit, True, "rule", "off")
        self.assertEqual(controller._live_floor["raw"], 450)
        self.assertEqual(controller.live_floor_pct(SimpleNamespace(reserve_floor_pct=20.0)),
                         45.0)
        # ...and lifts the start-up block on the export branch (no override today). A
        # tick that failed to would leave the export switched on and silently never run.
        self.assertIsNone(controller._export_block)

    def test_the_sub_ticks_hand_the_floor_to_the_modules(self):
        db = Db()
        db.row(0, 600.0)
        pp, fw = mock.Mock(), mock.Mock()
        pp.has_history, fw.ticks_seen = True, 1
        pp.observe.return_value = fw.observe.return_value = prepos._none("x")
        controller.prepos_tick(db.con, pp, mock.Mock(), False, floor_pct=45.0)
        controller.follow_tick(db.con, fw, None, mock.Mock(), False, 3.0, floor_pct=45.0)
        self.assertEqual(pp.observe.call_args.kwargs["live_floor_pct"], 45.0)
        self.assertEqual(fw.observe.call_args.kwargs["live_floor_pct"], 45.0)

    def test_main_passes_the_live_floor_to_both_sub_ticks(self):
        src = inspect.getsource(controller.main)
        self.assertEqual(src.count("floor_pct=live_floor_pct(pol)"), 2)


# --------------------------------------------------------------------------------------
# 2. An unverified create is withdrawn; held ids survive a restart
# --------------------------------------------------------------------------------------
class F2_UnverifiedCreateAndRestart(unittest.TestCase):
    def setUp(self):
        self.addCleanup(controller._slot_state.update, dir=controller._slot_state["dir"])
        p = mock.patch("builtins.print"); p.start(); self.addCleanup(p.stop)

    def _create(self, client, db=None):
        db = db or Db()
        pp = _pp()
        _quiet(pp, db)
        db.row(0, BASE + COMPRESSOR)
        controller.prepos_tick(db.con, pp, client, True)
        return db, pp

    def test_an_unverified_create_that_returned_an_id_is_deleted(self):
        client = ScriptedClient(create=(False, "tid-9"))
        db, pp = self._create(client)
        self.assertEqual(client.kinds(), ["create"])
        self.assertEqual(list(pp.orphans), ["tid-9"], "the id must not be thrown away")
        controller.prepos_tick(db.con, pp, client, True)     # same row: no new decision
        self.assertEqual(client.calls[-1], ("delete", "tid-9"))
        self.assertEqual(pp.orphans, {})

    def test_an_undelivered_delete_of_it_is_asked_again(self):
        client = ScriptedClient(create=(False, "tid-9"), delete=[False, False, True])
        db, pp = self._create(client)
        for _ in range(3):
            controller.prepos_tick(db.con, pp, client, True)
        self.assertEqual(client.kinds(), ["create", "delete", "delete", "delete"])
        self.assertEqual(pp.orphans, {})

    def test_a_create_that_returned_no_id_leaves_nothing_to_delete(self):
        client = ScriptedClient(create=(False, None))        # gated / never sent
        db, pp = self._create(client)
        controller.prepos_tick(db.con, pp, client, True)
        self.assertEqual(client.kinds(), ["create"])

    def test_it_stops_asking_once_the_slot_is_past_its_own_end(self):
        fw = _fw()
        fw.add_orphan("old", end_ts=time.time() - prepos.ORPHAN_GRACE_S - 1)
        fw.add_orphan("young", end_ts=time.time() + 600)
        client = ScriptedClient(delete=False)
        controller.withdraw_orphans(Db().con, fw, client, True, "FOLLOW", "follow_log",
                                    controller._db.ensure_follow_log)
        self.assertEqual(client.kinds(), ["delete", "delete"], "each is tried at least once")
        self.assertEqual(list(fw.orphans), ["young"])

    def test_no_new_slot_is_stacked_on_one_still_being_withdrawn(self):
        fw = _fw()
        fw.seed([(NIGHT.timestamp() - 15 * k, 600.0, 0.0) for k in range(1, 6)])
        fw.add_orphan("tid-9", end_ts=NIGHT.timestamp() + 600)
        a = fw.observe(NIGHT, 600.0, 0.0, 80.0, 3.0)
        self.assertEqual(a.kind, "none")
        self.assertIn("still being withdrawn", a.reason)
        fw.note_orphan_delete("tid-9", True, NIGHT.timestamp())
        self.assertEqual(fw.observe(NIGHT + _dt.timedelta(seconds=15), 600.0, 0.0, 80.0,
                                    3.0).kind, "create")

    def test_shadow_never_sends_a_withdrawal(self):
        fw = _fw()
        fw.add_orphan("tid-9", end_ts=time.time() + 600)
        client = ScriptedClient()
        controller.withdraw_orphans(Db().con, fw, client, False, "FOLLOW", "follow_log",
                                    controller._db.ensure_follow_log)
        self.assertEqual(client.calls, [])

    def test_held_ids_are_persisted_atomically_and_withdrawn_after_a_restart(self):
        d = tempfile.mkdtemp()
        controller._slot_state["dir"] = d
        client = ScriptedClient()
        db, pp = self._create(client)
        path = os.path.join(d, "slot_ids_prepos.json")
        with open(path) as f:
            saved = json.load(f)["ids"]
        self.assertEqual(list(saved), ["dev-77"])
        self.assertEqual(os.listdir(d), ["slot_ids_prepos.json"], "no temp file left")

        fresh = _pp()                                        # the process restarts
        self.assertEqual(controller.adopt_persisted_slots(fresh, "PREPOS"), 1)
        controller.withdraw_orphans(db.con, fresh, client, True, "PREPOS", "prepos_log",
                                    controller._db.ensure_prepos_log)
        self.assertEqual(client.calls[-1], ("delete", "dev-77"))
        with open(path) as f:
            self.assertEqual(json.load(f)["ids"], {}, "the file is cleared once done")

    def test_a_delete_that_lands_takes_the_id_off_disk(self):
        d = tempfile.mkdtemp()
        controller._slot_state["dir"] = d
        db = Db()
        fw = _fw()
        client = ScriptedClient()
        db.row(0, 600.0)
        controller.follow_tick(db.con, fw, None, client, True, 3.0)
        path = os.path.join(d, "slot_ids_follow.json")
        with open(path) as f:
            self.assertEqual(list(json.load(f)["ids"]), ["dev-77"])
        db.row(15, 600.0, soc=22.0)                          # under the gate: stand down
        controller.follow_tick(db.con, fw, None, client, True, 3.0)
        self.assertEqual(client.calls[-1], ("delete", "dev-77"))
        with open(path) as f:
            self.assertEqual(json.load(f)["ids"], {})

    def test_a_missing_or_garbage_file_is_not_an_error(self):
        d = tempfile.mkdtemp()
        controller._slot_state["dir"] = d
        self.assertEqual(controller.adopt_persisted_slots(_pp(), "PREPOS"), 0)
        with open(os.path.join(d, "slot_ids_prepos.json"), "w") as f:
            f.write("{not json")
        pp = _pp()
        self.assertEqual(controller.adopt_persisted_slots(pp, "PREPOS"), 0)
        self.assertEqual(pp.orphans, {})

    def test_nothing_is_read_or_written_unless_main_named_a_directory(self):
        controller._slot_state["dir"] = None
        self.assertIsNone(controller._slot_state_path("PREPOS"))
        controller.persist_slot_ids(_pp(), "PREPOS")         # must not raise or write

    def test_main_cleans_up_at_startup_for_live_modules_only(self):
        src = inspect.getsource(controller.main)
        self.assertIn("adopt_persisted_slots(actor_, name_)", src)
        self.assertIn("if actor_ is None or not live_:", src)


# --------------------------------------------------------------------------------------
# 3. A failed modify drops the slot instead of re-sending the modify for ever
# --------------------------------------------------------------------------------------
class F3_FailedModify(unittest.TestCase):
    def setUp(self):
        p = mock.patch("builtins.print"); p.start(); self.addCleanup(p.stop)

    def _held(self):
        fw = _fw()
        fw.seed([(NIGHT.timestamp() - 15 * k, 600.0, 0.0) for k in range(1, 6)])
        a = fw.observe(NIGHT, 600.0, 0.0, 80.0, 3.0)
        fw.note_write(a._replace(timer_id="s1"), ok=True)
        return fw, a

    def test_the_follower_drops_the_slot_and_hands_the_id_over_for_deletion(self):
        fw, a = self._held()
        m = follow.Action("modify", 900, "s1", a.start_ts + 800, a.start_ts + 1700, "renew")
        fw.note_write(m, ok=False)
        self.assertIsNone(fw.slot)
        self.assertEqual(fw.orphans, {"s1": a.start_ts + 1700})
        self.assertNotIn("holding", fw.status(NIGHT))
        self.assertIn("1 unconfirmed slot(s) being withdrawn", fw.status(NIGHT))

    def test_through_the_controller_it_is_one_modify_one_delete_then_a_clean_create(self):
        db = Db()
        fw = _fw()
        client = ScriptedClient(modify=False)
        db.row(0, 600.0)
        controller.follow_tick(db.con, fw, None, client, True, 3.0)       # create
        for k in range(1, 9):                                             # load steps up
            db.row(15 * k, 3000.0)
            controller.follow_tick(db.con, fw, None, client, True, 3.0)
        kinds = client.kinds()
        self.assertEqual(kinds[:3], ["create", "modify", "delete"], kinds)
        self.assertEqual(client.calls[2], ("delete", "dev-77"))
        self.assertEqual(kinds.count("modify"), 1, f"modify storm: {kinds}")
        self.assertEqual(kinds[3], "create", "the next sub-tick starts clean")

    def test_prepos_drops_the_slot_and_leaves_the_cycle_to_the_unit(self):
        pp, at, a = _prepos_cycle()
        pp.note_write(a._replace(timer_id="s1"), ok=True)
        m = prepos.Action("modify", 5000, "s1", a.start_ts + 100, a.start_ts + 1000, "moved")
        pp.note_write(m, ok=False)
        self.assertEqual(list(pp.orphans), ["s1"])
        self.assertTrue(pp.busy, "the cycle is still running")
        self.assertIn("no slot", pp.status(at))
        for i in range(1, 20):                  # the load keeps moving: no more writes
            b = pp.observe(at + _dt.timedelta(seconds=15 * i), BASE + COMPRESSOR + 2000,
                           0.0, 80.0)
            self.assertEqual(b.kind, "none", b.reason)

    def test_status_does_not_say_holding_while_a_delete_is_unconfirmed(self):
        fw, a = self._held()
        self.assertIn("holding", fw.status(NIGHT))
        fw.note_write(follow.Action("delete", None, "s1", None, None, "stand down"), ok=False)
        self.assertNotIn("holding", fw.status(NIGHT))
        self.assertIn("delete not confirmed", fw.status(NIGHT))
        self.assertIsNotNone(fw.slot, "the slot stays in state so the delete is re-asked")


# --------------------------------------------------------------------------------------
# 4. One decision per logger row
# --------------------------------------------------------------------------------------
class F4_OneDecisionPerRow(unittest.TestCase):
    def setUp(self):
        p = mock.patch("builtins.print"); p.start(); self.addCleanup(p.stop)

    def test_a_row_read_by_three_sub_ticks_is_one_prepos_sample(self):
        db = Db()
        pp = _pp()
        _quiet(pp, db)
        before = pp.ticks_seen
        db.row(0, BASE)
        for _ in range(3):
            controller.prepos_tick(db.con, pp, ScriptedClient(), True)
        self.assertEqual(pp.ticks_seen, before + 1)
        db.row(15, BASE)
        controller.prepos_tick(db.con, pp, ScriptedClient(), True)
        self.assertEqual(pp.ticks_seen, before + 2, "a NEW row is still decided on")

    def test_one_low_blip_cannot_confirm_the_end_of_a_cycle_twice(self):
        db = Db()
        pp = _pp()
        client = ScriptedClient()
        _quiet(pp, db)
        db.row(0, BASE + COMPRESSOR)
        controller.prepos_tick(db.con, pp, client, True)
        self.assertEqual(client.kinds(), ["create"])
        db.row(15, BASE)                        # ONE low sample...
        for _ in range(3):                      # ...seen by three sub-ticks
            controller.prepos_tick(db.con, pp, client, True)
        self.assertEqual(client.kinds(), ["create"],
                         "END_CONFIRM=2 must take two samples, not one sample twice")

    def test_a_row_read_twice_goes_into_the_followers_window_once(self):
        db = Db()
        fw = _fw()
        db.row(0, 600.0)
        for _ in range(4):
            controller.follow_tick(db.con, fw, None, ScriptedClient(), True, 3.0)
        self.assertEqual(fw.ticks_seen, 1)
        self.assertEqual(len([r for r in fw._hist if r[0] == db.t0]), 1)


# --------------------------------------------------------------------------------------
# 5. A rate-limited write was never sent: not a failure, not a budget charge
# --------------------------------------------------------------------------------------
class F5_RateLimited(unittest.TestCase):
    def _run(self, fn):
        with mock.patch("builtins.print") as p:
            fn()
        return "\n".join(str(c.args[0]) for c in p.call_args_list if c.args)

    def test_prepos_is_not_charged_and_the_next_row_tries_again(self):
        db = Db()
        pp = _pp()
        client = ScriptedClient(create=[RateLimitExceeded("battery_set_timer", 12.0),
                                        (True, "dev-77")])
        _quiet(pp, db)
        db.row(0, BASE + COMPRESSOR)
        out = self._run(lambda: controller.prepos_tick(db.con, pp, client, True))
        self.assertIn("rate-limited, not sent", out)
        self.assertNotIn("FAILED", out)
        self.assertEqual(pp.writes_used, 0, "no packet left, so nothing is charged")
        self.assertFalse(controller._db.has_table(db.con, "prepos_log")
                         and db.con.execute("SELECT COUNT(*) FROM prepos_log").fetchone()[0],
                         "and nothing is recorded as a failed write")
        self.assertFalse(pp.busy, "the cycle must not be written off as 'no slot'")
        db.row(15, BASE + COMPRESSOR)
        self._run(lambda: controller.prepos_tick(db.con, pp, client, True))
        self.assertEqual(client.kinds(), ["create", "create"])
        self.assertEqual(pp.slot["timer_id"], "dev-77")
        self.assertEqual(pp.writes_used, 1)

    def test_the_follower_is_not_charged_either(self):
        db = Db()
        fw = _fw()
        client = ScriptedClient(create=RateLimitExceeded("battery_set_timer", 12.0))
        db.row(0, 600.0)
        out = self._run(lambda: controller.follow_tick(db.con, fw, None, client, True, 3.0))
        self.assertIn("rate-limited, not sent", out)
        self.assertEqual((fw.writes_used, fw.slot, fw.orphans), (0, None, {}))

    def test_a_real_failure_is_still_a_failure(self):
        db = Db()
        fw = _fw()
        client = ScriptedClient(create=RuntimeError("no ack from the unit"))
        db.row(0, 600.0)
        out = self._run(lambda: controller.follow_tick(db.con, fw, None, client, True, 3.0))
        self.assertIn("FAILED", out)
        self.assertEqual(fw.writes_used, 1)


# --------------------------------------------------------------------------------------
# 6. The stand-down message says what happened
# --------------------------------------------------------------------------------------
class F6_Wording(unittest.TestCase):
    def test_at_or_below_and_the_reserve_is_in_kwh(self):
        a = _fw().observe(NIGHT, 600.0, 0.0, 13.0, 3.0)
        self.assertIn("SoC 13% is at or below the 40% floor", a.reason)
        self.assertIn("3.0 kWh held for the next peak", a.reason)
        self.assertNotIn("capped", a.reason)

    def test_a_clamped_floor_shows_what_it_was_clamped_from(self):
        fw = _fw()
        a = fw.observe(NIGHT, 600.0, 0.0, 95.0, 20.0)        # 20 + 5 + 100 = 125%
        self.assertIn("100% (stack adds up to 125%, capped) floor", a.reason)
        self.assertIn("stack adds up to 125%", fw.status(NIGHT))


# --------------------------------------------------------------------------------------
# 7. No slot against the tail of the peak window that just ended
# --------------------------------------------------------------------------------------
class F7_ReserveAfterThePeak(unittest.TestCase):
    def _decide(self, now, reserve_at):
        fw = _fw(FakeTariff())
        fw.seed([(now.timestamp() - 15 * k, 600.0, 0.0) for k in range(1, 6)])
        ts = None if reserve_at is None else reserve_at.timestamp()
        return fw.observe(now, 600.0, 0.0, 80.0, 0.3, reserve_ts=ts)

    def test_a_reserve_from_inside_the_window_is_not_used_just_after_it(self):
        day = _dt.datetime(2026, 10, 3)
        a = self._decide(day.replace(hour=20, minute=3), day.replace(hour=19, minute=58))
        self.assertEqual(a.kind, "none")
        self.assertIn("peak window ended", a.reason)

    def test_a_reserve_refreshed_after_the_window_is_used(self):
        day = _dt.datetime(2026, 10, 3)
        a = self._decide(day.replace(hour=20, minute=3), day.replace(hour=20, minute=1))
        self.assertEqual(a.kind, "create")

    def test_the_guard_lasts_ten_minutes(self):
        day = _dt.datetime(2026, 10, 3)
        stale = day.replace(hour=19, minute=58)
        self.assertEqual(self._decide(day.replace(hour=20, minute=9, second=30), stale).kind,
                         "none")
        self.assertEqual(self._decide(day.replace(hour=20, minute=11), stale).kind, "create")

    def test_a_reserve_never_computed_stands_down_too(self):
        day = _dt.datetime(2026, 10, 3)
        fw = _fw(FakeTariff())
        a = fw.observe(day.replace(hour=20, minute=3), 600.0, 0.0, 80.0, 0.3, reserve_ts=0.0)
        self.assertEqual(a.kind, "none")
        self.assertIn("peak window ended", a.reason)

    def test_mid_night_an_old_reserve_is_fine(self):
        day = _dt.datetime(2026, 10, 3)
        a = self._decide(day.replace(hour=23), day.replace(hour=20, minute=58))
        self.assertEqual(a.kind, "create")

    def test_the_controller_tells_the_follower_when_the_reserve_was_computed(self):
        db = Db()
        db.row(0, 600.0)
        fw = mock.Mock()
        fw.ticks_seen = 1
        fw.observe.return_value = follow._none("x")
        controller.follow_tick(db.con, fw, None, mock.Mock(), False, 3.0, reserve_ts=123.0)
        self.assertEqual(fw.observe.call_args.kwargs["reserve_ts"], 123.0)
        # The reserve now lives in controller.ReserveState: the loop passes rs.ts to the
        # follower, and refresh_reserve stamps it with the clock when it computes it.
        src = inspect.getsource(controller.main)
        self.assertIn("reserve_ts=rs.ts", src)
        self.assertIn("rs.ts = clock()", inspect.getsource(controller.refresh_reserve))
        self.assertIn("time.time() if now_ts is None",
                      inspect.getsource(controller.refresh_reserve))


# --------------------------------------------------------------------------------------
# 8. A partial config reply is not evidence of anything
# --------------------------------------------------------------------------------------
class F8_PartialConfigReply(unittest.TestCase):
    def _con(self):
        return battery.init_db(os.path.join(tempfile.mkdtemp(), "t.db"))

    def test_the_guard_does_not_write_when_the_mode_fields_are_missing(self):
        for cfg in ({"OnGridLoadDSGSOC": 1000}, {"DumpEnergy_En": 1},
                    {"DumpEnergy_En": "x", "Meter_En": 1}):
            fields, why, have = modeguard.plan(self._con(), cfg)
            self.assertEqual((fields, have), ({}, "UNKNOWN"), cfg)
            self.assertIn("not writing", why)

    def test_the_guard_still_writes_on_a_real_other_mode(self):
        for cfg in ({"DumpEnergy_En": 1, "Meter_En": 1}, {"DumpEnergy_En": 0, "Meter_En": 1}):
            self.assertEqual(modeguard.plan(self._con(), cfg)[0],
                             {"DumpEnergy_En": 0, "Meter_En": 0}, cfg)

    T = {"ACDCForceCHGEN": 0, "ACDCStopCHGSOC": 300, "OnGridLoadDSGSOC": 1000,
         "OnGridLoadStopDSGSOC": 300, "LowBatterySoc": 100}

    def test_a_clearly_partial_reply_writes_none_of_the_absent_fields(self):
        with mock.patch("builtins.print") as p:
            delta = controller.config_delta(self.T, {"ACDCStopCHGSOC": 300, "Other": 1}, None)
        self.assertEqual(delta, {})
        self.assertIn("partial (1/5", p.call_args.args[0])

    def test_a_partial_reply_still_writes_a_present_field_that_differs(self):
        with mock.patch("builtins.print"):
            delta = controller.config_delta(self.T, {"OnGridLoadStopDSGSOC": 200}, None)
        self.assertEqual(delta, {"OnGridLoadStopDSGSOC": 300})

    def test_half_or_more_present_keeps_the_old_rule(self):
        unit = {"ACDCForceCHGEN": 0, "ACDCStopCHGSOC": 300, "OnGridLoadDSGSOC": 1000}
        self.assertEqual(controller.config_delta(self.T, unit, None),
                         {"OnGridLoadStopDSGSOC": 300, "LowBatterySoc": 100})

    def test_a_failed_read_still_falls_back_to_last_applied(self):
        self.assertEqual(controller.config_delta(self.T, None, {"ACDCStopCHGSOC": 300}),
                         {k: v for k, v in self.T.items() if k != "ACDCStopCHGSOC"})


# --------------------------------------------------------------------------------------
# 9. prepos honours the strategy's hold OFF-PEAK only
# --------------------------------------------------------------------------------------
class F9_PreposHold(unittest.TestCase):
    SUN = 900.0
    AFTERNOON = _dt.datetime(2026, 10, 3, 14, 0, 0)

    def _cycle(self, start, hold):
        pp = Prepositioner(FakeTariff(), 20.0)
        for i in range(20):
            pp.observe(start + _dt.timedelta(seconds=15 * i), BASE, self.SUN, 100.0,
                       hold=hold)
        at = start + _dt.timedelta(seconds=300)
        return pp, at, pp.observe(at, BASE + COMPRESSOR, self.SUN, 100.0, hold=hold)

    def test_off_peak_a_hold_stops_a_create(self):
        self.assertEqual(self._cycle(self.AFTERNOON, None)[2].kind, "create")
        a = self._cycle(self.AFTERNOON, "pre-peak top-up is charging")[2]
        self.assertEqual(a.kind, "none")
        self.assertIn("pre-peak top-up is charging", a.reason)

    def test_off_peak_a_hold_hands_back_a_slot_already_placed(self):
        pp, at, a = self._cycle(self.AFTERNOON, None)
        pp.note_write(a._replace(timer_id="s1"), ok=True)
        b = pp.observe(at + _dt.timedelta(seconds=15), BASE + COMPRESSOR, self.SUN, 100.0,
                       hold="the EV is charging")
        self.assertEqual((b.kind, b.timer_id), ("delete", "s1"))

    def test_inside_the_peak_a_hold_changes_nothing(self):
        a = self._cycle(PEAK, "anything at all")[2]
        self.assertEqual(a.kind, "create")

    def test_the_controller_hands_prepos_the_followers_hold(self):
        db = Db()
        db.row(0, 600.0)
        pp = mock.Mock()
        pp.has_history = True
        pp.observe.return_value = prepos._none("x")
        controller.prepos_tick(db.con, pp, mock.Mock(), False, hold="held for a test")
        self.assertEqual(pp.observe.call_args.kwargs["hold"], "held for a test")
        self.assertIn("hold=_follow_hold", inspect.getsource(controller.main))


if __name__ == "__main__":
    unittest.main()
