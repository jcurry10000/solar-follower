"""The exact packets the controller sends to a Pomcube unit, pinned.

Each scenario drives the real controller, slot, limiter, FILL and evcc code against the
UDP-level simulator in `_fakeunit.py` with a frozen clock, and records every exchange
(command number and the caller's fields) together with every rate-limit check (its key
and its interval). The recordings were made once, on the code as it was before the driver
interface existed, and are stored in `fixtures/wire_golden.json`. Any change to what goes
on the wire, in what order, or under which rate-limit key fails this test.

The fixture is never regenerated. `WIRE_GOLDEN_REGEN=1` writes it only when it does not
exist yet.
"""
import json, os, shutil, sys, tempfile, unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
import _isolate  # noqa: F401,E402
from _fakeunit import FakeUnit, TEST_ENV, HOST, DEVCODE, status_frame, base_config  # noqa: E402
from _frozen import FrozenClock, local_ts  # noqa: E402

# ---- the parts of the harness that follow the code's layout --------------------------------
from solar_follower.adaptive import controller, engine, signals, follow, prepos  # noqa: E402
from solar_follower.adaptive.policy import Policy, BridgeState, save_state  # noqa: E402
from solar_follower.common import ratelimit, db as _db  # noqa: E402
from solar_follower.drivers.pomcube import unitclock  # noqa: E402
from solar_follower.common.rateplan import load_tariff  # noqa: E402
from solar_follower.drivers.pomcube import protocol as _local  # noqa: E402
from solar_follower.logger import battery  # noqa: E402

EVCC_DIR = os.path.join(os.path.dirname(__file__), "..", "evcc")


def live_client(allow_writes=True):
    """The device the controller would build, pinned to the simulated unit."""
    from solar_follower.safety import open_device
    return open_device("pomcube", dict(TEST_ENV), allow_writes=allow_writes, host=HOST)


def evcc_module():
    sys.path.insert(0, EVCC_DIR)
    import pomcube_adapter
    return pomcube_adapter


def env_module():
    from solar_follower.common import env
    return env
# ---------------------------------------------------------------------------------------------

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "wire_golden.json")
TARIFF = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")
# A winter Tuesday. The example plan's peak is 17:00-20:00.
DAY = (2027, 1, 12)


class _Run:
    """One scenario's world: a simulated unit, a frozen clock, a fresh database and fresh
    controller state."""

    def __init__(self, test, hour, minute=0, status=None, config=None, timers=None):
        self.test = test
        self.clock = FrozenClock(local_ts(*DAY, hour, minute)).install(
            test, (controller, engine, signals, unitclock))
        self.unit = FakeUnit(status=status, config=config, timers=timers).install(test)
        tmp = tempfile.mkdtemp(prefix="wire-golden-")
        test.addCleanup(shutil.rmtree, tmp, True)
        self.tmp = tmp
        real_check = ratelimit.check_and_record
        unit = self.unit

        def check(name, interval, path):
            unit.note("RL", name, interval)
            return real_check(name, interval, os.path.join(tmp, "ratelimit.json"))
        for target, name, val in (
                (ratelimit, "check_and_record", check),
                (controller, "CLOCK_STATE_PATH", os.path.join(tmp, "clock.json")),
                (controller, "_last_applied", {}),
                (controller, "_live_floor", {"raw": None}),
                (controller, "_follow_hold", None),
                (controller, "_export_block", None),
                (_local, "DEFAULT_ADDR_CACHE", os.path.join(tmp, "unit_addr.json")),
                (unitclock, "LOCATION_PATH", os.path.join(tmp, "loc.json")),
                (unitclock, "_known", {"location": None})):
            p = mock.patch.object(target, name, val)
            p.start()
            test.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"SOLAR_FOLLOWER_DATA_DIR": tmp})
        p.start()
        test.addCleanup(p.stop)
        controller._limiter.update(tries=0, day=None, on=0)
        test.addCleanup(controller._limiter.update, tries=0, day=None, on=0)
        p = mock.patch("builtins.print")
        p.start()
        test.addCleanup(p.stop)
        self.con = battery.init_db(os.path.join(tmp, "t.db"))
        self.con.row_factory = __import__("sqlite3").Row
        self.tariff = load_tariff(TARIFF)

    def tick(self, client=None, live=True, pol=None, guard="off", strategy="rule"):
        client = client or live_client()
        try:
            controller.tick(self.con, self.tariff, pol or Policy(), None, client, live,
                            strategy, guard)
        except Exception as e:
            self.unit.note("EXC", type(e).__name__)

    def grid_samples(self, present=True, n=24):
        now = self.clock.t
        for i in range(n):
            ts = int(now - (n - 1 - i) * 15)
            raw = {"Grid": {"P": 10, "S": 1 if present else 0, "A": 0}, "LeftTime": 0}
            self.con.execute("INSERT INTO samples (ts, ok, soc_pct, grid_v, raw) "
                             "VALUES (?,1,80,?,?)",
                             (ts, 230.0 if present else 0.0, json.dumps(raw)))
        self.con.commit()


def drift():
    """A unit config left behind by a grid charge, so a tick has something to put back."""
    return dict(base_config(), ACDCForceCHGEN=1, ForceGridCHG_SOC=950, ForceGridStopCHG_SOC=950,
                OnGridLoadStopDSGSOC=200, LowBatterySoc=100, FillUp=1)


def _actor(run):
    return follow.Follower(run.tariff, 30.0, 20.0)


def _slot_action(kind, watts, tid, start, end):
    return prepos.Action(kind, watts, tid, start, end, "golden")


# ---- scenarios -------------------------------------------------------------------------------
def s_offpeak_first_write(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.tick()
    return r.unit.record


def s_offpeak_in_sync_next_tick(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.tick()
    r.clock.advance(300)
    r.tick()
    return r.unit.record


def s_prepeak_topup(t):
    r = _Run(t, 14, 30, status=status_frame(soc_pct=40))
    r.tick()
    r.clock.advance(300)
    r.tick()
    return r.unit.record


def s_peak(t):
    r = _Run(t, 18, status=status_frame(soc_pct=80), config=drift())
    r.tick()
    return r.unit.record


def s_low_soc_peak(t):
    r = _Run(t, 18, status=status_frame(soc_pct=12), config=drift())
    r.tick()
    return r.unit.record


def s_mode_guard_export(t):
    cfg = dict(base_config(), DumpEnergy_En=1, Meter_En=1)
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=cfg)
    r.tick(guard="live")
    return r.unit.record


def s_mode_guard_mixed(t):
    cfg = dict(base_config(), DumpEnergy_En=0, Meter_En=1)
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=cfg)
    r.tick(guard="live")
    return r.unit.record


def s_mode_guard_shadow(t):
    cfg = dict(base_config(), DumpEnergy_En=1, Meter_En=1)
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=cfg)
    r.tick(guard="shadow")
    return r.unit.record


def s_limiter_on_in_tick(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60))
    r.grid_samples(present=True)
    r.tick(pol=Policy(pack_max_discharge_w=4000.0))
    return r.unit.record


def s_clock_correction(t):
    cfg = dict(base_config(), TimeZone=2)
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=cfg)
    r.tick()
    return r.unit.record


def s_clock_waits_in_peak(t):
    cfg = dict(base_config(), TimeZone=2)
    r = _Run(t, 18, status=status_frame(soc_pct=80), config=cfg)
    r.tick()
    return r.unit.record


def s_field_restore(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60),
             config=dict(base_config(), BMSMaxCHGPower=3000))
    path = os.path.join(r.tmp, "restore.json")
    with open(path, "w") as f:
        json.dump({"field": "BMSMaxCHGPower", "restore": 5000, "until": r.clock.t - 60}, f)
    with mock.patch.object(controller.modeguard, "FIELD_RESTORE_PATH", path):
        r.tick()
    return r.unit.record


def s_config_read_fails(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.unit.silent_reads[110] = 8
    r.tick()
    return r.unit.record


def s_lost_ack(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.unit.drop_ack = 1
    r.tick()
    return r.unit.record


def s_rate_limited_second_write(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.tick()
    r.clock.advance(30)
    r.unit.config["OnGridLoadStopDSGSOC"] = 500        # drifts, so a write is wanted again
    r.tick()
    return r.unit.record


def s_tick_shadow(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.tick(live=False)
    return r.unit.record


def s_tick_write_gated(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=drift())
    r.tick(client=live_client(allow_writes=False))
    return r.unit.record


def s_slots_create_modify_delete(t):
    r = _Run(t, 23, status=status_frame(soc_pct=70))
    c, a = live_client(), _actor(r)
    now = int(r.clock.t)
    controller.apply_slot_action(r.con, _slot_action("create", 600, None, now, now + 900), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    tid = next(iter(r.unit.timers), None)
    r.clock.advance(40)
    controller.apply_slot_action(r.con, _slot_action("modify", 900, tid, now, now + 900), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    r.clock.advance(40)
    controller.apply_slot_action(r.con, _slot_action("modify", 900, tid, now, now + 1800), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    r.clock.advance(40)
    controller.apply_slot_action(r.con, _slot_action("delete", None, tid, None, None), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    return r.unit.record


def s_slot_modify_stale_window(t):
    r = _Run(t, 23, status=status_frame(soc_pct=70))
    now = int(r.clock.t)
    r.unit.timers["1000"] = {"StartTime": now, "EndTime": now + 900, "Power": -600,
                             "Week": "", "Valid": 1}
    r.unit.stale_modify = 99
    c, a = live_client(), _actor(r)
    controller.apply_slot_action(r.con, _slot_action("modify", 600, "1000", now, now + 1800),
                                 a, c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    return r.unit.record


def s_slot_lost_create_then_orphan_withdrawn(t):
    r = _Run(t, 23, status=status_frame(soc_pct=70))
    r.unit.drop_ack = 1                 # the create lands but its ack is lost
    r.unit.silent_reads[136] = 8 * 5 * 2   # and no slot list can be read back
    c, a = live_client(), _actor(r)
    now = int(r.clock.t)
    controller.apply_slot_action(r.con, _slot_action("create", 500, None, now, now + 900), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    r.unit.silent_reads[136] = 0
    r.clock.advance(60)
    controller.withdraw_orphans(r.con, a, c, True, "FOLLOW", "follow_log",
                                _db.ensure_follow_log)
    return r.unit.record


def s_slot_rate_limited(t):
    r = _Run(t, 23, status=status_frame(soc_pct=70))
    c, a = live_client(), _actor(r)
    now = int(r.clock.t)
    controller.apply_slot_action(r.con, _slot_action("create", 600, None, now, now + 900), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    tid = next(iter(r.unit.timers), None)
    r.clock.advance(5)
    controller.apply_slot_action(r.con, _slot_action("modify", 800, tid, now, now + 900), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    r.clock.advance(5)
    controller.apply_slot_action(r.con, _slot_action("delete", None, tid, None, None), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    return r.unit.record


def s_slots_write_gated(t):
    r = _Run(t, 23, status=status_frame(soc_pct=70))
    c, a = live_client(allow_writes=False), _actor(r)
    now = int(r.clock.t)
    controller.apply_slot_action(r.con, _slot_action("create", 600, None, now, now + 900), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    controller.apply_slot_action(r.con, _slot_action("delete", None, "1000", None, None), a,
                                 c, True, "FOLLOW", "follow_log", _db.ensure_follow_log)
    return r.unit.record


def s_limiter_tick_outage(t):
    r = _Run(t, 12, status=status_frame(soc_pct=60), config=dict(base_config(),
                                                                 BMSMaxDSGPower=4000))
    r.grid_samples(present=False)
    controller._last_applied[controller.LIMIT_FIELD] = 4000
    controller.limiter_tick(r.con, live_client(), Policy(pack_max_discharge_w=4000.0), True)
    return r.unit.record


def s_fill_loop(t):
    r = _Run(t, 12, status=status_frame(soc_pct=50))
    path = os.path.join(r.tmp, "state.json")
    save_state(path, BridgeState(fill_active=True, fill_mode="now", fill_target_pct=90.0))
    plan = r.tariff.to_rateplan(engine._dt.datetime.now())
    try:
        engine.run_fill_only(live_client(), plan, Policy(), once=True, state_path=path)
    except Exception as e:
        r.unit.note("EXC", type(e).__name__)
    return r.unit.record


def s_fill_loop_complete(t):
    r = _Run(t, 12, status=status_frame(soc_pct=91))
    path = os.path.join(r.tmp, "state.json")
    save_state(path, BridgeState(fill_active=True, fill_mode="now", fill_target_pct=90.0))
    plan = r.tariff.to_rateplan(engine._dt.datetime.now())
    engine.run_fill_only(live_client(), plan, Policy(), once=True, state_path=path)
    return r.unit.record


def _evcc(t, allow):
    r = _Run(t, 12, status=status_frame(soc_pct=60))
    mod = evcc_module()
    env = env_module()
    p = mock.patch.object(env, "load_env", lambda path=None: dict(TEST_ENV))
    p.start()
    t.addCleanup(p.stop)
    with mock.patch.dict(os.environ, {"SOLAR_FOLLOWER_ALLOW_WRITES": "1" if allow else "0"}):
        with mock.patch("sys.stderr"):
            mod.cmd_set(SimpleNamespace(what="mode", value=mod.MODE_HOLD))
            mod.cmd_get(SimpleNamespace(field="soc", sim=False))
    return r.unit.record


def s_evcc_hold(t):
    return _evcc(t, True)


def s_evcc_hold_gated(t):
    return _evcc(t, False)


SCENARIOS = {k[2:]: v for k, v in sorted(globals().items()) if k.startswith("s_")}
WRITE_CMDS = (130, 135)
SHADOW = ("tick_shadow", "tick_write_gated", "slots_write_gated", "evcc_hold_gated",
          "mode_guard_shadow")


class _Scratch(unittest.TestCase):
    def runTest(self):
        pass


class WireGolden(unittest.TestCase):
    maxDiff = None

    def _record_all(self):
        """Each scenario runs in its own scratch test case, so its patches and clock are
        undone before the next one starts."""
        out = {}
        for name, fn in SCENARIOS.items():
            scratch = _Scratch()
            try:
                out[name] = fn(scratch)
            finally:
                scratch.doCleanups()
        return out

    def test_every_scenario_sends_exactly_the_recorded_packets(self):
        got = self._record_all()
        if not os.path.exists(FIXTURE):
            if os.environ.get("WIRE_GOLDEN_REGEN") != "1":
                self.fail("fixtures/wire_golden.json is missing")
            with open(FIXTURE, "w") as f:
                json.dump(got, f, indent=1, sort_keys=True)
                f.write("\n")
        with open(FIXTURE) as f:
            want = json.load(f)
        self.assertEqual(sorted(got), sorted(want))
        for name in want:
            with self.subTest(scenario=name):
                self.assertEqual(got[name], want[name])

    def test_shadow_scenarios_send_no_write(self):
        with open(FIXTURE) as f:
            want = json.load(f)
        for name in SHADOW:
            cmds = [e[0] for e in want[name] if isinstance(e[0], int)]
            self.assertFalse(any(c in WRITE_CMDS for c in cmds), name)

    def test_live_scenarios_do_write(self):
        """Guard against a golden that pins nothing: most scenarios must send a write."""
        with open(FIXTURE) as f:
            want = json.load(f)
        writing = [n for n, rec in want.items()
                   if any(e[0] in WRITE_CMDS for e in rec if isinstance(e[0], int))]
        self.assertGreaterEqual(len(writing), 15, writing)


class LimiterReleaseAboveTheHoldLimit(unittest.TestCase):
    """Not a golden scenario: a unit whose shipped discharge value is above the driver's
    12,500 W hold limit must still get its limiter release."""

    def test_the_release_to_15000_w_is_sent(self):
        r = _Run(self, 12, status=status_frame(soc_pct=60),
                 config=dict(base_config(), BMSMaxDSGPower=4000))
        r.grid_samples(present=False)
        controller._last_applied[controller.LIMIT_FIELD] = 4000
        pol = Policy(pack_max_discharge_w=4000.0, pack_shipped_max_discharge_w=15000.0)
        with mock.patch("builtins.print"):
            controller.limiter_tick(r.con, live_client(), pol, True)
        writes = [e for e in r.unit.record if e[0] == 130]
        self.assertEqual(len(writes), 1, r.unit.record)
        self.assertEqual(json.loads(writes[0][1]), {"BMSMaxDSGPower": 15000})


if __name__ == "__main__":
    unittest.main()
