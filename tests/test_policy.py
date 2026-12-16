#!/usr/bin/env python3
"""
Offline test suite for the TOU policy engine (src/pomcube_bridge.py).

Pure-stdlib (unittest) so it runs with no pip installs and no network/device:

    python3 -m unittest discover -s tests -v
    # or:  python3 tests/test_policy.py

The engine never touches the unit here — the simulated device stands in for it — so
this is the safety net for every change to decide()/peak_floors() while off-network.
"""
import os, sys, io, contextlib, datetime as dt, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import json, tempfile  # noqa: E402

from solar_follower.common.rateplan import RatePlan  # noqa: E402
from solar_follower.common.readings import Telemetry  # noqa: E402
from solar_follower.safety import open_simulator  # noqa: E402
from solar_follower.adaptive.policy import (  # noqa: E402
    Policy, BridgeState, load_policy, load_state, save_state,
)
from solar_follower.adaptive.engine import (  # noqa: E402
    ExternalSignals, Decision, decide, peak_floors, run,
    resolve_mode, prepeak_topup_due, estimated_charge_hours, PCT,
)


def telem(soc):
    return Telemetry(soc_pct=soc, grid_w=0, solar_w=0, load_w=0, battery_w=0, status=0)


def at(hour, minute=0):
    """A datetime at a given local hour, date fixed so tests are deterministic."""
    return dt.datetime(2026, 8, 17, hour, minute)


SOME_T = Telemetry(soc_pct=90, grid_w=0, solar_w=800, load_w=770, battery_w=-30, status=0)


class RatePlanBoundaries(unittest.TestCase):
    def setUp(self):
        self.plan = RatePlan()

    def test_peak_window_inclusive_start_exclusive_end(self):
        self.assertTrue(self.plan.is_peak(at(17, 0)))    # 17:00 -> peak starts
        self.assertTrue(self.plan.is_peak(at(19, 59)))
        self.assertFalse(self.plan.is_peak(at(20, 0)))   # 20:00 -> peak just ended
        self.assertFalse(self.plan.is_peak(at(16, 59)))

    def test_super_offpeak_window(self):
        self.assertTrue(self.plan.is_super_offpeak(at(0, 0)))
        self.assertTrue(self.plan.is_super_offpeak(at(5, 59)))
        self.assertFalse(self.plan.is_super_offpeak(at(6, 0)))
        self.assertFalse(self.plan.is_super_offpeak(at(18, 0)))

    def test_price_labels(self):
        self.assertEqual(self.plan.price_at(at(18))[1], "on-peak")
        self.assertEqual(self.plan.price_at(at(10))[1], "off-peak")
        # peak price strictly greater than off-peak
        self.assertGreater(self.plan.price_at(at(18))[0], self.plan.price_at(at(10))[0])

    def test_super_offpeak_disabled(self):
        plan = RatePlan(super_offpeak=None)
        self.assertFalse(plan.is_super_offpeak(at(3)))


class PeakFloorInvariants(unittest.TestCase):
    """peak_floors() must always return safe, ordered floors regardless of inputs."""
    def setUp(self):
        self.pol = Policy()

    def _check_invariants(self, floor, emerg):
        self.assertGreaterEqual(floor, self.pol.reserve_floor_pct)  # never below hard reserve
        self.assertLessEqual(floor, 95.0)                           # capped
        self.assertGreaterEqual(emerg, 0.0)
        self.assertLess(emerg, floor)                               # grid backstop below floor

    def test_baseline(self):
        floor, emerg = peak_floors(self.pol, ExternalSignals())
        self.assertEqual(floor, self.pol.peak_target_floor_pct)
        self.assertEqual(emerg, self.pol.grid_charge_emergency_pct)
        self._check_invariants(floor, emerg)

    def test_hvac_lifts_emergency_floor_but_below_discharge_floor(self):
        base_floor, base_emerg = peak_floors(self.pol, ExternalSignals())
        floor, emerg = peak_floors(self.pol, ExternalSignals(hvac_running=True))
        self.assertGreater(emerg, base_emerg)      # grid backstop raised
        self.assertEqual(floor, base_floor)        # discharge floor unchanged by HVAC alone
        self._check_invariants(floor, emerg)

    def test_hvac_expected_soon_behaves_like_running(self):
        a = peak_floors(self.pol, ExternalSignals(hvac_running=True))
        b = peak_floors(self.pol, ExternalSignals(hvac_expected_soon=True))
        self.assertEqual(a, b)

    def test_low_solar_raises_discharge_floor(self):
        base_floor, _ = peak_floors(self.pol, ExternalSignals())
        floor, emerg = peak_floors(self.pol, ExternalSignals(solar_forecast_kwh_today=2.0))
        self.assertGreater(floor, base_floor)
        self._check_invariants(floor, emerg)

    def test_high_solar_no_bump(self):
        base_floor, _ = peak_floors(self.pol, ExternalSignals())
        floor, _ = peak_floors(self.pol, ExternalSignals(solar_forecast_kwh_today=40.0))
        self.assertEqual(floor, base_floor)

    def test_extreme_config_still_ordered(self):
        # A misconfigured policy (emergency floor above discharge floor) must not
        # produce emerg >= floor.
        pol = Policy(peak_target_floor_pct=20.0, grid_charge_emergency_pct=50.0,
                     hvac_grid_assist_pct=50.0, reserve_floor_pct=20.0)
        floor, emerg = peak_floors(pol, ExternalSignals(hvac_running=True))
        self.assertLess(emerg, floor)
        self.assertGreaterEqual(emerg, 0.0)

    def test_hvac_and_low_solar_together(self):
        floor, emerg = peak_floors(
            self.pol, ExternalSignals(hvac_running=True, solar_forecast_kwh_today=1.0))
        self.assertGreater(floor, self.pol.peak_target_floor_pct)
        self.assertGreater(emerg, self.pol.grid_charge_emergency_pct)
        self.assertLess(emerg, floor)


class DecideStateMachine(unittest.TestCase):
    def setUp(self):
        self.plan, self.pol, self.ext = RatePlan(), Policy(), ExternalSignals()

    def d(self, hour, ext=None):
        return decide(at(hour), SOME_T, self.plan, self.pol, ext or self.ext)

    def test_peak_never_grid_charges(self):
        cfg = self.d(18).config
        self.assertEqual(cfg["ACDCForceCHGEN"], 0)
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(self.pol.peak_target_floor_pct * PCT))

    def test_peak_floor_override_raises_floor(self):
        # Live slider override (in state) substitutes for peak_target_floor_pct at peak.
        st = BridgeState(peak_floor_override_pct=55.0)
        cfg = decide(at(18), SOME_T, self.plan, self.pol, self.ext, st).config
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(55.0 * PCT))
        self.assertEqual(cfg["OnGridLoadStopDSGSOC"], int(55.0 * PCT))

    def test_peak_floor_override_clamped_to_reserve(self):
        # An override below the reserve floor is clamped up (engine safety guard).
        pol = Policy(reserve_floor_pct=30.0, peak_target_floor_pct=30.0, safety_soc_pct=0.0)
        st = BridgeState(peak_floor_override_pct=10.0)
        cfg = decide(at(18), SOME_T, self.plan, pol, self.ext, st).config
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(30.0 * PCT))

    def test_peak_floor_override_none_uses_policy(self):
        st = BridgeState(peak_floor_override_pct=None)
        cfg = decide(at(18), SOME_T, self.plan, self.pol, self.ext, st).config
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(self.pol.peak_target_floor_pct * PCT))

    def test_peak_floor_override_ignored_offpeak(self):
        # The override only governs the PEAK window; off-peak still uses reserve.
        st = BridgeState(peak_floor_override_pct=55.0)
        cfg = decide(at(12), telem(90), self.plan, self.pol, self.ext, st).config
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(self.pol.reserve_floor_pct * PCT))

    def test_offpeak_waits_for_pv_no_grid_charge(self):
        # Main mode: mid-morning, battery already full -> solar-wait, grid charging OFF.
        cfg = self.d(12, ext=None).config   # noon; SOME_T soc=90 (>= no top-up needed soon)
        self.assertEqual(cfg["ACDCForceCHGEN"], 0)
        self.assertEqual(cfg["ACDCStopCHGSOC"], int(self.pol.reserve_floor_pct * PCT))

    def test_offpeak_mode_label(self):
        self.assertEqual(decide(at(12), telem(90), self.plan, self.pol,
                                ExternalSignals()).mode, "OFFPEAK_SOLAR")

    def test_low_battery_alarm_always_set(self):
        for hour in (3, 12, 18, 22):
            self.assertIn("LowBatterySoc", self.d(hour).config)

    def test_soc_fields_are_tenths_of_percent(self):
        # 30% reserve must serialize to 300 raw units, not 30.
        cfg = self.d(12).config
        self.assertEqual(cfg["ACDCStopCHGSOC"], 300)

    def test_all_soc_fields_are_ints(self):
        for hour in (3, 12, 18):
            for k, v in self.d(hour).config.items():
                self.assertIsInstance(v, int, f"{k} at hour {hour} must be int, got {v!r}")

    def test_hvac_note_surfaces_in_reason_at_peak(self):
        d = self.d(18, ExternalSignals(hvac_running=True))
        self.assertIn("HVAC", d.reason)

    def test_hvac_only_affects_peak(self):
        # Off-peak decisions must ignore HVAC (no grid-backstop logic outside peak).
        base = self.d(12).config
        with_hvac = self.d(12, ExternalSignals(hvac_running=True)).config
        self.assertEqual(base, with_hvac)

    def test_decision_is_returned(self):
        self.assertIsInstance(self.d(18), Decision)


class SafetyFloorAndConfig(unittest.TestCase):
    def test_nothing_set_below_safety_soc(self):
        # Even with absurd config, no SOC field should serialize below the safety floor.
        pol = Policy(safety_soc_pct=12.0, reserve_floor_pct=5.0, peak_target_floor_pct=5.0,
                     grid_charge_emergency_pct=1.0)
        plan = RatePlan()
        for hour in (3, 12, 18):
            cfg = decide(at(hour), SOME_T, plan, pol, ExternalSignals()).config
            for k, v in cfg.items():
                if k.endswith("SOC") or k.endswith("Soc") or "SOC" in k:
                    self.assertGreaterEqual(v, int(pol.safety_soc_pct * PCT) - 1,
                                            f"{k}={v} dipped below safety floor at hour {hour}")

    def test_peak_grid_charge_threshold_configurable(self):
        # safety below the threshold so the clamp doesn't lift it.
        pol = Policy(safety_soc_pct=5.0, grid_charge_emergency_pct=8.0)
        _, emerg = peak_floors(pol, ExternalSignals())
        self.assertEqual(emerg, 8.0)

    def test_threshold_tracks_safety_when_enabled(self):
        pol = Policy(safety_soc_pct=7.0, grid_charge_emergency_pct=20.0,
                     peak_grid_charge_tracks_safety=True)
        _, emerg = peak_floors(pol, ExternalSignals())
        self.assertEqual(emerg, 7.0)
        self.assertEqual(pol.peak_grid_charge_threshold(), 7.0)

    def test_emergency_never_below_safety(self):
        pol = Policy(safety_soc_pct=10.0, grid_charge_emergency_pct=2.0)
        _, emerg = peak_floors(pol, ExternalSignals())
        self.assertGreaterEqual(emerg, 10.0)

    def test_load_policy_overrides_only_present_keys(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"grid_charge_emergency_pct": 5.0, "safety_soc_pct": 8.0,
                       "_note": "ignored"}, f)
            path = f.name
        pol = load_policy(path)
        os.unlink(path)
        self.assertEqual(pol.grid_charge_emergency_pct, 5.0)
        self.assertEqual(pol.safety_soc_pct, 8.0)
        self.assertEqual(pol.reserve_floor_pct, Policy().reserve_floor_pct)  # untouched default

    def test_load_policy_none_returns_defaults(self):
        self.assertEqual(load_policy(None), Policy())

    def _loaded(self, **keys):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(keys, f)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                return load_policy(f.name), out.getvalue()
        finally:
            os.unlink(f.name)

    def test_a_switch_written_as_the_word_false_is_off(self):
        # "false" in quotes is a non-empty string: truthy. It used to switch things ON.
        for off in ("false", "False", " no ", "off", "0", 0, False):
            pol, _ = self._loaded(export_when_full=off, prepeak_topup_enabled=off)
            self.assertIs(pol.export_when_full, False, repr(off))
            self.assertIs(pol.prepeak_topup_enabled, False, repr(off))

    def test_a_switch_written_as_the_word_true_is_on(self):
        for on in ("true", "TRUE", "yes", "on", "1", 1, True):
            pol, _ = self._loaded(export_when_full=on)
            self.assertIs(pol.export_when_full, True, repr(on))

    def test_a_switch_that_is_neither_keeps_its_default_and_says_so(self):
        for junk in ("maybe", "", 2, None, [], {"on": True}, 0.5):
            pol, said = self._loaded(export_when_full=junk, prepeak_topup_enabled=junk)
            self.assertIs(pol.export_when_full, False, repr(junk))
            self.assertIs(pol.prepeak_topup_enabled, True, repr(junk))
            self.assertIn("'export_when_full' must be true or false", said)
            self.assertIn("keeping the default False", said)

    def test_numbers_are_not_touched_by_the_switch_reader(self):
        pol, _ = self._loaded(reserve_floor_pct=1, battery_capacity_kwh=17.5)
        self.assertEqual((pol.reserve_floor_pct, pol.battery_capacity_kwh), (1, 17.5))


class NextPeakStart(unittest.TestCase):
    def setUp(self):
        self.plan = RatePlan()  # peak 17-20

    def test_before_peak_today(self):
        self.assertEqual(self.plan.next_peak_start(at(10, 30)), at(17, 0))

    def test_after_peak_rolls_to_tomorrow(self):
        nxt = self.plan.next_peak_start(at(22, 0))
        self.assertEqual((nxt.hour, nxt.minute), (17, 0))
        self.assertEqual(nxt.day, at(22).day + 1)

    def test_during_peak_returns_current_start(self):
        self.assertEqual(self.plan.next_peak_start(at(18, 0)), at(17, 0))


class PrePeakTopUp(unittest.TestCase):
    def setUp(self):
        self.plan, self.pol = RatePlan(), Policy()

    def test_charge_hours_scales_with_deficit(self):
        # 37% -> 95% deficit is bigger than 80% -> 95%.
        big = estimated_charge_hours(self.pol, 37, 95)
        small = estimated_charge_hours(self.pol, 80, 95)
        self.assertGreater(big, small)
        self.assertEqual(estimated_charge_hours(self.pol, 95, 95), 0.0)

    def test_not_due_early_when_pv_has_time(self):
        # Low SOC but very early morning: plenty of time before the peak start -> wait for PV.
        due, latest = prepeak_topup_due(at(6, 0), self.plan, self.pol, 37)
        self.assertFalse(due)
        self.assertIsNotNone(latest)
        self.assertLess(latest.hour, 17)   # latest-start is before peak

    def test_due_when_deadline_reached(self):
        # Just after the computed latest-start, with SOC still low -> due.
        _, latest = prepeak_topup_due(at(0, 0), self.plan, self.pol, 37)
        due_at_latest, _ = prepeak_topup_due(latest, self.plan, self.pol, 37)
        self.assertTrue(due_at_latest)

    def test_not_due_when_already_full(self):
        due, _ = prepeak_topup_due(at(15, 0), self.plan, self.pol, 95)
        self.assertFalse(due)

    def test_prepeak_mode_grid_charges_to_full_target(self):
        # Past the deadline with a low SOC we must be topping up.
        d = decide(at(15, 30), telem(40), self.plan, self.pol, ExternalSignals())
        self.assertEqual(d.mode, "PREPEAK_TOPUP")
        self.assertEqual(d.config["ACDCForceCHGEN"], 1)
        self.assertEqual(d.config["ForceGridStopCHG_SOC"], int(self.pol.full_target_pct * PCT))

    def test_topup_disabled(self):
        pol = Policy(prepeak_topup_enabled=False)
        d = decide(at(16, 30), telem(40), self.plan, pol, ExternalSignals())
        self.assertEqual(d.mode, "OFFPEAK_SOLAR")

    def test_peak_need_sizes_the_topup_with_the_toggle_off(self):
        pol = Policy(prepeak_topup_enabled=False, topup_to_peak_need=True,
                     reserve_floor_pct=20.0, peak_target_floor_pct=20.0, battery_capacity_kwh=20.0)
        # 8 kWh of a 20 kWh pack is 40 points over the 20% floor: charge to 60%, not 95%
        d = decide(at(16, 30), telem(40), self.plan, pol, ExternalSignals(peak_need_kwh=8.0))
        self.assertEqual(d.mode, "PREPEAK_TOPUP")
        self.assertEqual(d.config["ForceGridStopCHG_SOC"], 600)
        self.assertEqual(d.config["ForceGridCHG_SOC"], 600)

    def test_peak_need_is_capped_at_the_ceiling(self):
        pol = Policy(prepeak_topup_enabled=False, topup_to_peak_need=True, battery_capacity_kwh=20.0)
        d = decide(at(16, 30), telem(40), self.plan, pol, ExternalSignals(peak_need_kwh=50.0))
        self.assertEqual(d.config["ForceGridStopCHG_SOC"], int(pol.full_target_pct * PCT))

    def test_a_pack_already_above_the_need_buys_nothing(self):
        pol = Policy(prepeak_topup_enabled=False, topup_to_peak_need=True,
                     reserve_floor_pct=20.0, peak_target_floor_pct=20.0, battery_capacity_kwh=20.0)
        d = decide(at(16, 30), telem(70), self.plan, pol, ExternalSignals(peak_need_kwh=8.0))
        self.assertEqual(d.mode, "OFFPEAK_SOLAR")

    def test_no_forecast_or_switch_off_means_no_grid_charge(self):
        on = Policy(prepeak_topup_enabled=False, topup_to_peak_need=True)
        off = Policy(prepeak_topup_enabled=False)
        self.assertEqual(decide(at(16, 30), telem(40), self.plan, on,
                                ExternalSignals()).mode, "OFFPEAK_SOLAR")
        self.assertEqual(decide(at(16, 30), telem(40), self.plan, off,
                                ExternalSignals(peak_need_kwh=18.0)).mode, "OFFPEAK_SOLAR")

    def test_need_based_topup_still_waits_for_pv_and_never_charges_in_peak(self):
        pol = Policy(prepeak_topup_enabled=False, topup_to_peak_need=True)
        ext = ExternalSignals(peak_need_kwh=18.0)
        self.assertEqual(decide(at(8, 0), telem(13), self.plan, pol, ext).mode, "OFFPEAK_SOLAR")
        peak = decide(at(17, 0), telem(40), self.plan, pol, ext)
        self.assertEqual(peak.mode, "PEAK")
        self.assertEqual(peak.config["ACDCForceCHGEN"], 0)


class FillOverride(unittest.TestCase):
    def setUp(self):
        self.plan, self.pol = RatePlan(), Policy()

    def test_fill_now_charges_even_during_peak(self):
        st = BridgeState(fill_active=True, fill_mode="now", fill_target_pct=95)
        d = decide(at(18, 0), telem(50), self.plan, self.pol, ExternalSignals(), st)
        self.assertEqual(d.mode, "FILL_NOW")
        self.assertEqual(d.config["ACDCForceCHGEN"], 1)
        self.assertEqual(d.config.get("FillUp"), 1)
        self.assertTrue(d.state.fill_active)   # still armed until target reached

    def test_fill_offpeak_defers_during_peak(self):
        st = BridgeState(fill_active=True, fill_mode="offpeak", fill_target_pct=95)
        d = decide(at(18, 0), telem(50), self.plan, self.pol, ExternalSignals(), st)
        self.assertEqual(d.mode, "PEAK")           # deferred
        self.assertTrue(d.state.fill_active)       # stays armed
        self.assertEqual(d.config["ACDCForceCHGEN"], 0)

    def test_fill_offpeak_charges_off_peak(self):
        st = BridgeState(fill_active=True, fill_mode="offpeak", fill_target_pct=95)
        d = decide(at(12, 0), telem(50), self.plan, self.pol, ExternalSignals(), st)
        self.assertEqual(d.mode, "FILL_OFFPEAK")
        self.assertEqual(d.config["ACDCForceCHGEN"], 1)

    def test_fill_clears_one_and_done_at_target(self):
        st = BridgeState(fill_active=True, fill_mode="now", fill_target_pct=95)
        d = decide(at(12, 0), telem(95), self.plan, self.pol, ExternalSignals(), st)
        self.assertFalse(d.state.fill_active)      # reached target -> disarmed
        self.assertNotIn(d.mode, ("FILL_NOW", "FILL_OFFPEAK"))

    def test_state_roundtrip(self):
        import tempfile
        st = BridgeState(fill_active=True, fill_mode="offpeak", fill_target_pct=90)
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        save_state(path, st)
        got = load_state(path)
        self.assertEqual(got, st)

    def test_load_state_missing_returns_default(self):
        self.assertEqual(load_state(None), BridgeState())


class RunLoop(unittest.TestCase):
    @staticmethod
    def _run_quiet(*a, **k):
        with contextlib.redirect_stdout(io.StringIO()):
            return run(*a, **k)

    def test_once_returns_decision_and_applies(self):
        client = open_simulator(soc_pct=90.0)
        d = self._run_quiet(client, RatePlan(), Policy(), once=True)
        self.assertIsInstance(d, Decision)
        # The simulated device should have received the decided settings.
        writes = [c for c in client.driver.calls if c[0] == "write_settings"]
        self.assertTrue(writes, "run(once=True) should have applied a config")

    def test_once_true_terminates(self):
        # Regression: __main__ used to force once=True always; run(once=True) must
        # return rather than loop forever. (If this hangs, the loop guard is broken.)
        d = self._run_quiet(open_simulator(), RatePlan(), Policy(), once=True)
        self.assertIsNotNone(d)

    def test_run_persists_fill_autoclear(self):
        # The loop (not the preview) must persist FILL auto-clear to the state file.
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        save_state(path, BridgeState(fill_active=True, fill_mode="now", fill_target_pct=95))
        # The simulation reports 95% -> at/above target -> FILL should clear and persist.
        self._run_quiet(open_simulator(soc_pct=95.0), RatePlan(), Policy(), once=True,
                        state_path=path)
        self.assertFalse(load_state(path).fill_active)


class FillOnlyControl(unittest.TestCase):
    """The manual-FILL controller: only ever grid-charge ON (to target) / OFF."""
    def setUp(self):
        from solar_follower.adaptive.engine import fill_step
        self.fill_step = fill_step

    def _pol(self):
        return Policy(grid_charge_emergency_pct=29.0)

    def test_idle_when_not_armed(self):
        cfg, ns, _ = self.fill_step(50, False, BridgeState(fill_active=False), self._pol())
        self.assertIsNone(cfg)

    def test_charges_to_target_when_below(self):
        cfg, ns, _ = self.fill_step(50, False, BridgeState(fill_active=True, fill_mode="now",
                                                           fill_target_pct=95), self._pol())
        self.assertEqual(cfg["ACDCForceCHGEN"], 1)               # grid charging ON
        self.assertEqual(cfg["ForceGridStopCHG_SOC"], int(95 * PCT))
        self.assertTrue(ns.fill_active)

    def test_completes_and_turns_grid_off_at_target(self):
        cfg, ns, _ = self.fill_step(95, False, BridgeState(fill_active=True, fill_mode="now",
                                                           fill_target_pct=95), self._pol())
        self.assertEqual(cfg["ACDCForceCHGEN"], 0)               # grid charging OFF
        self.assertFalse(ns.fill_active)                          # one-and-done

    def test_completion_restores_emergency_window(self):
        # The FILL must NOT leave ForceGridCHG/StopCHG at the target (that caused the
        # unit to auto-top-up around the target). They revert to the rescue threshold.
        cfg, _ns, _ = self.fill_step(95, False, BridgeState(fill_active=True, fill_mode="now",
                                                            fill_target_pct=95), self._pol())
        self.assertEqual(cfg["ForceGridCHG_SOC"], int(29 * PCT))
        self.assertEqual(cfg["ForceGridStopCHG_SOC"], int(32 * PCT))

    def test_now_mode_charges_even_during_peak(self):
        cfg, _ns, _ = self.fill_step(50, True, BridgeState(fill_active=True, fill_mode="now",
                                                           fill_target_pct=95), self._pol())
        self.assertEqual(cfg["ACDCForceCHGEN"], 1)

    def test_offpeak_mode_holds_during_peak(self):
        cfg, ns, note = self.fill_step(50, True, BridgeState(fill_active=True, fill_mode="offpeak",
                                                             fill_target_pct=95), self._pol())
        self.assertIsNone(cfg)                                    # no write while peak
        self.assertTrue(ns.fill_active)                           # stays armed
        self.assertIn("holding", note)

    def test_offpeak_mode_charges_outside_peak(self):
        cfg, _ns, _ = self.fill_step(50, False, BridgeState(fill_active=True, fill_mode="offpeak",
                                                            fill_target_pct=95), self._pol())
        self.assertEqual(cfg["ACDCForceCHGEN"], 1)

    def test_fill_loop_writes_only_in_fill_modes(self):
        # run_fill_only(once) against the simulation must NOT write when no FILL is armed.
        from solar_follower.adaptive.engine import run_fill_only
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        save_state(path, BridgeState(fill_active=False))
        client = open_simulator(soc_pct=50.0)
        cfg, _st, _note = run_fill_only(client, RatePlan(), Policy(), once=True, state_path=path)
        self.assertIsNone(cfg)
        self.assertEqual([c for c in client.driver.calls if c[0] == "write_settings"], [])


class PeakFloorStatePersistence(unittest.TestCase):
    """The slider override must survive a save/load round-trip and drive the helpers."""
    def setUp(self):
        import tempfile
        self.path = os.path.join(tempfile.mkdtemp(), "s.json")
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "homekit"))

    def test_bridge_state_persists_override(self):
        save_state(self.path, BridgeState(peak_floor_override_pct=42.0))
        self.assertEqual(load_state(self.path).peak_floor_override_pct, 42.0)

    def test_default_override_is_none(self):
        self.assertIsNone(BridgeState().peak_floor_override_pct)

    def test_homekit_helpers_round_trip(self):
        from pomcube_homekit import set_peak_floor, get_peak_floor
        self.assertIsNone(get_peak_floor(self.path))     # unset -> None
        set_peak_floor(self.path, 60)
        self.assertEqual(get_peak_floor(self.path), 60.0)
        set_peak_floor(self.path, None)                  # Off clears it
        self.assertIsNone(get_peak_floor(self.path))

    def test_helpers_preserve_other_state(self):
        from pomcube_homekit import set_peak_floor
        save_state(self.path, BridgeState(fill_active=True, fill_mode="offpeak",
                                          fill_target_pct=90.0))
        set_peak_floor(self.path, 45)
        st = load_state(self.path)
        self.assertTrue(st.fill_active)                  # FILL untouched
        self.assertEqual(st.fill_mode, "offpeak")
        self.assertEqual(st.peak_floor_override_pct, 45.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
