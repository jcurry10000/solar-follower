"""A failed write has two very different causes and they must not share one message.

`set_config` returns (ok, reply). reply is None when nothing came back at all -- a lost
datagram on a wireless link, where the unit never spoke and so never refused anything.
Reporting that as "rejected: None" points the reader at a
bad config field when the real story is link loss, and hides the operationally important
part: the patch may have been applied and only the ack went missing.
"""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import tempfile
from solar_follower.common.errors import NoAckError
from solar_follower.drivers.pomcube.driver import PomcubeDriver
from solar_follower.safety import SafeDevice


class _FakeLC:
    """Stands in for LocalControl: no env, no socket, no unit."""
    def __init__(self, result):
        self.result = result
        self.sent = []

    def set_config(self, fields, ratelimit_state=None):
        self.sent.append(fields)
        return self.result


def _client(result, allow_writes=True):
    d = tempfile.mkdtemp()
    drv = PomcubeDriver({}, lc=_FakeLC(result))
    c = SafeDevice(drv, allow_writes=allow_writes,
                   ratelimit_state=os.path.join(d, "rl.json"),
                   backstop_state=os.path.join(d, "bs.json"))
    c.lc = drv.lc
    return c


class WriteFailureClassification(unittest.TestCase):
    def test_no_reply_is_a_lost_ack_not_a_rejection(self):
        c = _client((False, None))
        with self.assertRaises(NoAckError) as e:
            c.apply_config({"LowBatterySoc": 200})
        msg = str(e.exception)
        self.assertIn("no ack", msg)
        self.assertNotIn("rejected", msg)
        self.assertIn("may or may not", msg)      # the write's fate is genuinely unknown

    def test_a_reply_that_is_not_ret_zero_is_a_real_rejection(self):
        c = _client((False, {"Cmd": 130, "Ret": 5}))
        with self.assertRaises(RuntimeError) as e:
            c.apply_config({"LowBatterySoc": 200})
        msg = str(e.exception)
        self.assertIn("rejected", msg)
        self.assertIn("'Ret': 5", msg)            # name what actually came back
        self.assertNotIsInstance(e.exception, NoAckError)

    def test_no_ack_is_still_a_runtime_error_for_existing_handlers(self):
        """The controller's tick loop catches Exception broadly; this must not slip past
        any narrower `except RuntimeError` either."""
        self.assertTrue(issubclass(NoAckError, RuntimeError))

    def test_success_returns_the_reply_and_raises_nothing(self):
        c = _client((True, {"Cmd": 130, "Ret": 0}))
        self.assertEqual(c.apply_config({"LowBatterySoc": 200}), {"Cmd": 130, "Ret": 0})

    def test_write_gate_still_blocks_before_any_of_this(self):
        c = _client((False, None), allow_writes=False)
        self.assertIsNone(c.apply_config({"LowBatterySoc": 200}))
        self.assertEqual(c.lc.sent, [])           # SHADOW never reaches the unit


if __name__ == "__main__":
    unittest.main()
