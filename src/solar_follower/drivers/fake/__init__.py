"""A simulated battery that lives in memory.

The fake driver is used by the tests, by the conformance suite as its reference, and as a
worked example for anyone writing a driver. It controls nothing. Its native vocabulary is
the neutral one, so it uses the identity codec from `drivers.base`.

Every number here is invented: a 10 kWh pack, 5 kW of charge and discharge power, a house
that draws 500 W and no sun unless the caller supplies a PV curve.

Fault knobs let a test make the next write lose its acknowledgement, vanish, or be refused,
take the device offline, or make a hold modification read back with its old window.
"""
from __future__ import annotations

import time as _time

from solar_follower.drivers.base import (
    Capability, DeviceDriver, DeviceUnavailable, HoldResult, Limits, NoAckError,
    SettingsCodec, Setting, StatusSnapshot, WorkMode, WriteRefused)

ALL_CAPABILITIES = frozenset({
    Capability.READ_STATUS, Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS,
    Capability.GRID_CHARGE, Capability.AC_OUTPUT_HOLD, Capability.WORK_MODE,
    Capability.PACK_DISCHARGE_LIMIT, Capability.MANUAL_FILL_FLAG})


class FakeCodec(SettingsCodec):
    SUPPORTED = frozenset(set(Setting) - {Setting.DEVICE_UTC_OFFSET_H,
                                          Setting.DEVICE_ZONE_NAME})


class FakeDriver(DeviceDriver):
    NAME = "fake"
    CAPABILITIES = ALL_CAPABILITIES
    HOLD_INCLUDES_PV = True
    LIMITS = Limits(max_hold_w=5000, max_hold_s=3600, max_pack_discharge_w=5000,
                    min_interval_s={"settings": 0, "hold": 0, "release": 0})
    ENV_PREFIX = "FAKE_"
    ENV_KEYS = {}
    codec = FakeCodec()
    SIMULATED = True

    def __init__(self, env=None, capacity_kwh=10.0, soc_pct=50.0, clock=None,
                 pv_w=None, load_w=None, max_power_w=5000.0):
        super().__init__(env or {})
        self.capacity_kwh = float(capacity_kwh)
        self.soc_pct = float(soc_pct)
        self.clock = clock or _time.time
        self.pv_w = pv_w or (lambda ts: 0.0)
        self.load_w = load_w or (lambda ts: 500.0)
        self.max_power_w = float(max_power_w)
        self.settings = {
            Setting.GRID_CHARGE_ENABLED.value: 0,
            Setting.GRID_CHARGE_START_BELOW_PCT.value: 15.0,
            Setting.GRID_CHARGE_STOP_AT_PCT.value: 18.0,
            Setting.AC_CHARGE_STOP_PCT.value: 30.0,
            Setting.LOAD_DISCHARGE_START_PCT.value: 100.0,
            Setting.DISCHARGE_FLOOR_PCT.value: 30.0,
            Setting.LOW_ALARM_PCT.value: 20.0,
            Setting.MANUAL_FILL_FLAG.value: 0,
            Setting.WORK_MODE.value: WorkMode.SELF_CONSUMPTION.value,
            Setting.PACK_MAX_DISCHARGE_W.value: 5000,
            Setting.PACK_MAX_CHARGE_W.value: 5000,
        }
        self.holds = {}
        self.calls = []
        self._offline = False
        self._drop_ack = 0
        self._lose_write = 0
        self._refuse_write = 0
        self._stale_window = False
        self._last_good_read = None
        self._next_id = 1

    # ---- fault knobs ---------------------------------------------------------------------
    def offline(self, on=True):
        self._offline = bool(on)

    def drop_next_ack(self, n=1):
        self._drop_ack += n

    def lose_next_write(self, n=1):
        self._lose_write += n

    def refuse_next_write(self, n=1):
        self._refuse_write += n

    def echo_stale_window(self, on=True):
        self._stale_window = bool(on)

    # ---- the simulated physics -----------------------------------------------------------
    def _active_hold(self, ts):
        for h in self.holds.values():
            if h["start_ts"] <= ts < h["end_ts"]:
                return h
        return None

    def _expire(self, ts):
        for hid in [k for k, h in self.holds.items() if h["end_ts"] <= ts]:
            del self.holds[hid]

    def power_now(self, ts=None):
        """(battery_w, pv_w, load_w, grid_w) with battery_w + = discharging."""
        ts = self.clock() if ts is None else ts
        pv, load = float(self.pv_w(ts)), float(self.load_w(ts))
        hold = self._active_hold(ts)
        floor = float(self.settings[Setting.DISCHARGE_FLOOR_PCT.value])
        if hold is not None:
            batt = hold["watts"] - pv          # the AC output is held; PV counts towards it
        elif self.settings[Setting.GRID_CHARGE_ENABLED.value] and \
                self.soc_pct < float(self.settings[Setting.GRID_CHARGE_STOP_AT_PCT.value]):
            batt = -self.max_power_w
        else:
            batt = load - pv
            if batt > 0 and self.soc_pct <= floor:
                batt = 0.0
        batt = max(-self.max_power_w, min(self.max_power_w, batt))
        if batt > 0 and self.soc_pct <= 0.0:
            batt = 0.0
        if batt < 0 and self.soc_pct >= 100.0:
            batt = 0.0
        grid = load - pv - batt
        return batt, pv, load, grid

    def step(self, seconds):
        """Advance the pack by `seconds` at the current power. The caller moves the clock."""
        batt = self.power_now()[0]
        self.soc_pct -= batt * seconds / 3600.0 / (self.capacity_kwh * 1000.0) * 100.0
        self.soc_pct = max(0.0, min(100.0, self.soc_pct))

    # ---- reads ---------------------------------------------------------------------------
    def read_status(self):
        self.calls.append(("read_status",))
        if self._offline:
            raise DeviceUnavailable("fake device is offline")
        ts = self.clock()
        self._expire(ts)
        batt, pv, load, grid = self.power_now(ts)
        self._last_good_read = ts
        return StatusSnapshot(ts=ts, soc_pct=round(self.soc_pct, 3), battery_w=batt, pv_w=pv,
                              grid_w=grid, load_w=load, grid_v=230.0, grid_present=True,
                              raw={"soc_pct": round(self.soc_pct, 3), "battery_w": batt})

    def read_settings(self):
        self.calls.append(("read_settings",))
        if self._offline:
            raise DeviceUnavailable("fake device is offline")
        self._last_good_read = self.clock()
        return dict(self.settings)

    def read_holds(self):
        self.calls.append(("read_holds",))
        if self._offline:
            return None
        self._expire(self.clock())
        return {k: dict(v) for k, v in self.holds.items()}

    def read_info(self):
        return {"driver": self.NAME, "capacity_kwh": self.capacity_kwh}

    def seconds_since_good_read(self):
        if self._last_good_read is None:
            return None
        return self.clock() - self._last_good_read

    # ---- writes --------------------------------------------------------------------------
    def _write_outcome(self):
        """'lost', 'refused', 'noack' or 'ok' for the next write, spending one fault."""
        if self._offline or self._lose_write:
            self._lose_write = max(0, self._lose_write - 1)
            return "lost"
        if self._refuse_write:
            self._refuse_write -= 1
            return "refused"
        if self._drop_ack:
            self._drop_ack -= 1
            return "noack"
        return "ok"

    def write_settings(self, native_patch):
        if not native_patch:
            raise ValueError("an empty settings patch")
        self.calls.append(("write_settings", dict(native_patch)))
        outcome = self._write_outcome()
        if outcome == "refused":
            raise WriteRefused("fake device refused the settings write")
        if outcome != "lost":
            self.settings.update(native_patch)
        if outcome in ("lost", "noack"):
            raise NoAckError("fake device: no acknowledgement")
        return {"ok": True}

    def create_hold(self, start_ts, end_ts, watts):
        self.calls.append(("create_hold", int(start_ts), int(end_ts), int(watts)))
        hid = str(self._next_id)
        self._next_id += 1
        outcome = self._write_outcome()
        if outcome in ("ok", "noack"):
            self.holds[hid] = {"start_ts": int(start_ts), "end_ts": int(end_ts),
                               "watts": int(watts)}
        listed = self.read_holds()
        return HoldResult(listed is not None and hid in listed, hid)

    def modify_hold(self, hold_id, start_ts, end_ts, watts):
        self.calls.append(("modify_hold", str(hold_id), int(start_ts), int(end_ts), int(watts)))
        outcome = self._write_outcome()
        h = self.holds.get(str(hold_id))
        if h is not None and outcome in ("ok", "noack"):
            h["watts"] = int(watts)
            if not self._stale_window:
                h["start_ts"], h["end_ts"] = int(start_ts), int(end_ts)
        listed = self.read_holds() or {}
        got = listed.get(str(hold_id))
        return bool(got) and got["watts"] == int(watts) and got["start_ts"] == int(start_ts) \
            and got["end_ts"] == int(end_ts)

    def release_hold(self, hold_id):
        self.calls.append(("release_hold", str(hold_id)))
        outcome = self._write_outcome()
        if outcome in ("ok", "noack"):
            self.holds.pop(str(hold_id), None)
        listed = self.read_holds()
        return listed is not None and str(hold_id) not in listed
