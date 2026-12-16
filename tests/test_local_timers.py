"""Offline tests for the local schedule (timer slot) payloads and parsing -- the shapes
observed on a real unit (Create fires on time, Delete removes slots)."""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.drivers.pomcube.protocol import LocalControl as LC


class TimerPayload(unittest.TestCase):
    def test_create_shape(self):
        p = LC.timer_payload("Create", 1789349365, 1789349425, 1789349665, -1500)
        self.assertEqual(list(p), ["Rept"])
        self.assertEqual(p["Rept"]["Create"], ["1789349365"])
        t = p["Rept"]["List"]["1789349365"]
        self.assertEqual(t, {"StartTime": 1789349425, "EndTime": 1789349665, "Power": -1500,
                             "Week": "", "Valid": 1, "TimeId": "1789349365",
                             "Time": "1789349365"})

    def test_delete_shape(self):
        self.assertEqual(LC.timer_payload("Delete", 42),
                         {"Rept": {"Delete": ["42"], "List": {}}})

    def test_bad_action(self):
        with self.assertRaises(ValueError):
            LC.timer_payload("Add", 1, 2, 3, 4)


class ParseTimers(unittest.TestCase):
    def test_list_form(self):
        r = {"Cmd": 136, "Rept": [{"1789086502": {"StartTime": 1, "EndTime": 2, "Power": -3000,
                                                  "Week": "0,1,", "Valid": 0, "Time": 9}}]}
        self.assertEqual(LC.parse_timers(r),
                         {"1789086502": {"StartTime": 1, "EndTime": 2, "Power": -3000,
                                         "Week": "0,1,", "Valid": 0}})

    def test_empty_and_missing(self):
        self.assertEqual(LC.parse_timers({"Cmd": 136, "Rept": []}), {})
        # No reply is UNKNOWN (None), not "no slots" ({}): {} is what a verified Delete
        # looks for, so the old {} here let a failed read confirm a delete.
        self.assertIsNone(LC.parse_timers(None))


class LossyUnit(LC):
    """A unit that silently drops the first `drop` timer writes (wireless link loss)."""
    def __init__(self, drop):
        self.slots, self.drop, self.sent = {}, drop, 0

    def call(self, cmd, fields=None, **kw):
        if cmd != self.SET_TIMERS:
            return None
        self.sent += 1
        if self.sent <= self.drop:
            return None
        r = fields["Rept"]
        if "Create" in r or "Modify" in r:
            self.slots.update(r["List"])
        for tid in r.get("Delete", []):
            self.slots.pop(tid, None)
        return {"Ret": 0}

    def read_timers(self):
        return dict(self.slots)


class TimerRetries(unittest.TestCase):
    """Retry behaviour only. The rate limiter is disabled here and given a throwaway
    state file: these tests must never reach the real ~/pomcube-data state, and a retry
    chasing a lost ack is deliberately NOT throttled (see LocalControl.create_timer)."""
    def setUp(self):
        import solar_follower.drivers.pomcube.protocol as L
        self._sleep, L.time.sleep = L.time.sleep, (lambda s: None)
        self._iv, L.SET_TIMER_MIN_INTERVAL_S = L.SET_TIMER_MIN_INTERVAL_S, 0
        self.rl = os.path.join(tempfile.mkdtemp(), "rl.json")

    def tearDown(self):
        import solar_follower.drivers.pomcube.protocol as L
        L.time.sleep = self._sleep
        L.SET_TIMER_MIN_INTERVAL_S = self._iv

    def test_create_survives_lost_writes(self):
        u = LossyUnit(drop=3)
        self.assertEqual(u.create_timer(1, 2, -700, timer_id=9, ratelimit_state=self.rl), (True, "9"))
        self.assertEqual(u.sent, 4)

    def test_landed_write_is_not_resent(self):
        u = LossyUnit(drop=0)
        u.create_timer(1, 2, -700, timer_id=5, ratelimit_state=self.rl)
        self.assertEqual(u.sent, 1)

    def test_delete_survives_lost_writes(self):
        u = LossyUnit(drop=0)
        u.create_timer(1, 2, -700, timer_id=9, ratelimit_state=self.rl)
        u.drop = u.sent + 2
        self.assertTrue(u.delete_timer(9, ratelimit_state=self.rl))
        self.assertNotIn("9", u.slots)

    def test_gives_up_false(self):
        self.assertEqual(LossyUnit(drop=99).create_timer(1, 2, -700, timer_id=1,
                                                       ratelimit_state=self.rl), (False, "1"))



class ModifyVerification(unittest.TestCase):
    """A Modify is verified on the POWER, not on the slot still being there.

    Presence is unchanged by a Modify, so a presence check passes on the FIRST read --
    before anything has been sent -- and would report success for a write that never
    happened. Observed on a real unit: one slot retargeted 500 -> 1500 ->
    2500 -> 3500 W, delivered power following each time.
    """
    def setUp(self):
        import solar_follower.drivers.pomcube.protocol as L
        self._sleep, L.time.sleep = L.time.sleep, (lambda s: None)
        self._iv, L.SET_TIMER_MIN_INTERVAL_S = L.SET_TIMER_MIN_INTERVAL_S, 0
        self.rl = os.path.join(tempfile.mkdtemp(), "rl.json")

    def tearDown(self):
        import solar_follower.drivers.pomcube.protocol as L
        L.time.sleep = self._sleep
        L.SET_TIMER_MIN_INTERVAL_S = self._iv

    def test_modify_retargets_and_verifies(self):
        u = LossyUnit(drop=0)
        u.create_timer(1, 9, -500, timer_id=7, ratelimit_state=self.rl)
        self.assertTrue(u.modify_timer(7, 1, 9, -3500, ratelimit_state=self.rl))
        self.assertEqual(u.slots["7"]["Power"], -3500)

    def test_a_lost_modify_is_resent_not_reported_as_landed(self):
        u = LossyUnit(drop=0)
        u.create_timer(1, 9, -500, timer_id=7, ratelimit_state=self.rl)
        before = u.sent
        u.drop = u.sent + 2                      # the next two Modifies vanish
        self.assertTrue(u.modify_timer(7, 1, 9, -3500, ratelimit_state=self.rl))
        self.assertGreater(u.sent - before, 1, "a lost Modify must be resent")
        self.assertEqual(u.slots["7"]["Power"], -3500)

    def test_modify_of_a_missing_slot_fails_rather_than_passing_quietly(self):
        u = LossyUnit(drop=99)
        self.assertFalse(u.modify_timer(7, 1, 9, -3500, ratelimit_state=self.rl))


class TimerRateLimit(unittest.TestCase):
    """A hard floor under whatever cadence a controller uses.

    Timer writes are Cmd 135, a different command from setDeviceConfig, so the existing
    config limiter does not cover them. Driving timers to follow the home load means a loop
    that could write every tick with nothing underneath it -- the same unguarded shape
    that let a crash-looping controller poll far too often and eat the logger's samples.
    """
    def setUp(self):
        import solar_follower.drivers.pomcube.protocol as L
        self.L = L
        self._sleep, L.time.sleep = L.time.sleep, (lambda s: None)
        self.rl = os.path.join(tempfile.mkdtemp(), "rl.json")

    def tearDown(self):
        self.L.time.sleep = self._sleep

    def test_second_write_inside_the_floor_is_refused(self):
        from solar_follower.common.ratelimit import RateLimitExceeded
        u = LossyUnit(drop=0)
        u.create_timer(1, 2, -700, timer_id=1, ratelimit_state=self.rl)
        with self.assertRaises(RateLimitExceeded):
            u.create_timer(1, 2, -700, timer_id=2, ratelimit_state=self.rl)

    def test_delete_is_not_blocked_by_a_preceding_create(self):
        """Delete stops a discharge, so it has its own bucket: a create a moment earlier
        must not hold it off for the 30 s floor. Delete-after-delete is still floored."""
        from solar_follower.common.ratelimit import RateLimitExceeded
        u = LossyUnit(drop=0)
        u.create_timer(1, 2, -700, timer_id=1, ratelimit_state=self.rl)
        self.assertTrue(u.delete_timer(1, ratelimit_state=self.rl))
        with self.assertRaises(RateLimitExceeded):
            u.delete_timer(1, ratelimit_state=self.rl)

    def test_retries_within_one_operation_are_not_throttled(self):
        """The gate admits an OPERATION; the resends chasing a lost ack must get through."""
        u = LossyUnit(drop=3)
        ok, _ = u.create_timer(1, 2, -700, timer_id=9, ratelimit_state=self.rl)
        self.assertTrue(ok)
        self.assertEqual(u.sent, 4)      # 3 lost + 1 landed, all inside one admission

if __name__ == "__main__":
    unittest.main()
