#!/usr/bin/env python3
"""
Tuya EV charger LOCAL client (many OEM chargers are Tuya units that use the Smart Life app).

Talks to the charger on the LAN over the Tuya local protocol via tinytuya -- no cloud.
Identity lives in .env (the local key is the one real secret; fetch it once with
tools/tuya_localkey_qr.py):

    EV_TUYA_IP=192.0.2.40
    EV_TUYA_ID=<gwId from the UDP 6667 discovery broadcast>
    EV_TUYA_VERSION=3.4
    EV_TUYA_KEY=<16-char local key>

The data-point (DP) map is config/ev.json -> "charger". It defaults to the common Tuya
AC-charger layout seen on several OEM units; the first thing to do once the key is in
place is `python3 -m solar_follower.ev.controller --dump` and correct the map + scales against
what this unit actually reports. Everything above this file only sees ChargerStatus.
"""
from __future__ import annotations
import json, os, time
from dataclasses import dataclass, field, asdict

from solar_follower.common.env import load_env, repo_root

# Default DP map = Tuya's STANDARD EV-charger category `qccdz`, as seen in the status
# frame of one charger of this category (example values):
#   {"1": 123456, "3": "charger_wait", "4": 32, "5": 0, "10": 0, "13": "controlpi_9v",
#    "15": 0, "18": false, "22": "1700000000", "23": "HW V1.0.0,SW V1.0.0", "24": 35}
# Names on the left are OURS and stable; the numbers are the unit's.
DEFAULT_DPS = {
    "total_kwh": 1,       # lifetime energy counter (scale below; 123456 -> 1234 kWh plausible)
    "work_state": 3,      # enum: charger_free / charger_insert / charger_wait /
                          #       charger_charging / charger_pause / charger_end / charger_fault
    "set_current": 4,     # int A, writable (charge_cur_set)  <-- the CURRENT LIMIT lever
    "session_kwh": 5,     # 0 while idle; UNCONFIRMED whether energy or minutes until a charge is logged
    "phase_a": 6,         # raw/base64 packed V(2B x0.1) A(3B x0.001) W(3B) -- only pushed while charging
    "fault": 10,          # bitmap
    "pilot": 13,          # J1772 control-pilot: controlpi_12v = no car, 9v = plugged, 6v = charging
    "work_mode": 14,      # enum: charge_now / charge_pct / charge_energy / charge_schedule
    "switch": 18,         # bool: charging enable  <-- the START/STOP lever
    "firmware": 23,
    "temperature": 24,    # int C
}
# raw -> real multipliers; a wrong guess is obvious in --dump
DEFAULT_SCALES = {"voltage": 1.0, "current": 1.0, "power": 1.0, "session_kwh": 0.01,
                  "total_kwh": 0.01, "temperature": 1.0}
DEFAULT_CHARGING_STATES = ["charger_charging", "charging", "300"]
DEFAULT_PLUGGED_STATES = ["charger_insert", "charger_wait", "charger_charging",
                          "charger_pause", "charger_end", "connect", "insert"]
UNPLUGGED_PILOT = ("controlpi_12v",)          # every other controlpi_* value = a car is attached


class ChargerError(Exception):
    pass


@dataclass
class ChargerConfig:
    ip: str = ""
    dev_id: str = ""
    key: str = ""
    version: str = "3.4"
    timeout_s: float = 5.0
    dps: dict = field(default_factory=lambda: dict(DEFAULT_DPS))
    scales: dict = field(default_factory=lambda: dict(DEFAULT_SCALES))
    charging_states: list = field(default_factory=lambda: list(DEFAULT_CHARGING_STATES))
    plugged_states: list = field(default_factory=lambda: list(DEFAULT_PLUGGED_STATES))

    @classmethod
    def from_dict(cls, d: dict | None, env: dict | None = None) -> "ChargerConfig":
        d = d or {}
        env = env if env is not None else load_env()
        cfg = cls(
            ip=env.get("EV_TUYA_IP", d.get("ip", "")),
            dev_id=env.get("EV_TUYA_ID", d.get("dev_id", "")),
            key=env.get("EV_TUYA_KEY", ""),
            version=str(env.get("EV_TUYA_VERSION", d.get("version", "3.4"))),
            timeout_s=float(d.get("timeout_s", 5.0)),
        )
        cfg.dps.update({k: int(v) for k, v in (d.get("dps") or {}).items()})
        cfg.scales.update({k: float(v) for k, v in (d.get("scales") or {}).items()})
        if d.get("charging_states"):
            cfg.charging_states = list(d["charging_states"])
        if d.get("plugged_states"):
            cfg.plugged_states = list(d["plugged_states"])
        return cfg

    def missing(self) -> list[str]:
        return [n for n, v in (("EV_TUYA_IP", self.ip), ("EV_TUYA_ID", self.dev_id),
                               ("EV_TUYA_KEY", self.key)) if not v]


@dataclass
class ChargerStatus:
    """Normalized charger reading. None = the DP is absent on this unit / not mapped."""
    ts: float = 0.0
    online: bool = False
    error: str | None = None
    state: str | None = None          # raw work_state string
    plugged: bool | None = None
    charging: bool | None = None
    switch_on: bool | None = None
    set_current_a: float | None = None
    current_a: float | None = None
    voltage_v: float | None = None
    power_w: float | None = None
    session_kwh: float | None = None
    temp_c: float | None = None
    fault: str | None = None
    total_kwh: float | None = None
    pilot: str | None = None
    raw: dict = field(default_factory=dict)

    def as_row(self) -> dict:
        d = asdict(self)
        d["raw"] = json.dumps(self.raw, sort_keys=True)
        return d


def _dp(dps: dict, cfg: ChargerConfig, name: str):
    n = cfg.dps.get(name)
    if n is None:
        return None
    v = dps.get(str(n))
    return dps.get(n) if v is None else v


def _num(v, scale: float):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) * scale


def _truthy_state(v, states: list) -> bool | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    return str(v).lower() in [s.lower() for s in states]


def decode_phase(v) -> tuple[float, float, float] | None:
    """Tuya packed phase DP (base64 of 8 bytes): V x0.1 (2B), A x0.001 (3B), W (3B)."""
    if not isinstance(v, str):
        return None
    try:
        import base64
        b = base64.b64decode(v)
    except Exception:
        return None
    if len(b) < 8:
        return None
    return (int.from_bytes(b[0:2], "big") * 0.1, int.from_bytes(b[2:5], "big") * 0.001,
            float(int.from_bytes(b[5:8], "big")))


def status_from_dps(dps: dict, cfg: ChargerConfig, ts: float | None = None) -> ChargerStatus:
    """Pure: raw tinytuya `dps` dict -> ChargerStatus using the configured map."""
    st = ChargerStatus(ts=ts if ts is not None else time.time(), online=True, raw=dict(dps))
    ws = _dp(dps, cfg, "work_state")
    st.state = None if ws is None else str(ws)
    st.charging = _truthy_state(ws, cfg.charging_states)
    pilot = _dp(dps, cfg, "pilot")
    st.pilot = None if pilot is None else str(pilot)
    if st.pilot is not None and st.pilot.lower().startswith("controlpi_"):
        st.plugged = st.pilot.lower() not in UNPLUGGED_PILOT
    else:
        st.plugged = _truthy_state(_dp(dps, cfg, "plugged"), cfg.plugged_states)
    if st.plugged is None and ws is not None:
        st.plugged = _truthy_state(ws, cfg.plugged_states)
    if st.charging:                                   # charging implies plugged
        st.plugged = True
    sw = _dp(dps, cfg, "switch")
    st.switch_on = sw if isinstance(sw, bool) else None
    st.set_current_a = _num(_dp(dps, cfg, "set_current"), 1.0)
    st.current_a = _num(_dp(dps, cfg, "current"), cfg.scales.get("current", 1.0))
    st.voltage_v = _num(_dp(dps, cfg, "voltage"), cfg.scales.get("voltage", 1.0))
    st.power_w = _num(_dp(dps, cfg, "power"), cfg.scales.get("power", 1.0))
    st.session_kwh = _num(_dp(dps, cfg, "session_kwh"), cfg.scales.get("session_kwh", 1.0))
    st.total_kwh = _num(_dp(dps, cfg, "total_kwh"), cfg.scales.get("total_kwh", 1.0))
    st.temp_c = _num(_dp(dps, cfg, "temperature"), cfg.scales.get("temperature", 1.0))
    ph = decode_phase(_dp(dps, cfg, "phase_a"))
    if ph is not None:                                # packed V/A/W fills whatever is missing
        v, a, w = ph
        st.voltage_v = v if st.voltage_v is None else st.voltage_v
        st.current_a = a if st.current_a is None else st.current_a
        st.power_w = w if st.power_w is None else st.power_w
    f = _dp(dps, cfg, "fault")
    st.fault = None if f in (None, 0, "", []) else str(f)
    # a charger that reports amps but no power DP: derive W so the engine still has it
    if st.power_w is None and st.current_a is not None and st.voltage_v:
        st.power_w = st.current_a * st.voltage_v
    # no live power DP at all while idle: not charging == 0 W (so the engine has a number)
    if st.power_w is None and st.charging is False:
        st.power_w = 0.0
    return st


class Charger:
    """Interface: read() / raw_dps() / set_switch() / set_current()."""
    def read(self) -> ChargerStatus: raise NotImplementedError
    def raw_dps(self) -> dict: raise NotImplementedError
    def set_switch(self, on: bool) -> None: raise NotImplementedError
    def set_current(self, amps: int) -> None: raise NotImplementedError


class TuyaCharger(Charger):
    """Real charger over tinytuya. Writes are refused unless allow_writes=True, so a
    shadow controller can never touch the unit by accident (same discipline as the
    battery's safety gate in solar_follower.safety)."""
    def __init__(self, cfg: ChargerConfig, allow_writes: bool = False):
        miss = cfg.missing()
        if miss:
            raise ChargerError("charger identity incomplete; set in .env: " + ", ".join(miss))
        self.cfg = cfg
        self.allow_writes = allow_writes
        self._dev = None

    def _device(self):
        if self._dev is None:
            import tinytuya                     # lazy: the rest of the repo stays stdlib
            d = tinytuya.Device(self.cfg.dev_id, self.cfg.ip, self.cfg.key,
                                version=float(self.cfg.version),
                                connection_timeout=self.cfg.timeout_s)
            d.set_socketTimeout(self.cfg.timeout_s)
            d.set_socketPersistent(False)
            self._dev = d
        return self._dev

    @staticmethod
    def _check(r, what: str):
        if not isinstance(r, dict):
            raise ChargerError(f"{what}: no reply")
        if r.get("Error"):
            raise ChargerError(f"{what}: {r.get('Error')} (Err {r.get('Err')})")
        return r

    def raw_dps(self) -> dict:
        r = self._check(self._device().status(), "status")
        dps = r.get("dps")
        if not isinstance(dps, dict):
            raise ChargerError(f"status: no dps in reply {r}")
        return dps

    def read(self) -> ChargerStatus:
        try:
            return status_from_dps(self.raw_dps(), self.cfg)
        except Exception as e:                  # offline / bad key / timeout -> a row, not a crash
            self._dev = None
            return ChargerStatus(ts=time.time(), online=False, error=f"{type(e).__name__}: {e}")

    def _write(self, name: str, value):
        if not self.allow_writes:
            raise ChargerError(f"writes disabled (shadow); would set {name}={value!r}")
        dp = self.cfg.dps.get(name)
        if dp is None:
            raise ChargerError(f"no DP mapped for {name}")
        self._check(self._device().set_value(dp, value), f"set {name}")

    def set_switch(self, on: bool) -> None:
        self._write("switch", bool(on))

    def set_current(self, amps: int) -> None:
        self._write("set_current", int(amps))


class SimCharger(Charger):
    """In-memory charger for tests and --sim: switch on + plugged => charging at setpoint."""
    def __init__(self, plugged=True, switch_on=True, set_current_a=32, voltage_v=240.0):
        self.plugged, self.switch_on, self.set_current_a = plugged, switch_on, set_current_a
        self.voltage_v = voltage_v
        self.session_kwh = 0.0
        self._last = time.time()
        self.writes: list = []

    def read(self) -> ChargerStatus:
        now = time.time()
        charging = bool(self.plugged and self.switch_on)
        amps = float(self.set_current_a) if charging else 0.0
        w = amps * self.voltage_v
        self.session_kwh += w * (now - self._last) / 3.6e6
        self._last = now
        return ChargerStatus(ts=now, online=True, state="charger_charging" if charging else
                             ("charger_insert" if self.plugged else "charger_free"),
                             plugged=self.plugged, charging=charging, switch_on=self.switch_on,
                             set_current_a=float(self.set_current_a), current_a=amps,
                             voltage_v=self.voltage_v, power_w=w, session_kwh=self.session_kwh,
                             temp_c=30.0, raw={"sim": True})

    def raw_dps(self) -> dict:
        return {"sim": True}

    def set_switch(self, on: bool) -> None:
        self.writes.append(("switch", bool(on))); self.switch_on = bool(on)

    def set_current(self, amps: int) -> None:
        self.writes.append(("set_current", int(amps))); self.set_current_a = int(amps)


def load_ev_config(path: str | None = None) -> dict:
    """config/ev.json (falls back to ev.example.json) -> dict with 'charger' + 'policy'."""
    if path is None:
        path = os.path.join(repo_root(), "config", "ev.json")
        if not os.path.exists(path):
            path = os.path.join(repo_root(), "config", "ev.example.json")
    with open(path) as f:
        return json.load(f)
