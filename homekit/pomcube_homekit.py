#!/usr/bin/env python3
"""
Apple HomeKit bridge for the Pomcube battery — NO iOS app, NO Apple Developer account.

Runs a local HAP server (HAP-python) that appears in the stock Apple **Home** app after
you pair it with the printed setup code. Everything is on the LAN: the bridge reads the
unit over local UDP and no vendor cloud is involved.

Accessories:
  * "Pomcube Battery"       — SoC % gas-gauge + charging indicator (native Battery tile)
  * "PV Input"              — PV as % of max (Humidity-type % tile)
  * "Grid Voltage"          — grid line voltage (number); shows a fault/alert when OUT of
                              the [min,max] range (red-ish), normal otherwise
  * "Grid Voltage OK"       — contact sensor: Closed=OK (green), Open=out-of-range (red)
  * "Grid Current"          — total grid current A (reported field, else power / voltage)
  * "Battery Voltage" / "Battery Current" — pack V / A (shown under SoC on the app)
  * "Runtime (instant)" / "Runtime (60-min avg)" — est. hours to reserve floor at draw
  * "Battery Fill Now" / "Battery Fill Off-Peak" — arm the one-shot FILL override
  * "Peak Discharge Floor"   — a dimmer (Brightness 0-100%) that live-sets how deep the
                              battery drains before grid during peak (peak_target_floor_pct);
                              Off reverts to the policy value. Engine clamps to reserve/safety.

Numeric tiles (voltage/current/runtime) ride a Light-sensor characteristic — stock Home
shows the number (labeled "lux", which it does NOT unit-convert, unlike temperature) — and
also carry a correctly-labeled custom characteristic for the free Eve app. Red/green for
grid voltage is done two ways: an on-tile StatusFault on "Grid Voltage", and a dedicated
"Grid Voltage OK" contact sensor for a clear binary state. No coloration on power/current.

FILL switches write the shared state file (state/bridge_state.json); the policy loop
(`python3 -m solar_follower.adaptive.controller`) reads it and drives the battery. Run both together.

Setup on the Pi:
    python3 -m pip install -r homekit/requirements.txt
    cp config/telemetry.example.json config/telemetry.json
    python3 -m solar_follower.drivers.pomcube.protocol status                   # confirm the real field names
    python3 homekit/pomcube_homekit.py --config config/policy.json --telemetry config/telemetry.json
Offline wiring smoke test (needs pyhap): python3 homekit/pomcube_homekit.py --sim --dry
"""
import os, sys, time, argparse, signal, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

from solar_follower.adaptive.policy import load_state, save_state, load_policy, DEFAULT_STATE  # noqa: E402
from solar_follower.common import telemetry as T  # noqa: E402

IDLE_SENTINEL_H = 99.9   # runtime tile value meaning "not currently depleting"

# Python 3.14 removed asyncio.SafeChildWatcher / set_child_watcher, which HAP-python
# <=5.0.0 still calls in AccessoryDriver.start() to reap subprocesses. We start none, so
# a no-op stand-in is safe. Harmless on older Python where the real ones exist.
import asyncio as _asyncio
if not hasattr(_asyncio, "SafeChildWatcher"):
    class _NoopChildWatcher:
        def attach_loop(self, loop): pass
        def close(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    _asyncio.SafeChildWatcher = _NoopChildWatcher
if not hasattr(_asyncio, "set_child_watcher"):
    _asyncio.set_child_watcher = lambda *_a, **_k: None

try:
    from pyhap.accessory import Accessory, Bridge
    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.const import (CATEGORY_SWITCH, CATEGORY_SENSOR, CATEGORY_LIGHTBULB,
                             CATEGORY_FAUCET)
    _HAVE_PYHAP = True
except Exception:
    _HAVE_PYHAP = False


# ------------------------------------------------------------------ data sources
_LC = None


def local_status():
    """The unit's latest local status reply (a dict). One LocalControl is kept for the life
    of the process so that it remembers the unit's address between reads."""
    global _LC
    if _LC is None:
        from solar_follower.common.env import load_env
        from solar_follower.drivers.pomcube.protocol import LocalControl
        _LC = LocalControl(load_env())
    st = _LC.read_status()
    if not st:
        raise RuntimeError("no reply from the unit")
    return st


def sim_status():
    # Raw device-unit sample shaped like the status tree (see --read-status): SoC x10,
    # volts/current x100, power in W. Negative Bms.Power = discharging (positive = charging,
    # as read from the unit). Config config/telemetry.json applies the *_scale factors.
    return {
        "Bms": {"Soc": 650, "Power": -3000, "TotalVolt": 41000, "TotalCurr": -730},
        "Inverter": {"TotalGridVolt": 23000, "TotalGridCurr": 2000, "GridFreq": 5000},
        "Grid": {"P": 4800},
        "Solar": {"P": 1500},
    }


# ------------------------------------------------------------------ FILL control
def arm_fill(state_path, mode, target):
    st = load_state(state_path)
    st.fill_active, st.fill_mode, st.fill_target_pct = True, mode, target
    save_state(state_path, st)

def clear_fill(state_path):
    st = load_state(state_path)
    st.fill_active = False
    save_state(state_path, st)

def fill_active_for(state_path, mode):
    st = load_state(state_path)
    return st.fill_active and st.fill_mode == mode


# ------------------------------------------------------------------ peak floor slider
def set_peak_floor(state_path, pct):
    """Write the live peak-discharge-floor override (None clears it -> use policy value)."""
    st = load_state(state_path)
    st.peak_floor_override_pct = None if pct is None else float(pct)
    save_state(state_path, st)

def get_peak_floor(state_path):
    """Current override, or None when unset (policy default in effect)."""
    return load_state(state_path).peak_floor_override_pct


def display_num(v, sentinel=None):
    if v is None:
        v = sentinel
    return None if v is None else max(0.0001, float(v))


class TelemetryHub:
    """Fetch telemetry once per cycle, sample the estimator once, cache a snapshot
    every accessory renders from."""
    def __init__(self, status_source, tmap, capacity_kwh, floor_pct):
        self.status_source = status_source
        self.tmap = tmap
        self.capacity_kwh = capacity_kwh
        self.floor_pct = floor_pct
        self.est = T.RuntimeEstimator(3600)
        self.latest = {}

    def refresh(self):
        self.latest = T.snapshot(self.status_source(), self.tmap,
                                 self.capacity_kwh, self.floor_pct, self.est, time.time())
        return self.latest


if _HAVE_PYHAP:
    def _add_eve_char(service, name, unit):
        """Best-effort custom read-only numeric characteristic for the Eve app."""
        try:
            from pyhap.characteristic import (
                Characteristic, HAP_FORMAT_FLOAT, HAP_PERMISSION_READ, HAP_PERMISSION_NOTIFY)
            props = {"Format": HAP_FORMAT_FLOAT,
                     "Permissions": [HAP_PERMISSION_READ, HAP_PERMISSION_NOTIFY],
                     "minValue": 0.0, "maxValue": 100000.0, "minStep": 0.1, "unit": unit}
            char = Characteristic(display_name=name,
                                  type_id=uuid.uuid5(uuid.NAMESPACE_URL, "pomcube/" + name),
                                  properties=props)
            service.add_characteristic(char)
            char.set_value(0.0)
            return char
        except Exception as e:                      # pragma: no cover
            print(f"[warn] Eve char '{name}' not added: {e}", file=sys.stderr)
            return None

    class PomBattery(Accessory):
        category = CATEGORY_SENSOR

        def __init__(self, driver, hub):
            super().__init__(driver, "Pomcube Battery")
            self._hub = hub
            serv = self.add_preload_service(
                "BatteryService", chars=["BatteryLevel", "ChargingState", "StatusLowBattery"])
            self._level = serv.configure_char("BatteryLevel", value=0)
            self._charging = serv.configure_char("ChargingState", value=0)
            self._low = serv.configure_char("StatusLowBattery", value=0)

        @Accessory.run_at_interval(30)
        async def run(self):
            r = await self.driver.async_add_job(self._hub.refresh)   # THE single refresh
            soc = r.get("soc_pct", 0)
            self._level.set_value(max(0, min(100, int(round(soc)))))
            self._charging.set_value(1 if r.get("charging") else 0)
            self._low.set_value(1 if soc < 20 else 0)

    class PercentSensor(Accessory):
        """Humidity-type % tile (semantically correct for '% of max')."""
        category = CATEGORY_SENSOR

        def __init__(self, driver, name, hub, key):
            super().__init__(driver, name)
            self._hub, self._key = hub, key
            serv = self.add_preload_service("HumiditySensor")
            self._pct = serv.configure_char("CurrentRelativeHumidity", value=0)

        @Accessory.run_at_interval(30)
        async def run(self):
            v = self._hub.latest.get(self._key)
            if v is not None:
                self._pct.set_value(max(0, min(100, int(round(v)))))

    class NumberSensor(Accessory):
        """Light-sensor tile carrying a raw number (V/A/hours) + optional Eve char and
        an optional StatusFault (on-tile alert) driven by a boolean key in the snapshot."""
        category = CATEGORY_SENSOR

        def __init__(self, driver, name, hub, key, eve_unit=None, sentinel=None, fault_key=None):
            super().__init__(driver, name)
            self._hub, self._key, self._sentinel, self._fault_key = hub, key, sentinel, fault_key
            chars = ["StatusFault"] if fault_key else None
            serv = self.add_preload_service("LightSensor", chars=chars)
            self._lux = serv.configure_char("CurrentAmbientLightLevel", value=0.0001)
            self._fault = serv.configure_char("StatusFault", value=0) if fault_key else None
            self._eve = _add_eve_char(serv, name, eve_unit) if eve_unit else None

        @Accessory.run_at_interval(30)
        async def run(self):
            show = display_num(self._hub.latest.get(self._key), self._sentinel)
            if show is not None:
                self._lux.set_value(show)
                if self._eve is not None:
                    self._eve.set_value(show)
            if self._fault is not None:
                self._fault.set_value(1 if self._hub.latest.get(self._fault_key) else 0)

    class OkSensor(Accessory):
        """Contact sensor for a clear red/green state: Closed(0)=OK, Open(1)=alert."""
        category = CATEGORY_SENSOR

        def __init__(self, driver, name, hub, ok_key):
            super().__init__(driver, name)
            self._hub, self._ok_key = hub, ok_key
            serv = self.add_preload_service("ContactSensor")
            self._c = serv.configure_char("ContactSensorState", value=0)

        @Accessory.run_at_interval(30)
        async def run(self):
            ok = self._hub.latest.get(self._ok_key)
            self._c.set_value(1 if ok is False else 0)   # unknown/OK -> 0 (no false alarm)

    class FillSwitch(Accessory):
        category = CATEGORY_SWITCH

        def __init__(self, driver, name, mode, state_path, target):
            super().__init__(driver, name)
            self._mode, self._state_path, self._target = mode, state_path, target
            serv = self.add_preload_service("Switch")
            self._on = serv.configure_char("On", value=False, setter_callback=self._set)

        def _set(self, value):
            arm_fill(self._state_path, self._mode, self._target) if value \
                else clear_fill(self._state_path)

        @Accessory.run_at_interval(15)
        async def run(self):
            active = fill_active_for(self._state_path, self._mode)
            if bool(self._on.get_value()) != active:
                self._on.set_value(active)

    class PeakFloorDimmer(Accessory):
        """A Lightbulb whose Brightness (0-100%) is the peak discharge floor: 'how deep to
        drain the battery before falling back to grid during peak'. On + Brightness B sets
        the live override to B%; Off clears it (revert to the policy's peak_target_floor_pct).
        The policy engine still clamps the effective floor to reserve/safety."""
        category = CATEGORY_LIGHTBULB

        def __init__(self, driver, state_path, policy_default):
            super().__init__(driver, "Peak Discharge Floor")
            self._state_path = state_path
            self._policy_default = float(policy_default)
            serv = self.add_preload_service("Lightbulb", chars=["Brightness"])
            self._on = serv.configure_char("On", value=False, setter_callback=self._set_on)
            self._bri = serv.configure_char(
                "Brightness", value=int(round(self._policy_default)),
                setter_callback=self._set_bri)

        def _set_on(self, value):
            # Off -> hand control back to the policy default; On -> apply current brightness.
            set_peak_floor(self._state_path,
                           float(self._bri.get_value()) if value else None)

        def _set_bri(self, value):
            # Dragging brightness both turns the bulb on and sets the override.
            set_peak_floor(self._state_path, float(value))

        @Accessory.run_at_interval(15)
        async def run(self):
            ov = get_peak_floor(self._state_path)
            on = ov is not None
            if bool(self._on.get_value()) != on:
                self._on.set_value(on)
            # Reflect the active value: override when set, else the policy default.
            shown = int(round(ov if on else self._policy_default))
            if int(self._bri.get_value()) != shown:
                self._bri.set_value(max(0, min(100, shown)))


    class RuntimeValve(Accessory):
        """Battery runtime shown as a Valve — HomeKit's only native COUNTDOWN widget.
        RemainingDuration = estimated time to the reserve floor at the current draw.
        NOTE: Apple Home tends to cap the countdown *display* near 1 hour, so multi-hour
        runtimes may peg there; the value is still exposed correctly for other clients."""
        category = CATEGORY_FAUCET

        def __init__(self, driver, name, hub, key):
            super().__init__(driver, name)
            self._hub, self._key = hub, key
            serv = self.add_preload_service("Valve", chars=["RemainingDuration", "SetDuration"])
            self._active = serv.configure_char("Active", value=0)
            self._inuse = serv.configure_char("InUse", value=0)
            serv.configure_char("ValveType", value=0)                      # generic valve
            self._remain = serv.configure_char("RemainingDuration", value=0,
                                               properties={"maxValue": 86400})
            # SetDuration is user-writable in HAP; we drive it from telemetry, so ignore input.
            self._setdur = serv.configure_char("SetDuration", value=0,
                                               properties={"maxValue": 86400},
                                               setter_callback=lambda v: None)

        @Accessory.run_at_interval(30)
        async def run(self):
            hours = self._hub.latest.get(self._key)
            if hours and hours > 0:
                secs = int(min(86400, max(0, hours * 3600)))
                self._active.set_value(1)
                self._inuse.set_value(1)
                self._remain.set_value(secs)
                self._setdur.set_value(secs)
            else:                                                          # charging/idle
                self._active.set_value(0)
                self._inuse.set_value(0)
                self._remain.set_value(0)


def build_bridge(driver, hub, state_path, target, peak_floor_default, full=False):
    b = Bridge(driver, "Pomcube Bridge")
    # Slim, Apple-Home-native default: the four essentials.
    b.add_accessory(PomBattery(driver, hub))                             # Battery %
    b.add_accessory(FillSwitch(driver, "Battery Fill Now", "now", state_path, target))
    b.add_accessory(FillSwitch(driver, "Battery Fill Off-Peak", "offpeak", state_path, target))
    b.add_accessory(RuntimeValve(driver, "Battery Time Remaining", hub, "runtime_h_60min"))
    if full:                                                             # everything else
        b.add_accessory(PercentSensor(driver, "PV Input", hub, "pv_pct"))
        b.add_accessory(NumberSensor(driver, "Grid Voltage", hub, "grid_voltage",
                                     eve_unit="V", fault_key="grid_v_fault"))
        b.add_accessory(OkSensor(driver, "Grid Voltage OK", hub, "grid_v_ok"))
        b.add_accessory(NumberSensor(driver, "Grid Current", hub, "grid_current_a", eve_unit="A"))
        b.add_accessory(NumberSensor(driver, "Battery Voltage", hub, "batt_v", eve_unit="V"))
        b.add_accessory(NumberSensor(driver, "Battery Current", hub, "batt_a", eve_unit="A"))
        b.add_accessory(NumberSensor(driver, "Runtime (instant)", hub, "runtime_h_instant",
                                     eve_unit="hours", sentinel=IDLE_SENTINEL_H))
        b.add_accessory(PeakFloorDimmer(driver, state_path, peak_floor_default))
    return b


def main():
    ap = argparse.ArgumentParser(description="Pomcube HomeKit bridge (HAP-python)")
    ap.add_argument("--sim", action="store_true", help="use a fake telemetry source (no unit needed)")
    ap.add_argument("--config", default=None, help="policy JSON (for capacity + runtime floor)")
    ap.add_argument("--telemetry", default=None, help="telemetry field-map JSON")
    ap.add_argument("--state", default=DEFAULT_STATE, help="shared state file the policy loop reads")
    ap.add_argument("--target", type=float, default=None, help="FILL target %% (default: policy full_target_pct)")
    ap.add_argument("--port", type=int, default=51826)
    ap.add_argument("--persist", default=os.path.join(HERE, "homekit.state"))
    ap.add_argument("--dry", action="store_true", help="build accessories and exit (wiring smoke test)")
    ap.add_argument("--full", action="store_true",
                    help="expose ALL tiles (grid/PV/battery V-A, peak-floor dimmer). Default is the "
                         "slim set: Battery %%, Fill Now, Fill Off-Peak, Time Remaining.")
    args = ap.parse_args()
    from solar_follower.drivers import require_pomcube
    require_pomcube("The HomeKit bridge")

    pol = load_policy(args.config)
    tmap = T.load_telemetry_map(args.telemetry)
    target = args.target if args.target is not None else pol.full_target_pct
    floor = max(pol.reserve_floor_pct, pol.safety_soc_pct)   # runtime "empty" = reserve floor
    hub = TelemetryHub(sim_status if args.sim else local_status,
                       tmap, pol.battery_capacity_kwh, floor)

    if not _HAVE_PYHAP:
        print("HAP-python is not installed. On the Pi:\n"
              "    python3 -m pip install -r homekit/requirements.txt\n"
              "then re-run. (Compute layer + accessory wiring are defined and tested.)", file=sys.stderr)
        return 1

    driver = AccessoryDriver(port=args.port, persist_file=args.persist)
    driver.add_accessory(accessory=build_bridge(driver, hub, args.state, target,
                                                pol.peak_target_floor_pct, full=args.full))
    if args.dry:
        hub.refresh()
        print("[ok] accessories built. snapshot:", hub.latest)
        return 0
    signal.signal(signal.SIGTERM, driver.signal_handler)
    signal.signal(signal.SIGINT, driver.signal_handler)
    print("Starting HomeKit bridge — pair it in the Home app with the code/QR below.")
    driver.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
