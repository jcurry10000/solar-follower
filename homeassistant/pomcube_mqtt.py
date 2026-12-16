#!/usr/bin/env python3
"""
Pomcube -> MQTT bridge for Home Assistant (auto-discovery).

Publishes live telemetry as HA sensors and exposes controls (peak discharge floor +
FILL) as HA number/switch entities. Controls write the SAME shared state file
(state/bridge_state.json) that the policy loop reads, so HA, HomeKit and the loop all
share one model. Telemetry is read from the unit over the LAN (plaintext UDP, no vendor
cloud) with solar_follower.drivers.pomcube.protocol.LocalControl.

HA sees everything through MQTT Discovery: on connect we publish retained <discovery>/
.../config messages, one shared retained state topic (JSON), and subscribe to the
command topics. Nothing here is HA-version-specific.

Run (usually as a systemd service on the Pi):
    python3 homeassistant/pomcube_mqtt.py --config config/policy.json \
        --telemetry config/telemetry.json --mqtt-host localhost
Offline smoke test (no broker, no unit):
    python3 homeassistant/pomcube_mqtt.py --sim --dry
"""
import os, sys, json, time, argparse, signal

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "homekit"))

from solar_follower.common import telemetry as T  # noqa: E402
from solar_follower.adaptive.policy import load_state, save_state, load_policy, DEFAULT_STATE  # noqa: E402

DISC_PREFIX = "homeassistant"      # HA's default discovery prefix
BASE = "pomcube"                   # our topic root

# ---------------------------------------------------------------- entity model
# Each sensor/binary entry drives BOTH its discovery config and its state key, so the
# two never drift. `key` is the field in the snapshot/state JSON.
SENSORS = [
    # key, name, unit, device_class, state_class, icon, precision
    ("soc_pct",           "Battery SoC",        "%",  "battery",     "measurement", None, 0),
    ("pv_pct",            "PV Input",           "%",  None,          "measurement", "mdi:solar-power", 0),
    ("grid_voltage",      "Grid Voltage",       "V",  "voltage",     "measurement", None, 1),
    ("grid_current_a",    "Grid Current",       "A",  "current",     "measurement", None, 2),
    ("batt_v",            "Battery Voltage",    "V",  "voltage",     "measurement", None, 1),
    ("batt_a",            "Battery Current",    "A",  "current",     "measurement", None, 2),
    ("battery_power_w",   "Battery Power",      "W",  "power",       "measurement", None, 0),
    ("runtime_h_instant", "Runtime (instant)",  "h",  "duration",    "measurement", "mdi:timer-sand", 2),
    ("runtime_h_60min",   "Runtime (60-min)",   "h",  "duration",    "measurement", "mdi:timer-sand", 2),
    ("available_kwh",     "Usable Energy",      "kWh","energy_storage","measurement", None, 2),
]
BINARY = [
    # key, name, device_class
    ("charging",     "Battery Charging",  "battery_charging"),
    ("grid_v_fault", "Grid Voltage Fault", "problem"),
]


def _dev(node_id):
    return {
        "identifiers": [f"pomcube_{node_id}"],
        "name": "Pomcube Battery",
        "manufacturer": "Pomcube",
        "model": "Home battery",
    }


def _avail(node_id):
    return f"{BASE}/{node_id}/availability"


def _state_topic(node_id):
    return f"{BASE}/{node_id}/state"


def _cmd_topic(node_id, obj):
    return f"{BASE}/{node_id}/{obj}/set"


def discovery_configs(node_id, policy_default):
    """Return [(component, object_id, config_dict)] for every entity we expose.
    Command entities (number/switch) carry a command_topic HA will publish to."""
    dev, avail, st = _dev(node_id), _avail(node_id), _state_topic(node_id)
    base = lambda obj, name: {
        "name": name, "unique_id": f"pomcube_{node_id}_{obj}",
        "device": dev, "availability_topic": avail,
        "state_topic": st, "value_template": "{{ value_json.%s }}" % obj,
    }
    out = []
    for key, name, unit, dclass, sclass, icon, _prec in SENSORS:
        c = base(key, name)
        if unit:   c["unit_of_measurement"] = unit
        if dclass: c["device_class"] = dclass
        if sclass: c["state_class"] = sclass
        if icon:   c["icon"] = icon
        out.append(("sensor", key, c))
    for key, name, dclass in BINARY:
        c = base(key, name)
        c.update({"device_class": dclass, "payload_on": "ON", "payload_off": "OFF"})
        out.append(("binary_sensor", key, c))
    # Number: the peak discharge floor slider.
    n = base("peak_floor", "Peak Discharge Floor")
    n.update({
        "command_topic": _cmd_topic(node_id, "peak_floor"),
        "min": 0, "max": 100, "step": 1, "mode": "slider",
        "unit_of_measurement": "%", "icon": "mdi:battery-arrow-down",
    })
    out.append(("number", "peak_floor", n))
    # Switch: is the peak-floor override active (vs. the policy default)?
    ov = base("peak_floor_override", "Peak Floor Override")
    ov.update({"command_topic": _cmd_topic(node_id, "peak_floor_override"),
               "payload_on": "ON", "payload_off": "OFF", "icon": "mdi:tune-variant"})
    out.append(("switch", "peak_floor_override", ov))
    # Switches: FILL now / off-peak.
    for obj, name in (("fill_now", "Battery Fill Now"), ("fill_offpeak", "Battery Fill Off-Peak")):
        s = base(obj, name)
        s.update({"command_topic": _cmd_topic(node_id, obj),
                  "payload_on": "ON", "payload_off": "OFF", "icon": "mdi:battery-charging"})
        out.append(("switch", obj, s))
    return out


def _onoff(b):
    return "ON" if b else "OFF"


def _round(v, prec):
    return None if v is None else round(float(v), prec)


def state_payload(snap, state, policy_default):
    """Build the single retained JSON state document HA reads for every entity."""
    prec = {k: p for (k, _n, _u, _d, _s, _i, p) in SENSORS}
    doc = {k: _round(snap.get(k), prec[k]) for k, *_ in SENSORS}
    for key, *_ in BINARY:
        doc[key] = _onoff(snap.get(key))
    ov = state.peak_floor_override_pct
    doc["peak_floor"] = round(float(ov if ov is not None else policy_default))
    doc["peak_floor_override"] = _onoff(ov is not None)
    doc["fill_now"] = _onoff(state.fill_active and state.fill_mode == "now")
    doc["fill_offpeak"] = _onoff(state.fill_active and state.fill_mode == "offpeak")
    return doc


def apply_command(state, obj, payload, policy_default, fill_target):
    """Pure: return a new BridgeState after applying an HA command. `payload` is the raw
    MQTT string. Unknown objects/payloads are ignored (state returned unchanged)."""
    from dataclasses import replace
    p = (payload or "").strip()
    if obj == "peak_floor":
        try:
            return replace(state, peak_floor_override_pct=float(p))
        except ValueError:
            return state
    if obj == "peak_floor_override":
        if p.upper() == "ON":
            # Enable using the current value, or the policy default if none set yet.
            cur = state.peak_floor_override_pct
            return replace(state, peak_floor_override_pct=float(cur if cur is not None else policy_default))
        if p.upper() == "OFF":
            return replace(state, peak_floor_override_pct=None)
        return state
    if obj in ("fill_now", "fill_offpeak"):
        mode = "now" if obj == "fill_now" else "offpeak"
        if p.upper() == "ON":
            return replace(state, fill_active=True, fill_mode=mode, fill_target_pct=float(fill_target))
        if p.upper() == "OFF":
            # Only clear if this mode is the active one (don't stomp the other switch).
            if state.fill_active and state.fill_mode == mode:
                return replace(state, fill_active=False)
        return state
    return state


# ---------------------------------------------------------------- live status source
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
    # Same raw-unit shape as the HomeKit sim (discharging).
    return {
        "Bms": {"Soc": 650, "Power": -3000, "TotalVolt": 41000, "TotalCurr": -730},
        "Inverter": {"TotalGridVolt": 23000, "TotalGridCurr": 2000, "GridFreq": 5000},
        "Grid": {"P": 4800}, "Solar": {"P": 1500},
    }


# ---------------------------------------------------------------- runtime
def main():
    ap = argparse.ArgumentParser(description="Pomcube -> MQTT (Home Assistant) bridge")
    ap.add_argument("--sim", action="store_true", help="fake telemetry (no unit needed)")
    ap.add_argument("--dry", action="store_true", help="print discovery+state and exit (no broker)")
    ap.add_argument("--config", default=None, help="policy JSON (capacity + floors)")
    ap.add_argument("--telemetry", default=None, help="telemetry field-map JSON")
    ap.add_argument("--state", default=DEFAULT_STATE, help="shared state file the loop reads")
    ap.add_argument("--mqtt-host", default="localhost")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    ap.add_argument("--mqtt-user", default=os.environ.get("MQTT_USER"))
    ap.add_argument("--mqtt-pass", default=os.environ.get("MQTT_PASS"))
    ap.add_argument("--node", default=None, help="node id used in the MQTT topics (default: 'pomcube')")
    ap.add_argument("--interval", type=float, default=30.0)
    args = ap.parse_args()
    from solar_follower.drivers import require_pomcube
    require_pomcube("The MQTT bridge")

    pol = load_policy(args.config)
    tmap = T.load_telemetry_map(args.telemetry)
    node = args.node or "pomcube"
    node = "".join(ch if ch.isalnum() else "_" for ch in node)   # topic-safe
    src = sim_status if args.sim else local_status
    floor = max(pol.reserve_floor_pct, pol.safety_soc_pct)
    est = T.RuntimeEstimator(3600)
    configs = discovery_configs(node, pol.peak_target_floor_pct)

    def build_state_doc():
        snap = T.snapshot(src(), tmap, pol.battery_capacity_kwh, floor, est, time.time())
        return state_payload(snap, load_state(args.state), pol.peak_target_floor_pct)

    if args.dry:
        print(f"# node={node}  discovery entities={len(configs)}")
        for comp, obj, cfg in configs:
            print(f"{DISC_PREFIX}/{comp}/{node}/{obj}/config -> {json.dumps(cfg)}")
        print(f"\n{_state_topic(node)} ->", json.dumps(build_state_doc(), indent=2))
        return 0

    try:
        import paho.mqtt.client as mqtt
    except Exception:
        print("paho-mqtt not installed. On the Pi:  pip install paho-mqtt", file=sys.stderr)
        return 1

    try:                                            # paho-mqtt >= 2.0
        cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"pomcube-{node}")
    except AttributeError:                          # paho-mqtt 1.x
        cli = mqtt.Client(client_id=f"pomcube-{node}")
    if args.mqtt_user:
        cli.username_pw_set(args.mqtt_user, args.mqtt_pass or "")
    cli.will_set(_avail(node), "offline", retain=True)

    def on_connect(c, u, flags, rc, *a):
        print(f"[mqtt] connected rc={rc}")
        for comp, obj, cfg in configs:
            c.publish(f"{DISC_PREFIX}/{comp}/{node}/{obj}/config", json.dumps(cfg), retain=True)
            ct = cfg.get("command_topic")
            if ct:
                c.subscribe(ct)
        c.publish(_avail(node), "online", retain=True)

    def on_message(c, u, msg):
        obj = msg.topic.split("/")[-2]                 # .../<obj>/set
        payload = msg.payload.decode(errors="replace")
        st = apply_command(load_state(args.state), obj, payload,
                           pol.peak_target_floor_pct, pol.full_target_pct)
        save_state(args.state, st)
        print(f"[cmd] {obj} <- {payload!r}")
        c.publish(_state_topic(node), json.dumps(build_state_doc()), retain=True)

    cli.on_connect = on_connect
    cli.on_message = on_message
    cli.connect(args.mqtt_host, args.mqtt_port, keepalive=60)
    cli.loop_start()
    stop = {"v": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(v=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(v=True))
    print(f"[mqtt] publishing every {args.interval:.0f}s (Ctrl-C to stop)")
    try:
        while not stop["v"]:
            cli.publish(_state_topic(node), json.dumps(build_state_doc()), retain=True)
            time.sleep(args.interval)
    finally:
        cli.publish(_avail(node), "offline", retain=True)
        cli.loop_stop(); cli.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
