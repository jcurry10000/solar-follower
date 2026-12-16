"""Offline tests for the mode rule and HVAC pre-positioning (SHADOW decisions).

Every threshold here traces to behaviour described in modes.py's docstring; these
tests pin that behaviour, especially the two expensive errors:
being in export mode when the pack is full (the array idles and the grid carries the
load) and being in export mode during peak (the battery covers much less of the load than in Self Sufficiency).
"""
import datetime as dt
import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.adaptive import modes as M


class ModeRule(unittest.TestCase):
    def test_peak_always_wins_even_with_sun_and_room_to_charge(self):
        """The peak clause outranks the export clause: its error is the costly one."""
        cfg, why = M.desired_mode(soc_pct=60.0, solar_w=4000.0, minutes_to_peak=0)
        self.assertEqual(cfg, M.SELF_SUFFICIENCY)
        self.assertIn("peak", why)

    def test_switches_early_so_the_write_blip_lands_off_peak(self):
        cfg, _ = M.desired_mode(60.0, 4000.0, minutes_to_peak=M.PRE_PEAK_MARGIN_MIN)
        self.assertEqual(cfg, M.SELF_SUFFICIENCY)
        cfg, _ = M.desired_mode(60.0, 4000.0, minutes_to_peak=M.PRE_PEAK_MARGIN_MIN + 1)
        self.assertEqual(cfg, M.EXCESS_SOLAR_TO_GRID)      # still far enough out

    def test_full_pack_never_sits_in_export_mode(self):
        """Seen on one installation: export mode with a full pack gave almost no PV while the
        grid carried nearly all of a 1.4 kW load."""
        cfg, why = M.desired_mode(100.0, 3000.0, minutes_to_peak=300)
        self.assertEqual(cfg, M.SELF_SUFFICIENCY)
        self.assertIn("array idles", why)

    def test_charging_in_sun_exports_the_spill(self):
        cfg, why = M.desired_mode(80.0, 3000.0, minutes_to_peak=300)
        self.assertEqual(cfg, M.EXCESS_SOLAR_TO_GRID)
        self.assertIn("spill", why)

    def test_no_sun_means_no_reason_to_be_in_export_mode(self):
        cfg, _ = M.desired_mode(80.0, 0.0, minutes_to_peak=None)
        self.assertEqual(cfg, M.SELF_SUFFICIENCY)

    def test_hysteresis_holds_through_the_99_to_100_hover(self):
        """SoC sits at 99-100% for hours; every flip costs 10-20 s of output."""
        # Entered Self Sufficiency because the pack filled...
        cfg, _ = M.desired_mode(97.0, 3000.0, 300, current=M.SELF_SUFFICIENCY)
        self.assertEqual(cfg, M.SELF_SUFFICIENCY)          # 97 >= release 96 -> hold
        # ...and only releases once SoC has clearly fallen away.
        cfg, _ = M.desired_mode(95.0, 3000.0, 300, current=M.SELF_SUFFICIENCY)
        self.assertEqual(cfg, M.EXCESS_SOLAR_TO_GRID)

    def test_without_hysteresis_the_trigger_is_the_higher_threshold(self):
        cfg, _ = M.desired_mode(97.0, 3000.0, 300, current=M.EXCESS_SOLAR_TO_GRID)
        self.assertEqual(cfg, M.EXCESS_SOLAR_TO_GRID)      # 97 < trigger 99

    def test_mode_name_round_trip_and_unknown(self):
        self.assertEqual(M.mode_name(M.SELF_SUFFICIENCY), "SELF_SUFFICIENCY")
        self.assertEqual(M.mode_name(M.EXCESS_SOLAR_TO_GRID), "EXCESS_SOLAR_TO_GRID")
        self.assertEqual(M.mode_name(None), "UNKNOWN")
        self.assertEqual(M.mode_name({"DumpEnergy_En": "x", "Meter_En": 0}), "UNKNOWN")


class MinutesUntilPeak(unittest.TestCase):
    class _Tariff:
        def is_peak(self, when):
            return 17 <= when.hour <= 19

    def test_zero_while_inside_the_window(self):
        self.assertEqual(M.minutes_until_peak(self._Tariff(), dt.datetime(2026, 9, 19, 17, 0)), 0)

    def test_counts_down_to_the_open(self):
        self.assertEqual(M.minutes_until_peak(self._Tariff(), dt.datetime(2026, 9, 19, 16, 45)), 15)

    def test_none_beyond_the_horizon(self):
        self.assertIsNone(M.minutes_until_peak(self._Tariff(),
                                               dt.datetime(2026, 9, 19, 22, 0), horizon_min=60))

    def test_no_tariff_is_not_a_crash(self):
        self.assertIsNone(M.minutes_until_peak(None, dt.datetime(2026, 9, 19, 17, 0)))


class HvacPreposition(unittest.TestCase):
    BASE = dict(baseline_load_w=500.0, solar_w=0.0, soc_pct=80.0,
                reserve_floor_pct=20.0, minutes_to_peak=0)

    def test_cooling_call_sizes_the_slot_to_load_plus_compressor(self):
        w, why = M.hvac_preposition(cooling=True, **self.BASE)
        self.assertEqual(w, -int(500 + M.COOL_DRAW_W))
        self.assertLess(w, 0)                               # negative == discharge
        self.assertIn("ramp-in", why)

    def test_gas_heat_is_not_worth_a_write(self):
        """Heat is the blower alone (800 W) on a gas furnace -- below the step threshold."""
        w, why = M.hvac_preposition(heating=True, **self.BASE)
        self.assertIsNone(w)
        self.assertIn("blower", why)

    def test_sun_is_subtracted_before_sizing(self):
        kw = dict(self.BASE); kw["solar_w"] = 2000.0
        w, _ = M.hvac_preposition(cooling=True, **kw)
        self.assertEqual(w, -int(500 + M.COOL_DRAW_W - 2000))

    def test_no_slot_when_pv_already_covers_it(self):
        kw = dict(self.BASE); kw["solar_w"] = 6000.0
        w, why = M.hvac_preposition(cooling=True, **kw)
        self.assertIsNone(w)
        self.assertIn("not worth the write", why)

    def test_a_partial_residual_is_still_covered(self):
        """The sizing threshold is NOT the trigger threshold. With 2 kW of sun the grid
        would still carry ~2 kW at peak -- worth a slot, even though that is below the
        2.5 kW step that identifies a compressor start."""
        kw = dict(self.BASE); kw["solar_w"] = 2000.0
        w, _ = M.hvac_preposition(cooling=True, **kw)
        self.assertEqual(w, -int(500 + M.COOL_DRAW_W - 2000))

    def test_a_trivial_residual_is_not_worth_the_blip(self):
        kw = dict(self.BASE); kw["solar_w"] = 3600.0
        w, why = M.hvac_preposition(cooling=True, **kw)
        self.assertIsNone(w)
        self.assertIn("not worth the write", why)

    def test_never_forces_a_discharge_into_the_reserve(self):
        kw = dict(self.BASE); kw["soc_pct"] = 23.0
        w, why = M.hvac_preposition(cooling=True, **kw)
        self.assertIsNone(w)
        self.assertIn("reserve floor", why)

    def test_does_nothing_outside_peak(self):
        kw = dict(self.BASE); kw["minutes_to_peak"] = 45
        self.assertIsNone(M.hvac_preposition(cooling=True, **kw)[0])
        kw["minutes_to_peak"] = None
        self.assertIsNone(M.hvac_preposition(cooling=True, **kw)[0])

    def test_load_step_substitutes_when_the_ecobee_is_dark(self):
        """The thermostat is a cloud dependency and goes away; the load step does not."""
        w, _ = M.hvac_preposition(load_step_w=3800.0, **self.BASE)
        self.assertEqual(w, -int(500 + 3800))

    def test_no_call_and_no_step_means_no_write(self):
        w, why = M.hvac_preposition(**self.BASE)
        self.assertIsNone(w)
        self.assertIn("nothing to pre-position", why)


if __name__ == "__main__":
    unittest.main()
