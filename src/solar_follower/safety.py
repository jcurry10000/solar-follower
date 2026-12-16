"""The safety gate between the controllers and any device driver.

Every program that may write to a battery obtains its device through `open_device()`, which
returns a `SafeDevice`. The gate checks every write in this order, before the driver sees
it:

  1. Shadow: unless writes are allowed, it prints what it would have sent and sends nothing.
  2. Arguments: an empty settings patch, a hold outside the driver's power or window
     limits, or a pack discharge limit above the driver's own pack maximum (when the driver
     knows one) is refused. The hold ceiling is the driver's AC-output limit only. A hold
     includes the solar array's output (HOLD_INCLUDES_PV), so the policy's pack discharge
     limit cannot be turned into an AC-output ceiling soundly; the pack is protected by the
     limiter, which writes that limit to the device itself.
  3. Minimum interval: settings writes, hold creates and modifies, and hold releases each
     have a floor between two writes, kept in a state file that every process shares. The
     floor is the larger of the gate's own value and the driver's.
  4. Daily backstop: at most WRITE_BACKSTOP_PER_DAY hold creates and modifies in any 24
     hours. Releases and settings writes are never counted, because the write that is
     refused might be the one that ends a discharge or a grid charge.
  5. Read freshness: a write is refused unless the device answered a read recently. A
     driver that enforces this itself (it declares `read_freshness_s`) is left to do so.

A refusal in steps 2 to 5 raises a `WriteNotSent`, which tells the caller that nothing went
out. The controllers' own daily caps, clamps and peak rules sit above this gate and are
unchanged by it.

The rate-limit keys and the state file name are the ones the Pomcube protocol client has
always used, so the floors carry over unchanged.
"""
from __future__ import annotations

import json
import os
import time

from solar_follower.common import ratelimit
from solar_follower.common.env import data_path
from solar_follower.common.errors import HoldLimitExceeded, StaleLinkError, WriteNotSent
from solar_follower.drivers.base import Setting

RATELIMIT_STATE_NAME = "battery_write_ratelimit.json"
BACKSTOP_STATE_NAME = "write_backstop.json"
SETTINGS_MIN_INTERVAL_S = 60
HOLD_MIN_INTERVAL_S = 30
RELEASE_MIN_INTERVAL_S = 30
KEYS = {"settings": "battery_set_config", "hold": "battery_set_timer",
        "release": "battery_delete_timer"}
GATE_INTERVALS = {"settings": SETTINGS_MIN_INTERVAL_S, "hold": HOLD_MIN_INTERVAL_S,
                  "release": RELEASE_MIN_INTERVAL_S}
GATE_MAX_HOLD_S = 3600
WRITE_BACKSTOP_PER_DAY = 1000
READ_FRESHNESS_S = 600


class SafeDevice:
    """The device as the controllers see it. The method names are the controllers' own:
    read_status, get_config, apply_config, create_slot, modify_slot and delete_slot."""

    def __init__(self, driver, allow_writes: bool = False,
                 ratelimit_state: "str | None" = None, backstop_state: "str | None" = None):
        self.driver = driver
        self.codec = driver.codec
        self.allow_writes = bool(allow_writes)
        self._rl_state = ratelimit_state
        self._bs_state = backstop_state

    # ---- reads ---------------------------------------------------------------------------
    def read_snapshot(self):
        return self.driver.read_status()

    def read_status(self):
        return self.driver.read_status().to_telemetry()

    def get_config(self):
        return self.driver.read_settings()

    # ---- the checks ----------------------------------------------------------------------
    def _rl_path(self):
        return self._rl_state or data_path(RATELIMIT_STATE_NAME)

    def _bs_path(self):
        return self._bs_state or data_path(BACKSTOP_STATE_NAME)

    def _floor(self, kind):
        drv = dict(getattr(self.driver.LIMITS, "min_interval_s", None) or {})
        interval = max(GATE_INTERVALS[kind], drv.get(kind, 0) or 0)
        ratelimit.check_and_record(KEYS[kind], interval, self._rl_path())

    def hold_ceiling_w(self) -> float:
        """The largest hold of the AC output the gate lets through: the driver's own limit."""
        return float(self.driver.LIMITS.max_hold_w)

    def _check_hold(self, start_ts, end_ts, watts):
        try:
            w, a, b = int(watts), int(start_ts), int(end_ts)
        except (TypeError, ValueError):
            raise HoldLimitExceeded(f"hold arguments are not numbers: {start_ts!r}, "
                                    f"{end_ts!r}, {watts!r}")
        if w < 1 or w > self.hold_ceiling_w():
            raise HoldLimitExceeded(f"hold of {w} W is outside 1..{self.hold_ceiling_w():.0f} W")
        longest = min(int(self.driver.LIMITS.max_hold_s), GATE_MAX_HOLD_S)
        if b <= a or b - a > longest:
            raise HoldLimitExceeded(f"hold window {a}..{b} is empty or longer than "
                                    f"{longest} s")

    def _backstop(self):
        path, now = self._bs_path(), time.time()
        try:
            with open(path) as f:
                stamps = [float(x) for x in json.load(f) if now - float(x) < 86400]
        except (OSError, ValueError, TypeError):
            stamps = []
        if len(stamps) >= WRITE_BACKSTOP_PER_DAY:
            raise HoldLimitExceeded(f"{len(stamps)} hold writes in 24 h: the backstop of "
                                    f"{WRITE_BACKSTOP_PER_DAY} is reached")
        stamps.append(now)
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w") as f:
                json.dump(stamps, f)
            os.replace(tmp, path)
        except OSError as e:
            print(f"   [backstop] could not record a hold write ({type(e).__name__}: {e})",
                  flush=True)

    def _fresh(self):
        fresh = self.driver.LIMITS.read_freshness_s
        if fresh is not None and fresh <= READ_FRESHNESS_S:
            return                      # the driver refuses a stale write itself
        age = self.driver.seconds_since_good_read()
        if age is not None and age <= READ_FRESHNESS_S:
            return
        try:
            self.driver.read_status()
        except Exception as e:
            raise StaleLinkError(f"the device did not answer a read before the write "
                                 f"({type(e).__name__}: {e})")

    # ---- writes --------------------------------------------------------------------------
    def apply_config(self, cfg: dict):
        """Apply a native settings patch. Returns the device's reply."""
        if not self.allow_writes:
            print("   [WRITE GATED] would apply settings:", json.dumps(cfg))
            return None
        if not isinstance(cfg, dict) or not cfg:
            raise ValueError("a settings patch must be a non-empty dict")
        top = getattr(self.driver.LIMITS, "max_pack_discharge_w", None)
        if top is not None and Setting.PACK_MAX_DISCHARGE_W in self.codec.SUPPORTED:
            for k in self.codec.native_keys(Setting.PACK_MAX_DISCHARGE_W):
                if k in cfg and float(cfg[k]) > float(top):
                    raise HoldLimitExceeded(f"{k}={cfg[k]} is above the device's pack "
                                            f"discharge maximum {top}")
        self._floor("settings")
        self._fresh()
        return self.driver.write_settings(cfg)

    def create_slot(self, start_ts, end_ts, watts):
        """Hold the AC output at `watts` (positive) from start_ts to end_ts.
        Returns HoldResult(verified, hold_id), which unpacks as (ok, id)."""
        from solar_follower.drivers.base import HoldResult
        if not self.allow_writes:
            print(f"   [WRITE GATED] would create slot {watts} W")
            return HoldResult(False, None)
        self._check_hold(start_ts, end_ts, watts)
        self._floor("hold")
        self._backstop()
        self._fresh()
        return self.driver.create_hold(int(start_ts), int(end_ts), int(watts))

    def modify_slot(self, timer_id, start_ts, end_ts, watts):
        if not self.allow_writes:
            print(f"   [WRITE GATED] would modify slot {timer_id} -> {watts} W")
            return False
        self._check_hold(start_ts, end_ts, watts)
        self._floor("hold")
        self._backstop()
        self._fresh()
        return self.driver.modify_hold(str(timer_id), int(start_ts), int(end_ts), int(watts))

    def delete_slot(self, timer_id):
        if not self.allow_writes:
            print(f"   [WRITE GATED] would delete slot {timer_id}")
            return False
        self._floor("release")
        self._fresh()
        return self.driver.release_hold(str(timer_id))


def policy_conflicts(driver_cls, pol) -> list:
    """Sentences naming every way the policy asks for more than the driver allows."""
    out = []
    top = getattr(driver_cls.LIMITS, "max_pack_discharge_w", None)
    # The shipped value is written only by the limiter's release, so it matters only when
    # the limiter is configured (pack_max_discharge_w set).
    if top is None or pol is None or not getattr(pol, "pack_max_discharge_w", None):
        return out
    for key in ("pack_max_discharge_w", "pack_shipped_max_discharge_w"):
        v = getattr(pol, key, None)
        if v and float(v) > float(top):
            out.append(f"the policy's {key} is {float(v):.0f} W, above the {top} W that the "
                       f"{driver_cls.NAME} driver accepts for the pack discharge limit")
    return out


def open_device(name: "str | None" = None, env=None, allow_writes: bool = False,
                policy=None, **driver_kwargs) -> SafeDevice:
    """Build the selected driver behind the safety gate. `env` defaults to load_env().

    With `policy`, the program refuses to start when the policy asks for a pack discharge
    limit the driver cannot accept: otherwise the limiter's release could never be sent."""
    from solar_follower import drivers
    from solar_follower.common.env import load_env
    if env is None:
        env = load_env()
    name = name or drivers.selected_name(env)
    problems = policy_conflicts(drivers.driver_class(name), policy)
    if problems:
        raise SystemExit("refusing to start: " + "; ".join(problems)
                         + ". Correct the policy file.")
    drv = drivers.load_driver(name, env, **driver_kwargs)
    return SafeDevice(drv, allow_writes=allow_writes)


__all__ = ["SafeDevice", "open_device", "WriteNotSent"]


def open_simulator(soc_pct: float = 98.0) -> SafeDevice:
    """A simulated battery (the fake driver) behind the gate, for previews and tests.

    Writes are allowed and go to the simulation only. The gate's rate-limit and backstop
    state live in a temporary folder, so a simulation never spends the real device's
    write floors."""
    import atexit, shutil, tempfile
    from solar_follower.drivers.fake import FakeDriver
    d = tempfile.mkdtemp(prefix="solar-follower-sim-")
    atexit.register(shutil.rmtree, d, True)
    return SafeDevice(FakeDriver({}, soc_pct=soc_pct), allow_writes=True,
                      ratelimit_state=os.path.join(d, RATELIMIT_STATE_NAME),
                      backstop_state=os.path.join(d, BACKSTOP_STATE_NAME))
