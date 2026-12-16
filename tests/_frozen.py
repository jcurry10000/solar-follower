"""A frozen clock for tests that must be byte-for-byte repeatable.

`FrozenClock.install(test, modules)` patches `time.time` and `time.sleep` (a sleep moves
the clock on instead of waiting) and replaces the `_dt` module attribute of each module in
`modules` with a copy of `datetime` whose `datetime.now()` reads the frozen clock. The
process time zone is set to Europe/Berlin for the duration, so local times do not depend
on the machine that runs the tests.
"""
import datetime as _real_dt
import os
import time
import types
from unittest import mock


class FrozenClock:
    def __init__(self, start_ts):
        self.t = float(start_ts)

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, float(s))

    def advance(self, s):
        self.t += float(s)

    def install(self, test, modules=()):
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()

        def restore_tz():
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()
        test.addCleanup(restore_tz)
        for name, fn in (("time", self.time), ("sleep", self.sleep)):
            p = mock.patch.object(time, name, fn)
            p.start()
            test.addCleanup(p.stop)
        clock = self

        class _FrozenDateTime(_real_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return _real_dt.datetime.fromtimestamp(clock.t, tz)

        shim = types.ModuleType("datetime_frozen")
        for k in dir(_real_dt):
            if not k.startswith("__"):
                setattr(shim, k, getattr(_real_dt, k))
        shim.datetime = _FrozenDateTime
        for m in modules:
            p = mock.patch.object(m, "_dt", shim)
            p.start()
            test.addCleanup(p.stop)
        return self


def local_ts(y, mo, d, h, mi=0):
    """POSIX seconds for a Europe/Berlin wall-clock time (fixed by the frozen clock's zone)."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    time.tzset()
    try:
        return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()
