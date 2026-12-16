"""The safety gate in front of every driver: shadow, argument limits, rate-limit floors,
the daily backstop and read freshness. Exercised on the fake driver."""
import json, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common import ratelimit  # noqa: E402
from solar_follower.common.errors import (HoldLimitExceeded, StaleLinkError,  # noqa: E402
                                          WriteNotSent)
from solar_follower.drivers.fake import FakeDriver  # noqa: E402
from solar_follower.safety import SafeDevice, KEYS, WRITE_BACKSTOP_PER_DAY  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_900_000_000.0

    def __call__(self):
        return self.t


class Gate(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.clock = Clock()
        p = mock.patch.object(ratelimit.time, "time", self.clock)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("solar_follower.safety.time.time", self.clock)
        p.start()
        self.addCleanup(p.stop)
        self.drv = FakeDriver({}, clock=self.clock)
        p = mock.patch("builtins.print")
        p.start()
        self.addCleanup(p.stop)

    def dev(self, allow=True, **kw):
        return SafeDevice(self.drv, allow_writes=allow,
                          ratelimit_state=os.path.join(self.dir, "rl.json"),
                          backstop_state=os.path.join(self.dir, "bs.json"), **kw)

    def writes(self):
        return [c for c in self.drv.calls if c[0] in
                ("write_settings", "create_hold", "modify_hold", "release_hold")]

    def test_shadow_sends_nothing_and_returns_the_old_shapes(self):
        d = self.dev(allow=False)
        self.assertIsNone(d.apply_config({"discharge_floor_pct": 30.0}))
        self.assertEqual(tuple(d.create_slot(0, 900, 500)), (False, None))
        self.assertFalse(d.modify_slot("1", 0, 900, 500))
        self.assertFalse(d.delete_slot("1"))
        self.assertEqual(self.writes(), [])

    def test_the_floors_use_the_old_keys_and_intervals(self):
        seen = []
        real = ratelimit.check_and_record

        def spy(name, interval, path):
            seen.append((name, interval))
            return real(name, interval, path)
        with mock.patch.object(ratelimit, "check_and_record", spy):
            d = self.dev()
            d.read_status()
            d.apply_config({"discharge_floor_pct": 30.0})
            ok, hid = d.create_slot(self.clock.t, self.clock.t + 900, 500)
            self.clock.t += 31
            d.modify_slot(hid, self.clock.t, self.clock.t + 900, 600)
            d.delete_slot(hid)
        self.assertEqual(seen, [("battery_set_config", 60), ("battery_set_timer", 30),
                                ("battery_set_timer", 30), ("battery_delete_timer", 30)])
        self.assertEqual(set(KEYS.values()), {n for n, _ in seen})

    def test_a_second_settings_write_inside_the_floor_is_not_sent(self):
        d = self.dev()
        d.read_status()
        d.apply_config({"discharge_floor_pct": 30.0})
        self.clock.t += 30
        with self.assertRaises(WriteNotSent):
            d.apply_config({"discharge_floor_pct": 31.0})
        self.assertEqual(len(self.writes()), 1)

    def test_a_release_is_never_blocked_by_a_create(self):
        d = self.dev()
        d.read_status()
        ok, hid = d.create_slot(self.clock.t, self.clock.t + 900, 500)
        self.assertTrue(d.delete_slot(hid))

    def test_hold_limits(self):
        d = self.dev()
        d.read_status()
        t = self.clock.t
        for args in ((t, t + 900, 0), (t, t + 900, 5001), (t, t, 500), (t, t + 3601, 500),
                     (t + 10, t, 500), (t, t + 900, "x")):
            with self.assertRaises(HoldLimitExceeded, msg=args):
                d.create_slot(*args)
        self.assertEqual(self.writes(), [])

    def test_the_hold_ceiling_is_the_drivers_ac_limit_only(self):
        # The policy's pack limit is not an AC-output limit (a hold counts the array too);
        # the limiter protects the pack. The gate applies the driver's own limit.
        d = self.dev()
        d.read_status()
        self.assertEqual(d.hold_ceiling_w(), 5000.0)
        ok, _ = d.create_slot(self.clock.t, self.clock.t + 900, 5000)
        self.assertTrue(ok)

    def test_a_slot_above_the_ceiling_is_clamped_before_the_gate(self):
        from types import SimpleNamespace
        from solar_follower.adaptive import controller
        from solar_follower.adaptive.prepos import Action
        d = self.dev()
        d.read_status()
        seen = []
        actor = SimpleNamespace(writes_used=0, max_writes=10,
                                note_write=lambda a, ok: seen.append((a, ok)),
                                note_unsent=lambda a: seen.append((a, None)))
        a = Action("create", 6000, None, int(self.clock.t), int(self.clock.t) + 900, "test")
        with mock.patch.object(controller, "_log_slot_decision"), \
                mock.patch.object(controller, "persist_slot_ids"):
            controller.apply_slot_action(None, a, actor, d, True, "FOLLOW", "follow_log",
                                         None)
        self.assertEqual([c[3] for c in self.drv.calls if c[0] == "create_hold"], [5000])
        self.assertEqual(seen[0][0].watts, 5000)
        self.assertTrue(seen[0][1])

    def test_a_gate_refusal_is_not_logged_as_a_rate_limit(self):
        from types import SimpleNamespace
        from solar_follower.adaptive import controller
        from solar_follower.adaptive.prepos import Action
        d = self.dev()
        d.read_status()
        actor = SimpleNamespace(writes_used=0, max_writes=10, note_write=lambda a, ok: None,
                                note_unsent=lambda a: None)
        a = Action("create", 500, None, int(self.clock.t), int(self.clock.t) + 7200, "test")
        with mock.patch("builtins.print") as p:
            controller.apply_slot_action(None, a, actor, d, True, "FOLLOW", "follow_log",
                                         None)
        text = " ".join(str(c) for c in p.call_args_list)
        self.assertIn("refused by the safety gate (HoldLimitExceeded)", text)
        self.assertNotIn("rate-limited", text)

    def test_a_pack_limit_above_the_device_maximum_is_refused(self):
        d = self.dev()
        d.read_status()
        with self.assertRaises(HoldLimitExceeded):
            d.apply_config({"pack_max_discharge_w": 5001})

    def test_a_policy_the_driver_cannot_accept_stops_the_program(self):
        from solar_follower.adaptive.policy import Policy
        from solar_follower.safety import open_device
        for pol in (Policy(pack_max_discharge_w=4000.0, pack_shipped_max_discharge_w=15000.0),
                    Policy(pack_max_discharge_w=6000.0)):
            with self.assertRaises(SystemExit) as e:
                open_device("fake", {}, policy=pol)
            self.assertIn("refusing to start", str(e.exception))
        open_device("fake", {}, policy=Policy(pack_max_discharge_w=4000.0,
                                              pack_shipped_max_discharge_w=5000.0))
        # Without the limiter the shipped value is never written, so it is not checked.
        open_device("fake", {}, policy=Policy(pack_shipped_max_discharge_w=15000.0))
        # The Pomcube driver knows no pack maximum, so any shipped value is accepted.
        open_device("pomcube", {"POMCUBE_DEV_CODE": "PC-TEST-DEVCODE-1"},
                    policy=Policy(pack_max_discharge_w=4000.0,
                                  pack_shipped_max_discharge_w=15000.0), host="192.0.2.10")

    def test_an_empty_patch_is_refused(self):
        with self.assertRaises(ValueError):
            self.dev().apply_config({})

    def test_the_backstop(self):
        with open(os.path.join(self.dir, "bs.json"), "w") as f:
            json.dump([self.clock.t - 10] * WRITE_BACKSTOP_PER_DAY, f)
        d = self.dev()
        d.read_status()
        with self.assertRaises(HoldLimitExceeded):
            d.create_slot(self.clock.t, self.clock.t + 900, 500)
        self.assertTrue(d.delete_slot("1") in (True, False))     # releases are not counted
        self.assertEqual([c[0] for c in self.writes()], ["release_hold"])

    def test_old_backstop_entries_age_out(self):
        with open(os.path.join(self.dir, "bs.json"), "w") as f:
            json.dump([self.clock.t - 90000] * WRITE_BACKSTOP_PER_DAY, f)
        d = self.dev()
        d.read_status()
        ok, _ = d.create_slot(self.clock.t, self.clock.t + 900, 500)
        self.assertTrue(ok)

    def test_a_stale_link_is_read_first_and_refused_when_silent(self):
        d = self.dev()
        self.drv.offline(True)
        with self.assertRaises(StaleLinkError):
            d.apply_config({"discharge_floor_pct": 30.0})
        self.assertEqual(self.writes(), [])
        self.drv.offline(False)
        self.clock.t += 61
        d.apply_config({"discharge_floor_pct": 30.0})
        self.assertEqual(len(self.writes()), 1)

    def test_every_refusal_is_write_not_sent(self):
        from solar_follower.common.ratelimit import RateLimitExceeded
        for cls in (HoldLimitExceeded, StaleLinkError, RateLimitExceeded):
            self.assertTrue(issubclass(cls, WriteNotSent))

    def test_open_device_builds_the_named_driver(self):
        from solar_follower.safety import open_device
        d = open_device("fake", {}, allow_writes=False)
        self.assertEqual(d.driver.NAME, "fake")
        self.assertFalse(d.allow_writes)


if __name__ == "__main__":
    unittest.main()
