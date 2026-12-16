#!/usr/bin/env python3
"""Offline tests for the HomeKit compute layer (homekit/telemetry.py)."""
import os, sys, json, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from solar_follower.common.telemetry import (  # noqa: E402
    TelemetryMap, load_telemetry_map, find_field, find_first, clamp_pct,
    pv_percent, grid_phase_percents, battery_discharge_kw, battery_net_kw, is_charging,
    grid_voltage, grid_voltage_ok, grid_current_amps, battery_voltage, battery_current_amps,
    RuntimeEstimator, available_kwh, runtime_hours, estimate_runtime,
)


class FieldFinder(unittest.TestCase):
    def test_nested_find(self):
        self.assertEqual(find_field({"a": {"b": {"Soc": 91}}}, "Soc"), 91)
        self.assertEqual(find_field({"List": [{"Power": -85}]}, "Power"), -85)
        self.assertIsNone(find_field({"x": 1}, "Nope"))
        self.assertIsNone(find_field({"x": 1}, None))


class PvAndGrid(unittest.TestCase):
    def setUp(self):
        self.tm = TelemetryMap()

    def test_pv_percent_from_voltage(self):
        self.assertAlmostEqual(pv_percent({"PVVolt": 225.0}, self.tm), 50.0)  # 225/450

    def test_pv_percent_falls_back_to_power(self):
        tm = TelemetryMap(pv_voltage_field=None, pv_power_field="SolarPower", pv_power_max_w=8000)
        self.assertAlmostEqual(pv_percent({"SolarPower": 4000}, tm), 50.0)

    def test_pv_percent_none_when_absent(self):
        tm = TelemetryMap(pv_voltage_field=None, pv_power_field=None)
        self.assertIsNone(pv_percent({}, tm))

    def test_pv_percent_clamped(self):
        self.assertEqual(pv_percent({"PVVolt": 9999}, self.tm), 100.0)

    def test_grid_phase_percents(self):
        tm = TelemetryMap(grid_phase_voltage_fields=["GridVoltA", "GridVoltB"], grid_voltage_max=132.0)
        got = grid_phase_percents({"GridVoltA": 120.0, "GridVoltB": 66.0}, tm)
        self.assertAlmostEqual(got[0], 120.0 / 132.0 * 100.0)
        self.assertAlmostEqual(got[1], 50.0)

    def test_grid_phase_missing_is_none(self):
        tm = TelemetryMap(grid_phase_voltage_fields=["GridVoltA", "GridVoltB"])
        self.assertEqual(grid_phase_percents({"GridVoltA": 120.0}, tm)[1], None)


class GridVoltageCurrent(unittest.TestCase):
    def setUp(self):
        self.tm = TelemetryMap()

    def test_find_first_candidate(self):
        self.assertEqual(find_first({"TotalGridVolt": 232.7}, ["GridTotalVoltage", "TotalGridVolt"]), 232.7)
        self.assertIsNone(find_first({}, ["A", "B"]))

    def test_grid_voltage_from_candidates(self):
        self.assertEqual(grid_voltage({"GridTotalVoltage": 232.7}, self.tm), 232.7)
        self.assertEqual(grid_voltage({"gridVoltage": 229.0}, self.tm), 229.0)

    def test_grid_voltage_ok_thresholds(self):
        self.assertTrue(grid_voltage_ok(232.7, self.tm))
        self.assertFalse(grid_voltage_ok(200.0, self.tm))   # undervoltage
        self.assertFalse(grid_voltage_ok(260.0, self.tm))   # overvoltage
        self.assertIsNone(grid_voltage_ok(None, self.tm))

    def test_grid_current_direct_field(self):
        self.assertAlmostEqual(grid_current_amps({"GridCurrent": 21.9}, self.tm), 21.9)

    def test_grid_current_derived_from_power(self):
        tm = TelemetryMap(grid_current_field=[], grid_power_watts=True)
        # 5100 W / 232.7 V ~= 21.9 A
        a = grid_current_amps({"GridPower": 5100, "GridTotalVoltage": 232.7}, tm)
        self.assertAlmostEqual(a, 5100 / 232.7, places=3)

    def test_grid_current_derived_kw(self):
        tm = TelemetryMap(grid_current_field=[], grid_power_watts=False)
        a = grid_current_amps({"GridPower": 5.1, "GridTotalVoltage": 232.7}, tm)
        self.assertAlmostEqual(a, 5100 / 232.7, places=3)

    def test_grid_current_none_without_data(self):
        self.assertIsNone(grid_current_amps({}, TelemetryMap(grid_current_field=[])))

    def test_battery_voltage_current(self):
        self.assertEqual(battery_voltage({"BatteryVoltage": 425.4}, self.tm), 425.4)
        self.assertEqual(battery_current_amps({"BatteryCurr": -0.1}, self.tm), 0.1)


class BatteryPower(unittest.TestCase):
    def test_discharge_positive_convention(self):
        tm = TelemetryMap(battery_power_discharge_positive=True)
        self.assertEqual(battery_discharge_kw({"Power": 5200}, tm), 5.2)   # discharging
        self.assertEqual(battery_discharge_kw({"Power": -3000}, tm), 0.0)  # charging -> 0

    def test_discharge_negative_convention(self):
        tm = TelemetryMap(battery_power_discharge_positive=False)
        self.assertEqual(battery_discharge_kw({"Power": -5200}, tm), 5.2)

    def test_missing_power_is_zero(self):
        self.assertEqual(battery_discharge_kw({}, TelemetryMap()), 0.0)

    def test_net_and_charging(self):
        tm = TelemetryMap(battery_power_discharge_positive=True)
        self.assertEqual(battery_net_kw({"Power": -3000}, tm), -3.0)
        self.assertTrue(is_charging({"Power": -3000}, tm))
        self.assertFalse(is_charging({"Power": 3000}, tm))
        self.assertFalse(is_charging({}, tm))          # absent -> not charging


class RollingEstimator(unittest.TestCase):
    def test_avg_over_window(self):
        est = RuntimeEstimator(window_s=3600)
        for i in range(6):
            est.add(i * 600, 2.0)          # every 10 min, 2 kW, within the hour
        self.assertAlmostEqual(est.avg_kw(), 2.0)

    def test_old_samples_evicted(self):
        est = RuntimeEstimator(window_s=3600)
        est.add(0, 10.0)                    # will fall outside the window
        est.add(4000, 2.0)                  # 4000s later -> evicts the first
        self.assertAlmostEqual(est.avg_kw(), 2.0)

    def test_empty_avg_zero(self):
        self.assertEqual(RuntimeEstimator().avg_kw(), 0.0)


class RuntimeMath(unittest.TestCase):
    def test_available_kwh_floor(self):
        self.assertAlmostEqual(available_kwh(90, 30, 22.0), 0.6 * 22.0)
        self.assertEqual(available_kwh(20, 30, 22.0), 0.0)   # below floor -> 0

    def test_runtime_hours(self):
        self.assertAlmostEqual(runtime_hours(10.0, 2.0), 5.0)

    def test_runtime_none_when_not_discharging(self):
        self.assertIsNone(runtime_hours(10.0, 0.0))
        self.assertIsNone(runtime_hours(10.0, 0.01))

    def test_estimate_runtime_end_to_end(self):
        tm = TelemetryMap()
        est = RuntimeEstimator()
        status = {"Soc": 90, "Power": 4000}   # 90%, discharging 4 kW
        r = estimate_runtime(status, tm, capacity_kwh=22.0, floor_pct=30.0,
                             estimator=est, now_ts=0.0)
        # available = 0.6*22 = 13.2 kWh; instant runtime = 13.2/4 = 3.3 h
        self.assertAlmostEqual(r["available_kwh"], 13.2, places=2)
        self.assertAlmostEqual(r["runtime_h_instant"], 3.3, places=2)
        self.assertAlmostEqual(r["runtime_h_60min"], 3.3, places=2)

    def test_estimate_runtime_idle_is_none(self):
        r = estimate_runtime({"Soc": 90, "Power": -100}, TelemetryMap(), 22.0, 30.0,
                             RuntimeEstimator(), 0.0)
        self.assertIsNone(r["runtime_h_instant"])   # charging -> no finite runtime


class ConfigLoad(unittest.TestCase):
    def test_override_only_present(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"pv_voltage_max": 400.0, "grid_phase_voltage_fields": ["A", "B", "C"],
                       "_note": "x"}, f)
            path = f.name
        tm = load_telemetry_map(path)
        os.unlink(path)
        self.assertEqual(tm.pv_voltage_max, 400.0)
        self.assertEqual(len(tm.grid_phase_voltage_fields), 3)
        self.assertEqual(tm.soc_field, TelemetryMap().soc_field)  # default kept

    def test_none_returns_default(self):
        self.assertEqual(load_telemetry_map(None), TelemetryMap())

    def test_clamp(self):
        self.assertEqual(clamp_pct(150), 100.0)
        self.assertEqual(clamp_pct(-5), 0.0)


class DottedPathAndScaling(unittest.TestCase):
    def test_dotted_path_resolves_exact_subtree(self):
        status = {"Grid": {"P": 4}, "Solar": {"P": 1239}, "Load": {"P": 858}}
        self.assertEqual(find_field(status, "Solar.P"), 1239)
        self.assertEqual(find_field(status, "Grid.P"), 4)

    def test_dotted_path_falls_back_to_leaf_when_path_absent(self):
        # No "Inverter" subtree, but a leaf "TotalGridVolt" exists deeper.
        self.assertEqual(find_field({"x": {"TotalGridVolt": 23000}}, "Inverter.TotalGridVolt"), 23000)

    def test_plain_name_still_nesting_agnostic(self):
        self.assertEqual(find_field({"a": {"b": {"Soc": 91}}}, "Soc"), 91)

    def test_scale_applied_to_voltage_current(self):
        status = {"Bms": {"TotalVolt": 41000, "TotalCurr": 90}}
        tm = TelemetryMap(battery_voltage_field="Bms.TotalVolt", battery_voltage_scale=0.01,
                          battery_current_field="Bms.TotalCurr", battery_current_scale=0.01)
        self.assertAlmostEqual(battery_voltage(status, tm), 410.0)
        self.assertAlmostEqual(battery_current_amps(status, tm), 0.9)

    def test_scale_default_is_identity(self):
        self.assertAlmostEqual(grid_voltage({"GridVoltage": 233.1}, TelemetryMap()), 233.1)


class RealStatusDecode(unittest.TestCase):
    """End-to-end against the real status shape using the telemetry fixture."""
    def setUp(self):
        cfg = os.path.join(os.path.dirname(__file__), "fixtures", "telemetry.json")
        self.tm = load_telemetry_map(cfg)
        # Raw device-unit sample mirroring a status reply, charging state.
        self.status = {
            "Bms": {"Soc": 870, "Power": 400, "TotalVolt": 41000, "TotalCurr": 90},
            "Inverter": {"TotalGridVolt": 23000, "TotalGridCurr": 1},
            "Grid": {"P": 4}, "Solar": {"P": 1239},
        }

    def test_grid_voltage_is_scaled(self):
        self.assertAlmostEqual(grid_voltage(self.status, self.tm), 230.0)
        self.assertTrue(grid_voltage_ok(230.0, self.tm))

    def test_battery_volts_amps(self):
        self.assertAlmostEqual(battery_voltage(self.status, self.tm), 410.0)
        self.assertAlmostEqual(battery_current_amps(self.status, self.tm), 0.9)

    def test_positive_power_reads_as_charging(self):
        # discharge_positive=false in the config, so +400 W => charging, not discharging.
        self.assertTrue(is_charging(self.status, self.tm))
        self.assertEqual(battery_discharge_kw(self.status, self.tm), 0.0)

    def test_estimate_runtime_scales_soc(self):
        r = estimate_runtime(self.status, self.tm, capacity_kwh=20.0, floor_pct=30.0,
                             estimator=RuntimeEstimator(), now_ts=1000.0)
        self.assertAlmostEqual(r["soc_pct"], 87.0)          # 870 x0.1
        self.assertIsNone(r["runtime_h_instant"])           # charging => not discharging

    def test_pv_percent_from_solar_power(self):
        self.assertAlmostEqual(pv_percent(self.status, self.tm), 1239 / 6000 * 100.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
