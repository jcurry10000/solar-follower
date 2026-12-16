#!/usr/bin/env python3
"""
Cross-process mutex for the unit's single local UDP reply port (11018). Pure stdlib.

WHY THIS EXISTS: the unit always answers on the fixed port 11018 no matter which
source port asked, so every process that talks to it must bind 11018 to hear the
reply. Linux's SO_REUSEADDR (not SO_REUSEPORT) hands ALL traffic to whichever socket
bound MOST RECENTLY -- so two processes that overlap don't share the port, one
silently starves the other. `solar_follower.drivers.pomcube.protocol.LocalControl.call()` already binds
per-call rather than for the life of the process, which shrinks the collision window
to the duration of one request/reply; this closes it. A call holds an advisory flock
for exactly as long as it holds the socket, so overlapping callers queue instead of
stealing each other's replies.

Measured on one installation before this lock existed: logger samples landing within
5 s of a controller poll came back ok about 19% of the time, versus about 77% for
samples more than 60 s away from one. The unit's base reply rate was never the problem;
the overlap was.

Advisory only, and deliberately fail-open: if the lockfile can't be created or the
wait times out, the caller proceeds unlocked rather than raising. Degraded contention
is strictly better than a poller that stops collecting data, which is the failure mode
this whole module exists to prevent.
"""
from __future__ import annotations
import contextlib, os, time

from solar_follower.common.env import data_dir

try:
    import fcntl
except ImportError:                     # non-POSIX: no lock, calls just proceed
    fcntl = None

DEFAULT_LOCK_DIR = data_dir()
DEFAULT_TIMEOUT_S = 30.0


def _lock_path(name: str, lock_dir: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return os.path.join(lock_dir, f".{safe}.lock")


@contextlib.contextmanager
def hold(name: str, timeout_s: float = DEFAULT_TIMEOUT_S,
         lock_dir: str = DEFAULT_LOCK_DIR, poll_s: float = 0.05):
    """Hold the named advisory lock for the duration of the `with` block.

    Yields True if the lock was actually acquired, False if it was skipped (no fcntl,
    unwritable lock dir) or the wait timed out. Callers may log the False case but
    should carry on regardless -- see the fail-open note in the module docstring.
    """
    if fcntl is None:
        yield False
        return
    fh = None
    try:
        os.makedirs(lock_dir, exist_ok=True)
        fh = open(_lock_path(name, lock_dir), "a+")
    except OSError:
        if fh is not None:
            fh.close()
        yield False
        return

    deadline = time.time() + max(0.0, timeout_s)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(poll_s)
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()
