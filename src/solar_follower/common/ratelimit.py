#!/usr/bin/env python3
"""
Hard rate-limit guardrail on outbound WRITES to third-party devices/APIs -- defense in
depth UNDERNEATH any decision-engine-level deadband/min-interval logic (solar_follower.climate.
policy.deadband_f, min_hold_interval_min, etc.), so a bug or a bad interaction upstream
can never turn into a flood of requests against the battery's local UDP command handler
or ecobee's cloud API. The decision engine deciding "don't write yet" is one layer; this
is the layer that makes it structurally impossible to write too often even if that
first layer has a bug -- the two are meant to overlap, not substitute for each other.

Persists last-call time to a small JSON state file (survives process restarts, and is
shared across whichever process calls it) rather than in-memory -- a crash-looping
controller restarting every few seconds shouldn't reset the clock and get a free pass.
"""
from __future__ import annotations
import json, os, time
from solar_follower.common.errors import WriteNotSent


class RateLimitExceeded(WriteNotSent):
    def __init__(self, name: str, wait_s: float):
        self.name, self.wait_s = name, wait_s
        super().__init__(f"rate limit: '{name}' was called again {wait_s:.0f}s "
                         f"before its minimum interval elapsed")


def _load(path: str) -> dict:
    """An unreadable state file is an EMPTY one. It used to raise, and a file truncated
    by a power cut then failed every battery write before it was sent -- reverts, mode
    re-asserts and slot deletes included -- until someone deleted it by hand."""
    try:
        with open(path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)               # never a half-written file under the real name


def check_and_record(name: str, min_interval_s: float, state_path: str) -> None:
    """Raise RateLimitExceeded if `name` was last recorded less than min_interval_s
    ago; otherwise record `now` and let the caller proceed. Call this IMMEDIATELY
    before the actual network/device write, not before deciding whether to write --
    it should be the last gate, not an early one a retry could route around."""
    state = _load(state_path)
    now = time.time()
    last = state.get(name)
    if not isinstance(last, (int, float)) or last > now:
        last = None                     # garbage, or stamped by a clock that was ahead
    if last is not None and (now - last) < min_interval_s:
        raise RateLimitExceeded(name, min_interval_s - (now - last))
    state[name] = now
    try:
        _save(state_path, state)
    except OSError as e:
        # A full or read-only disk must not stop a battery write: the write that cannot
        # go out may be the one that ends a grid charge. The limit is then unenforced
        # until the disk recovers, which is said rather than hidden.
        print(f"   [rate-limit] could not record '{name}' ({type(e).__name__}: {e}) -- "
              f"allowing the write unrecorded", flush=True)


def seconds_since_last(name: str, state_path: str) -> float | None:
    """None if `name` has never been recorded."""
    last = _load(state_path).get(name)
    return None if not isinstance(last, (int, float)) else time.time() - last
