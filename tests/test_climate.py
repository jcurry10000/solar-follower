"""Offline tests for the occupancy-based climate engine (no network, no device I/O)."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.climate.policy import ClimatePolicy
from solar_follower.climate.engine import SensorReading, EnergySignals, decide


def sr(name, occupied, temp_f=72.0, age_min=0.0, sensor_id=None):
    return SensorReading(sensor_id=sensor_id or name, name=name, occupied=occupied,
                          temp_f=temp_f, age_min=age_min)


class TestDecide(unittest.TestCase):
    def setUp(self):
        self.pol = ClimatePolicy()

    def test_occupied_room_uses_occupied_band(self):
        d = decide([sr("Living Room", True)], self.pol)
        self.assertEqual((d.cool_f, d.heat_f), (self.pol.occupied_cool_f, self.pol.occupied_heat_f))
        self.assertIn("occupied", d.reason)

    def test_all_unoccupied_short_absence_uses_away_band(self):
        d = decide([sr("Living Room", False), sr("Office", False)], self.pol,
                    minutes_since_any_occupied=10)
        self.assertEqual((d.cool_f, d.heat_f), (self.pol.unoccupied_cool_f, self.pol.unoccupied_heat_f))

    def test_long_absence_uses_deep_setback(self):
        d = decide([sr("Living Room", False)], self.pol,
                    minutes_since_any_occupied=self.pol.long_absence_min + 1)
        self.assertEqual((d.cool_f, d.heat_f),
                         (self.pol.deep_setback_cool_f, self.pol.deep_setback_heat_f))

    def test_human_override_suppresses_write(self):
        d = decide([sr("Living Room", True)], self.pol, human_overridden=True)
        self.assertIsNone(d)

    def test_deadband_suppresses_tiny_change(self):
        first = decide([sr("Living Room", True)], self.pol)
        same = decide([sr("Living Room", True)], self.pol, last_decision=first)
        self.assertIsNone(same)

    def test_deadband_allows_real_change(self):
        first = decide([sr("Living Room", False)], self.pol, minutes_since_any_occupied=999)
        second = decide([sr("Living Room", True)], self.pol, last_decision=first)
        self.assertIsNotNone(second)

    def test_stale_sensor_ignored(self):
        pol = self.pol
        # only sensor reading is stale -> treated as no occupancy data -> falls back to away
        d = decide([sr("Living Room", True, age_min=pol.occupancy_stale_min + 1)], pol,
                    minutes_since_any_occupied=10)
        self.assertEqual((d.cool_f, d.heat_f), (pol.unoccupied_cool_f, pol.unoccupied_heat_f))

    def test_priority_room_wins_over_warmer_nonpriority_room(self):
        pol = ClimatePolicy(priority_rooms=["Primary Bedroom"])
        d = decide([sr("Primary Bedroom", True, temp_f=73.0),
                    sr("Guest Room", True, temp_f=79.0)], pol)
        self.assertIn("73.0", d.reason)

    def test_safety_ceiling_clamped_even_in_deep_setback(self):
        pol = ClimatePolicy(deep_setback_cool_f=200.0, safety_ceiling_f=90.0)
        d = decide([sr("Living Room", False)], pol, minutes_since_any_occupied=999)
        self.assertEqual(d.cool_f, 90.0)

    def test_safety_floor_clamped(self):
        pol = ClimatePolicy(deep_setback_heat_f=10.0, safety_floor_f=45.0)
        d = decide([sr("Living Room", False)], pol, minutes_since_any_occupied=999)
        self.assertEqual(d.heat_f, 45.0)

    def test_precool_inert_without_energy_signals(self):
        pol = ClimatePolicy(prepeak_precool_enabled=True)
        d = decide([sr("Living Room", True)], pol, energy=None)
        self.assertEqual(d.cool_f, pol.occupied_cool_f)  # no precool applied, no crash

    def test_precool_applies_near_peak(self):
        pol = ClimatePolicy(prepeak_precool_enabled=True, prepeak_precool_delta_f=2.0,
                            prepeak_precool_lead_min=90.0)
        sig = EnergySignals(minutes_to_peak=30)
        d = decide([sr("Living Room", True)], pol, energy=sig)
        self.assertEqual(d.cool_f, pol.occupied_cool_f - 2.0)

    def test_precool_does_not_apply_far_from_peak(self):
        pol = ClimatePolicy(prepeak_precool_enabled=True, prepeak_precool_lead_min=90.0)
        sig = EnergySignals(minutes_to_peak=500)
        d = decide([sr("Living Room", True)], pol, energy=sig)
        self.assertEqual(d.cool_f, pol.occupied_cool_f)


if __name__ == "__main__":
    unittest.main()
