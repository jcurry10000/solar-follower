"""Offline tests for the Pomcube status frame -> Telemetry mapping (no network).

Frames are representative Cmd-100 status replies with made-up numbers, trimmed to the
numeric subtrees. Battery.P is +charge / -discharge (inverse of Telemetry's +discharge
convention).
"""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.drivers.pomcube.codec import PomcubeCodec, _num


def local_status_to_telemetry(st):
    return PomcubeCodec().snapshot(st, 0.0).to_telemetry()

CHARGING = {   # grid import 1029 > load 579, solar 0 -> battery charging
    "Cmd": 100, "Bms": {"Soc": 780, "TotalVolt": 42120, "TotalCurr": 90},
    "Grid": {"P": 1029}, "Solar": {"P": 0}, "Load": {"P": 579},
    "Battery": {"C": 780, "P": 379},
}
DISCHARGING = {  # load 609 = grid 405 + battery 204, solar 0 -> battery discharging
    "Cmd": 100, "Bms": {"Soc": 780}, "Grid": {"P": 405}, "Solar": {"P": 0},
    "Load": {"P": 609}, "Battery": {"P": -210},
}

class TestLocalMapping(unittest.TestCase):
    def test_soc_scaled(self):
        self.assertAlmostEqual(local_status_to_telemetry(CHARGING).soc_pct, 78.0)

    def test_power_fields(self):
        t = local_status_to_telemetry(CHARGING)
        self.assertEqual(t.grid_w, 1029)
        self.assertEqual(t.solar_w, 0)
        self.assertEqual(t.load_w, 579)

    def test_battery_sign_charging_is_negative(self):
        # +charge locally -> Telemetry -charge
        self.assertEqual(local_status_to_telemetry(CHARGING).battery_w, -379)

    def test_battery_sign_discharging_is_positive(self):
        # -discharge locally -> Telemetry +discharge
        self.assertEqual(local_status_to_telemetry(DISCHARGING).battery_w, 210)

    def test_missing_soc_is_a_failed_read_not_zero_percent(self):
        with self.assertRaises(ValueError):
            local_status_to_telemetry({"Cmd": 100})

    def test_missing_power_fields_default_zero(self):
        t = local_status_to_telemetry({"Cmd": 100, "Bms": {"Soc": 500}})
        self.assertEqual((t.soc_pct, t.grid_w, t.battery_w), (50.0, 0.0, 0.0))

    def test_num_helper_ignores_non_numeric(self):
        self.assertIsNone(_num({"Bms": {"Power": {}}}, "Bms", "Power"))
        self.assertEqual(_num({"a": {"b": 5}}, "a", "b"), 5)

if __name__ == "__main__":
    unittest.main()
