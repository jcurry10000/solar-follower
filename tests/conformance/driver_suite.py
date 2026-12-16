"""Checks that every driver must pass, whatever device it speaks to.

Use it by writing a test case that inherits from `DriverConformance` and from
`unittest.TestCase`, and that implements `make()`:

    class MyDriverConforms(DriverConformance, unittest.TestCase):
        def make(self):
            return driver, device

`driver` is the driver under test. `device` is a test double for the hardware that the
driver talks to, with these methods:

    set_state(soc_pct, pv_w, load_w, battery_w)   what the next status read reports
    advance(seconds)                               move the clock on
    clock()                                        the current time
    offline(on)                                    the device stops answering
    drop_next_ack(n), lose_next_write(n), refuse_next_write(n)
    echo_stale_window(on)                          a hold modification keeps its old window
    writes()                                       how many write transactions were sent

A double whose device cannot refuse a write may leave out `refuse_next_write`; the check
that needs it is then skipped. Checks for capabilities the driver does not declare are
skipped too.
"""
import socket
from unittest import mock

from solar_follower.drivers.base import (
    BOOL_SETTINGS, PERCENT_SETTINGS, Capability, DeviceUnavailable, NoAckError, Setting,
    UnsupportedSetting, WorkMode, WriteRefused, validate_driver_class)


class DriverConformance:
    def make(self):
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        self.driver, self.device = self.make()
        self.codec = self.driver.codec

    def need(self, *caps):
        missing = [c for c in caps if c not in self.driver.CAPABILITIES]
        if missing:
            self.skipTest("driver lacks " + ", ".join(c.value for c in missing))

    # ---- every driver --------------------------------------------------------------------
    def test_capabilities_are_valid(self):
        validate_driver_class(type(self.driver))
        self.assertIn(Capability.READ_STATUS, self.driver.CAPABILITIES)

    def test_building_the_driver_makes_no_network_call(self):
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network")):
            self.make()

    def _check_snapshot(self, s, want_sign):
        self.assertGreaterEqual(s.soc_pct, 0.0)
        self.assertLessEqual(s.soc_pct, 100.0)
        self.assertLess(abs(s.ts - self.device.clock()), 5.0)
        if want_sign > 0:
            self.assertGreater(s.battery_w, 0.0, "a discharging pack must read positive")
        else:
            self.assertLess(s.battery_w, 0.0, "a charging pack must read negative")
        if None not in (s.pv_w, s.load_w, s.grid_w, s.battery_w):
            supply = s.pv_w + s.battery_w + s.grid_w
            self.assertLessEqual(abs(supply - s.load_w), max(100.0, 0.05 * abs(s.load_w)),
                                 "load must equal PV + battery + grid")

    def test_status_reads_carry_the_sign_conventions(self):
        self.device.set_state(soc_pct=60.0, pv_w=0.0, load_w=800.0, battery_w=800.0)
        self._check_snapshot(self.driver.read_status(), +1)
        self.device.set_state(soc_pct=60.0, pv_w=3000.0, load_w=500.0, battery_w=-2500.0)
        self._check_snapshot(self.driver.read_status(), -1)

    def test_status_converts_to_telemetry(self):
        self.device.set_state(soc_pct=42.0, pv_w=0.0, load_w=800.0, battery_w=800.0)
        t = self.driver.read_status().to_telemetry()
        self.assertAlmostEqual(t.soc_pct, 42.0, delta=0.1)

    def test_an_offline_device_raises_rather_than_reporting_zero(self):
        self.device.offline(True)
        with self.assertRaises(DeviceUnavailable):
            self.driver.read_status()

    # ---- the codec -----------------------------------------------------------------------
    def test_codec_round_trips_every_supported_setting(self):
        sup = self.codec.SUPPORTED
        for s in PERCENT_SETTINGS & sup:
            for i in range(0, 2001):
                v = i * 0.05
                q = self.codec.quantize(s, v)
                self.assertEqual(self.codec.decode(self.codec.encode({s: v}))[s], q)
                self.assertEqual(self.codec.quantize(s, q), q)
                self.assertLessEqual(abs(q - v), 0.1 + 1e-9, (s, v, q))
        for s in BOOL_SETTINGS & sup:
            for v in (True, False):
                self.assertEqual(self.codec.quantize(s, v), v)
        for s in {Setting.PACK_MAX_DISCHARGE_W} & sup:
            for v in range(0, 20001, 7):
                self.assertEqual(self.codec.quantize(s, v), v)
        if Setting.WORK_MODE in sup:
            for m in WorkMode:
                self.assertEqual(self.codec.quantize(Setting.WORK_MODE, m), m)

    def test_codec_keeps_order_and_never_writes_a_bool(self):
        sup = [s for s in Setting if s in self.codec.SUPPORTED
               and s not in (Setting.DEVICE_ZONE_NAME, Setting.PACK_MAX_CHARGE_W)]
        vals = {s: (True if s in BOOL_SETTINGS else WorkMode.SELF_CONSUMPTION
                    if s is Setting.WORK_MODE else 1 if s is Setting.DEVICE_UTC_OFFSET_H
                    else 40.0) for s in sup}
        for order in (sup, list(reversed(sup))):
            native = self.codec.encode({s: vals[s] for s in order})
            keys = [k for s in order for k in self.codec.native_keys(s)]
            self.assertEqual(list(native), keys)
            self.assertFalse(any(isinstance(v, bool) for v in native.values()))

    def test_codec_refuses_a_setting_it_does_not_support(self):
        missing = [s for s in Setting if s not in self.codec.SUPPORTED]
        if not missing:
            self.skipTest("the codec supports every setting")
        with self.assertRaises(UnsupportedSetting):
            self.codec.encode({missing[0]: 1})

    # ---- settings writes -----------------------------------------------------------------
    def test_a_settings_write_reads_back(self):
        self.need(Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS)
        before = self.device.writes()
        self.driver.write_settings(self.codec.encode({Setting.DISCHARGE_FLOOR_PCT: 35.0}))
        self.assertEqual(self.device.writes(), before + 1, "one transaction per write")
        got = self.codec.decode(self.driver.read_settings())[Setting.DISCHARGE_FLOOR_PCT]
        self.assertEqual(got, self.codec.quantize(Setting.DISCHARGE_FLOOR_PCT, 35.0))

    def test_settings_read_back_in_exactly_the_written_form(self):
        # The controller writes only the fields whose read-back differs from what it wants.
        # A read-back in another form (a float for an int, a string for a number) differs on
        # every tick, and the device would be written every tick.
        self.need(Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS)
        want = {}
        for s in (Setting.DISCHARGE_FLOOR_PCT, Setting.AC_CHARGE_STOP_PCT,
                  Setting.GRID_CHARGE_ENABLED):
            if s in self.codec.SUPPORTED:
                want[s] = {Setting.GRID_CHARGE_ENABLED: False}.get(s, 35.0)
        patch = self.codec.encode(want)
        self.driver.write_settings(patch)
        got = self.driver.read_settings()
        for k, v in patch.items():
            self.assertIn(k, got)
            self.assertEqual((type(got[k]), got[k]), (type(v), v), k)

    def test_a_lost_acknowledgement_raises_no_ack(self):
        self.need(Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS)
        self.device.drop_next_ack(1)
        with self.assertRaises(NoAckError):
            self.driver.write_settings(self.codec.encode({Setting.DISCHARGE_FLOOR_PCT: 40.0}))

    def test_a_refusal_raises_write_refused(self):
        self.need(Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS)
        if not hasattr(self.device, "refuse_next_write"):
            self.skipTest("the double cannot refuse a write")
        self.device.refuse_next_write(1)
        with self.assertRaises(WriteRefused):
            self.driver.write_settings(self.codec.encode({Setting.DISCHARGE_FLOOR_PCT: 40.0}))

    def test_an_empty_patch_is_refused(self):
        self.need(Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS)
        with self.assertRaises(ValueError):
            self.driver.write_settings({})

    def test_work_mode_round_trips(self):
        self.need(Capability.READ_SETTINGS, Capability.WORK_MODE)
        for m in (WorkMode.EXPORT_SURPLUS, WorkMode.SELF_CONSUMPTION):
            self.device.advance(120)
            self.driver.write_settings(self.codec.encode({Setting.WORK_MODE: m}))
            self.assertEqual(self.codec.work_mode(self.driver.read_settings()), m)

    def test_a_stale_link_sends_no_write(self):
        fresh = self.driver.LIMITS.read_freshness_s
        if fresh is None:
            self.skipTest("the driver leaves read freshness to the safety gate")
        self.need(Capability.READ_SETTINGS, Capability.SOC_THRESHOLDS)
        self.device.offline(True)
        self.device.advance(fresh + 10)
        before = self.device.writes()
        with self.assertRaises(Exception):
            self.driver.write_settings(self.codec.encode({Setting.DISCHARGE_FLOOR_PCT: 40.0}))
        self.assertEqual(self.device.writes(), before)

    # ---- holds ---------------------------------------------------------------------------
    def _window(self, length=900):
        now = int(self.device.clock())
        return now, now + length

    def test_a_hold_is_created_verified_and_listed(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        a, b = self._window()
        ok, hid = self.driver.create_hold(a, b, 600)
        self.assertTrue(ok)
        self.assertIsNotNone(hid)
        h = self.driver.read_holds()[hid]
        self.assertEqual((h["start_ts"], h["end_ts"], h["watts"]), (a, b, 600))

    def test_a_create_whose_ack_was_lost_is_not_duplicated(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        self.device.drop_next_ack(1)
        a, b = self._window()
        ok, hid = self.driver.create_hold(a, b, 600)
        self.assertTrue(ok)
        self.assertEqual(len(self.driver.read_holds()), 1)

    def test_a_lost_create_is_unverified_but_still_has_an_id(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        self.device.lose_next_write(99)
        a, b = self._window()
        ok, hid = self.driver.create_hold(a, b, 600)
        self.assertFalse(ok)
        self.assertIsNotNone(hid)

    def test_a_modify_that_keeps_the_old_window_fails(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        a, b = self._window()
        ok, hid = self.driver.create_hold(a, b, 600)
        self.assertTrue(ok)
        self.device.advance(60)
        self.assertTrue(self.driver.modify_hold(hid, a, b, 900))
        self.device.echo_stale_window(True)
        self.device.advance(60)
        self.assertFalse(self.driver.modify_hold(hid, a, b + 900, 900))

    def test_release_is_idempotent(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        a, b = self._window()
        ok, hid = self.driver.create_hold(a, b, 600)
        self.device.advance(60)
        self.assertTrue(self.driver.release_hold(hid))
        self.device.advance(60)
        self.assertTrue(self.driver.release_hold(hid))
        self.assertNotIn(hid, self.driver.read_holds())

    def test_an_unreadable_hold_list_is_none_not_empty(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        self.device.offline(True)
        self.assertIsNone(self.driver.read_holds())

    def test_a_hold_ends_by_itself(self):
        self.need(Capability.AC_OUTPUT_HOLD)
        a, b = self._window(300)
        ok, hid = self.driver.create_hold(a, b, 600)
        self.assertTrue(ok)
        self.device.advance(400)
        self.assertNotIn(hid, self.driver.read_holds())
