"""Offline tests for the shared rate-limit guardrail -- no network, no device I/O."""
import os, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common import ratelimit as R


class TestCheckAndRecord(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".json")
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_first_call_always_allowed(self):
        R.check_and_record("x", 60, self.path)   # must not raise

    def test_immediate_second_call_blocked(self):
        R.check_and_record("x", 60, self.path)
        with self.assertRaises(R.RateLimitExceeded):
            R.check_and_record("x", 60, self.path)

    def test_different_names_are_independent(self):
        R.check_and_record("a", 60, self.path)
        R.check_and_record("b", 60, self.path)   # must not raise -- different bucket

    def test_call_allowed_after_interval_elapses(self):
        R.check_and_record("x", 0.05, self.path)
        time.sleep(0.06)
        R.check_and_record("x", 0.05, self.path)   # must not raise

    def test_state_persists_across_separate_calls_same_file(self):
        R.check_and_record("x", 60, self.path)
        with self.assertRaises(R.RateLimitExceeded):
            R.check_and_record("x", 60, self.path)   # simulates a second process/restart

    def test_exception_reports_remaining_wait(self):
        R.check_and_record("x", 60, self.path)
        try:
            R.check_and_record("x", 60, self.path)
            self.fail("expected RateLimitExceeded")
        except R.RateLimitExceeded as e:
            self.assertGreater(e.wait_s, 0)
            self.assertLessEqual(e.wait_s, 60)

    def test_seconds_since_last_none_when_never_called(self):
        self.assertIsNone(R.seconds_since_last("never", self.path))

    def test_seconds_since_last_reports_elapsed(self):
        R.check_and_record("x", 60, self.path)
        self.assertLess(R.seconds_since_last("x", self.path), 1.0)


if __name__ == "__main__":
    unittest.main()
