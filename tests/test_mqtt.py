#!/usr/bin/env python3
"""Offline tests for the Home Assistant MQTT bridge (homeassistant/pomcube_mqtt.py).
Pure functions only: no broker and no unit."""
import os, sys, json, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "homekit"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "homeassistant"))

from solar_follower.adaptive.policy import BridgeState, load_state, save_state  # noqa: E402
import pomcube_mqtt as M  # noqa: E402


class Discovery(unittest.TestCase):
    def setUp(self):
        self.cfgs = M.discovery_configs("node1", policy_default=30.0)

    def test_has_all_entities(self):
        objs = {obj for _c, obj, _cfg in self.cfgs}
        for expected in ("soc_pct", "grid_voltage", "peak_floor", "peak_floor_override",
                         "fill_now", "fill_offpeak", "charging", "grid_v_fault"):
            self.assertIn(expected, objs)

    def test_components_are_valid(self):
        comps = {c for c, _o, _cfg in self.cfgs}
        self.assertTrue(comps <= {"sensor", "binary_sensor", "number", "switch"})

    def test_configs_are_json_serializable_with_unique_ids(self):
        seen = set()
        for _c, obj, cfg in self.cfgs:
            json.dumps(cfg)                       # must serialize
            self.assertIn("device", cfg)
            self.assertTrue(cfg["unique_id"].startswith("pomcube_node1_"))
            self.assertNotIn(cfg["unique_id"], seen)   # unique
            seen.add(cfg["unique_id"])

    def test_command_entities_have_command_topic(self):
        for comp, obj, cfg in self.cfgs:
            if comp in ("number", "switch"):
                self.assertTrue(cfg["command_topic"].endswith(f"/{obj}/set"))
            else:
                self.assertNotIn("command_topic", cfg)

    def test_number_is_percent_slider(self):
        cfg = next(c for comp, o, c in self.cfgs if o == "peak_floor")
        self.assertEqual((cfg["min"], cfg["max"], cfg["mode"]), (0, 100, "slider"))
        self.assertEqual(cfg["unit_of_measurement"], "%")


class StatePayload(unittest.TestCase):
    def snap(self, **over):
        base = dict(soc_pct=72.0, pv_pct=22.0, grid_voltage=232.7, grid_current_a=21.9,
                    batt_v=410.0, batt_a=7.3, battery_power_w=3000.0,
                    runtime_h_instant=2.63, runtime_h_60min=2.63, available_kwh=8.95,
                    charging=False, grid_v_fault=False)
        base.update(over)
        return base

    def test_binaries_are_on_off(self):
        doc = M.state_payload(self.snap(charging=True, grid_v_fault=True), BridgeState(), 30.0)
        self.assertEqual(doc["charging"], "ON")
        self.assertEqual(doc["grid_v_fault"], "ON")

    def test_peak_floor_defaults_to_policy_when_unset(self):
        doc = M.state_payload(self.snap(), BridgeState(peak_floor_override_pct=None), 35.0)
        self.assertEqual(doc["peak_floor"], 35)
        self.assertEqual(doc["peak_floor_override"], "OFF")

    def test_peak_floor_shows_override(self):
        doc = M.state_payload(self.snap(), BridgeState(peak_floor_override_pct=55.0), 30.0)
        self.assertEqual(doc["peak_floor"], 55)
        self.assertEqual(doc["peak_floor_override"], "ON")

    def test_fill_switches(self):
        st = BridgeState(fill_active=True, fill_mode="offpeak")
        doc = M.state_payload(self.snap(), st, 30.0)
        self.assertEqual(doc["fill_offpeak"], "ON")
        self.assertEqual(doc["fill_now"], "OFF")

    def test_none_values_pass_through(self):
        doc = M.state_payload(self.snap(grid_voltage=None), BridgeState(), 30.0)
        self.assertIsNone(doc["grid_voltage"])

    def test_payload_is_json(self):
        json.dumps(M.state_payload(self.snap(), BridgeState(), 30.0))


class Commands(unittest.TestCase):
    def test_set_peak_floor(self):
        st = M.apply_command(BridgeState(), "peak_floor", "45", 30.0, 95.0)
        self.assertEqual(st.peak_floor_override_pct, 45.0)

    def test_override_off_clears(self):
        st = M.apply_command(BridgeState(peak_floor_override_pct=50.0),
                             "peak_floor_override", "OFF", 30.0, 95.0)
        self.assertIsNone(st.peak_floor_override_pct)

    def test_override_on_uses_policy_when_unset(self):
        st = M.apply_command(BridgeState(), "peak_floor_override", "ON", 33.0, 95.0)
        self.assertEqual(st.peak_floor_override_pct, 33.0)

    def test_fill_now_on_off(self):
        st = M.apply_command(BridgeState(), "fill_now", "ON", 30.0, 90.0)
        self.assertTrue(st.fill_active and st.fill_mode == "now")
        self.assertEqual(st.fill_target_pct, 90.0)
        st2 = M.apply_command(st, "fill_now", "OFF", 30.0, 90.0)
        self.assertFalse(st2.fill_active)

    def test_fill_off_does_not_stomp_other_mode(self):
        st = BridgeState(fill_active=True, fill_mode="offpeak")
        st2 = M.apply_command(st, "fill_now", "OFF", 30.0, 90.0)  # turning off the OTHER switch
        self.assertTrue(st2.fill_active)                          # offpeak fill untouched

    def test_bad_payload_ignored(self):
        st = M.apply_command(BridgeState(), "peak_floor", "not-a-number", 30.0, 95.0)
        self.assertIsNone(st.peak_floor_override_pct)

    def test_round_trip_via_state_file(self):
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        save_state(path, M.apply_command(load_state(path), "peak_floor", "60", 30.0, 95.0))
        self.assertEqual(load_state(path).peak_floor_override_pct, 60.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
