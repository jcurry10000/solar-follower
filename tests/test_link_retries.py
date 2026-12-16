"""Read retries over a lossy radio link, and the attempt count that makes it visible.

A wireless link to the unit can be marginal, with 20% packet loss or more. A sample fails only when every attempt
fails and each attempt is a request plus a reply, so

    p(sample fails) = (1 - (1-loss)^2) ^ attempts

At the old 3 attempts that predicts 4.7% at 20% loss and 26% at 40%; a logger on a
marginal link measured about those rates. Retries are the floor under a bad link, not a fix for
it, so the attempt count is recorded per sample -- `ok` alone only goes bad after the
retry budget is already exhausted, which is too late to see it coming.
"""
import os, socket, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.drivers.pomcube import protocol as _local


class _Env(dict):
    pass


def _client():
    with mock.patch.object(_local.LocalControl, "_my_ip", lambda self: "192.0.2.2"):
        c = _local.LocalControl.__new__(_local.LocalControl)
    c.host = "192.0.2.1"; c.devcode = "X"; c.tz = 2
    c.timeout = _local.LocalControl.READ_TIMEOUT_S
    c.lock_timeout = 1.0
    c.last_attempts = 0
    return c


class RetryBudget(unittest.TestCase):
    def test_read_status_uses_the_measured_budget(self):
        c = _client()
        seen = {}

        def fake_call(cmd, fields=None, timeout=None, attempts=1, retry_wait_s=1.0):
            seen.update(attempts=attempts, timeout=timeout, wait=retry_wait_s)
            return {"Cmd": cmd}
        c.call = fake_call
        c.read_status()
        self.assertEqual(seen["attempts"], _local.LocalControl.READ_ATTEMPTS)
        self.assertEqual(seen["timeout"], _local.LocalControl.READ_TIMEOUT_S)
        self.assertEqual(seen["wait"], _local.LocalControl.READ_RETRY_WAIT_S)

    def test_the_budget_fits_inside_a_60s_poll(self):
        """Worst case must leave the 60 s logger interval intact, or retries turn one
        bad sample into two."""
        L = _local.LocalControl
        worst = L.READ_ATTEMPTS * L.READ_TIMEOUT_S + (L.READ_ATTEMPTS - 1) * L.READ_RETRY_WAIT_S
        self.assertLess(worst, 45.0, f"worst-case read is {worst:.1f}s")

    def test_more_attempts_than_before(self):
        """Regression guard on the actual sizing decision: 3 attempts left a 40%-loss
        afternoon at 26% missed samples."""
        self.assertGreaterEqual(_local.LocalControl.READ_ATTEMPTS, 6)


class AttemptsAreCounted(unittest.TestCase):
    def setUp(self):
        self.c = _client()

    def _with_replies(self, pattern):
        """pattern: list of True/False -- whether each exchange gets a reply."""
        calls = iter(pattern)

        def once(cmd, fields=None, timeout=None):
            return {"Cmd": cmd} if next(calls) else None
        self.c._call_once = once
        return self.c

    def test_counts_a_first_try_success(self):
        c = self._with_replies([True])
        with mock.patch.object(_local, "_portlock", mock.MagicMock()):
            self.assertIsNotNone(c.call("Status", attempts=8, retry_wait_s=0))
        self.assertEqual(c.last_attempts, 1)

    def test_counts_a_late_success(self):
        c = self._with_replies([False, False, True])
        with mock.patch.object(_local, "_portlock", mock.MagicMock()):
            self.assertIsNotNone(c.call("Status", attempts=8, retry_wait_s=0))
        self.assertEqual(c.last_attempts, 3)

    def test_counts_a_total_failure_as_the_full_budget(self):
        c = self._with_replies([False] * 8)
        with mock.patch.object(_local, "_portlock", mock.MagicMock()):
            self.assertIsNone(c.call("Status", attempts=8, retry_wait_s=0))
        self.assertEqual(c.last_attempts, 8)


class FailureModel(unittest.TestCase):
    """The arithmetic the budget was sized from, kept honest."""

    @staticmethod
    def _p_fail(loss, attempts):
        return (1 - (1 - loss) ** 2) ** attempts

    def test_three_attempts_reproduced_what_was_observed(self):
        self.assertAlmostEqual(self._p_fail(0.20, 3), 0.047, places=2)   # ~5% overnight
        self.assertAlmostEqual(self._p_fail(0.40, 3), 0.262, places=2)   # ~26% afternoon

    def test_the_new_budget_is_an_order_of_magnitude_better(self):
        a = _local.LocalControl.READ_ATTEMPTS
        self.assertLess(self._p_fail(0.40, a), self._p_fail(0.40, 3) / 8)


if __name__ == "__main__":
    unittest.main()
