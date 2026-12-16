"""The Pomcube driver: a Pomcube home battery over its local UDP protocol.

The protocol itself is in `protocol.py` (class LocalControl), the field translation in
`codec.py`, and the unit's clock keeper in `unitclock.py`. This class joins them behind the
driver interface in `drivers.base`.

Building the driver opens no socket. The unit's DevCode comes from POMCUBE_DEV_CODE; its
address comes from the shared address cache, POMCUBE_LOCAL_IP, or broadcast discovery.
"""
from __future__ import annotations

import time

from solar_follower.drivers.base import (
    Capability, DeviceDriver, DeviceUnavailable, HoldResult, Limits, NoAckError,
    WriteRefused)
from solar_follower.drivers.pomcube.codec import PomcubeCodec

# The unit's answer to Cmd 0x65: pack health (cycles, state of health, capacity).
INFO_CMD = 0x65
# The unit's own power limits. 12,500 W is the discharge power the unit ships with.
SHIPPED_MAX_DISCHARGE_W = 12500


class PomcubeDriver(DeviceDriver):
    NAME = "pomcube"
    CAPABILITIES = frozenset({
        Capability.READ_STATUS, Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS,
        Capability.GRID_CHARGE, Capability.AC_OUTPUT_HOLD, Capability.WORK_MODE,
        Capability.PACK_DISCHARGE_LIMIT, Capability.DEVICE_CLOCK,
        Capability.NATIVE_FIELD_RESTORE, Capability.MANUAL_FILL_FLAG, Capability.READ_INFO})
    HOLD_INCLUDES_PV = True
    # The write floors are the ones LocalControl has always applied, now enforced by the
    # safety gate with the same rate-limit keys. LocalControl itself refuses a write unless
    # the unit answered a read within 600 seconds, so the gate does not add a read of its own.
    # max_pack_discharge_w is None: nothing in this code knows the largest BMSMaxDSGPower a
    # unit accepts. 12,500 W is only the value the unit ships with, and a policy may restore
    # a different shipped value, so the gate must not refuse a value above it.
    LIMITS = Limits(max_hold_w=SHIPPED_MAX_DISCHARGE_W, max_hold_s=3600,
                    min_interval_s={"settings": 60, "hold": 30, "release": 30},
                    read_freshness_s=600, max_pack_discharge_w=None)
    ENV_PREFIX = "POMCUBE_"
    ENV_KEYS = {
        "POMCUBE_DEV_CODE": "the unit's DevCode (required; see docs/HOWTO-SETUP.md)",
        "POMCUBE_LOCAL_IP": "the unit's address (optional; it is discovered when absent)",
    }
    codec = PomcubeCodec()

    def __init__(self, env, host=None, devcode=None, lc=None):
        super().__init__(env)
        if lc is None:
            from solar_follower.drivers.pomcube.protocol import LocalControl
            lc = LocalControl(self.env, host=host, devcode=devcode)
        self.lc = lc

    def describe(self) -> str:
        return f"pomcube unit at {getattr(self.lc, 'host', None)}"

    # ---- reads ---------------------------------------------------------------------------
    def read_status(self):
        st = self.lc.read_status()
        if not st:
            raise DeviceUnavailable("local read_status: no reply from unit (is this machine "
                                    "on the unit's network?)")
        return self.codec.snapshot(st, time.time())

    def read_sample(self):
        """(columns for the logger's samples table or None, the raw frame, read attempts).

        A read that fails is reported as None, never as an exception, so one bad exchange
        becomes a missed sample rather than a crash."""
        st = None
        try:
            st = self.lc.read_status()
        except Exception as e:
            print(f"[{int(time.time())}] read_status error: {e}", flush=True)
        tries = getattr(self.lc, "last_attempts", None)
        if not st:
            return None, None, tries
        return self.codec.sample_columns(st), st, tries

    def read_settings(self):
        cfg = self.lc.read_config()
        if not cfg:
            raise DeviceUnavailable("local get_config: no reply from unit")
        return cfg

    def read_info(self):
        """The unit's pack-health reply, or None when there is no usable one."""
        info = self.lc.call(INFO_CMD, attempts=3,
                            timeout=getattr(self.lc, "READ_TIMEOUT_S", 2.5),
                            retry_wait_s=getattr(self.lc, "READ_RETRY_WAIT_S", 0.4))
        if not isinstance(info, dict) or not isinstance(info.get("Bms"), dict):
            return None
        return info

    def read_holds(self):
        slots = self.lc.read_timers()
        if slots is None:
            return None
        out = {}
        for tid, s in slots.items():
            try:
                out[str(tid)] = {"start_ts": int(float(s.get("StartTime"))),
                                 "end_ts": int(float(s.get("EndTime"))),
                                 "watts": abs(int(float(s.get("Power"))))}
            except (TypeError, ValueError):
                out[str(tid)] = {"start_ts": None, "end_ts": None, "watts": None}
        return out

    def seconds_since_good_read(self):
        last = getattr(self.lc, "_last_ok_read", 0.0)
        return None if not last else time.time() - last

    # ---- writes --------------------------------------------------------------------------
    def write_settings(self, native_patch):
        # ratelimit_state=None: the safety gate has already applied the 60 s floor under the
        # same key, so it is not charged twice.
        ok, reply = self.lc.set_config(native_patch, ratelimit_state=None)
        if ok:
            return reply
        # No reply at all is a lost acknowledgement: the unit never spoke, so it never
        # refused anything, and the patch may well have been applied. A reply that came back
        # without Ret == 0 is a refusal.
        if reply is None:
            import json
            raise NoAckError(f"no ack from the unit for setDeviceConfig "
                             f"{json.dumps(native_patch)} -- link drop; the write may or "
                             f"may not have been applied, next tick re-asserts it")
        raise WriteRefused(f"local setDeviceConfig rejected: {reply}")

    def create_hold(self, start_ts, end_ts, watts):
        """The unit wants the power negative for a discharge slot."""
        ok, tid = self.lc.create_timer(int(start_ts), int(end_ts), -abs(int(watts)),
                                       ratelimit_state=None)
        return HoldResult(ok, tid)

    def modify_hold(self, hold_id, start_ts, end_ts, watts):
        return self.lc.modify_timer(str(hold_id), int(start_ts), int(end_ts),
                                    -abs(int(watts)), ratelimit_state=None)

    def release_hold(self, hold_id):
        return self.lc.delete_timer(str(hold_id), ratelimit_state=None)
