"""The Pomcube driver passes the driver conformance suite against the UDP-level simulator,
and its codec matches the field values the strategies have always written."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
import _isolate  # noqa: F401,E402
from conformance.driver_suite import DriverConformance  # noqa: E402
from _fakeunit import FakeUnit, TEST_ENV, HOST, status_frame  # noqa: E402
from _frozen import FrozenClock  # noqa: E402
from unittest import mock  # noqa: E402
from solar_follower.common import ratelimit  # noqa: E402
from solar_follower.drivers.base import Setting, WorkMode  # noqa: E402
from solar_follower.drivers.pomcube.codec import PomcubeCodec, mode_name  # noqa: E402
from solar_follower.drivers.pomcube.driver import PomcubeDriver  # noqa: E402


class PomcubeDevice:
    def __init__(self, test):
        self.clk = FrozenClock(1_900_000_000).install(test)
        self.unit = FakeUnit().install(test)
        self.unit.expire_timers = True
        p = mock.patch.object(ratelimit, "check_and_record",
                              side_effect=AssertionError("the driver must not rate-limit "
                                                         "itself; the gate does"))
        p.start()
        test.addCleanup(p.stop)
        p = mock.patch("builtins.print")
        p.start()
        test.addCleanup(p.stop)

    def clock(self):
        return self.clk.t

    def advance(self, s):
        self.clk.advance(s)

    def set_state(self, soc_pct, pv_w, load_w, battery_w):
        self.unit.status = status_frame(soc_pct=soc_pct, pv_w=pv_w, load_w=load_w,
                                        grid_w=load_w - pv_w - battery_w, battery_p=-battery_w)

    def offline(self, on=True):
        self.unit.offline = bool(on)

    def drop_next_ack(self, n=1):
        self.unit.drop_ack += n

    def lose_next_write(self, n=1):
        self.unit.lose_write += n

    def refuse_next_write(self, n=1):
        self.unit.refuse_write += n

    def echo_stale_window(self, on=True):
        self.unit.stale_modify = 99 if on else 0

    def writes(self):
        return sum(1 for e in self.unit.record if e[0] in (130, 135))


class PomcubeDriverConforms(DriverConformance, unittest.TestCase):
    def make(self):
        if not hasattr(self, "_dev"):
            self._dev = PomcubeDevice(self)
        return PomcubeDriver(dict(TEST_ENV), host=HOST), self._dev


class PomcubeCodecValues(unittest.TestCase):
    c = PomcubeCodec()

    def test_percentages_are_tenths_exactly_as_the_strategies_wrote_them(self):
        for n in range(0, 1001):
            v = n / 10
            self.assertEqual(self.c.encode({Setting.DISCHARGE_FLOOR_PCT: v}),
                             {"OnGridLoadStopDSGSOC": int(v * 10)})
            self.assertEqual(self.c.decode({"OnGridLoadStopDSGSOC": n})[
                Setting.DISCHARGE_FLOOR_PCT] * 10, n)
        for x in (12.5, 37.25, 41.7, 66.6, 91.9, 0.3, 14.9999):
            self.assertEqual(self.c.encode({Setting.GRID_CHARGE_START_BELOW_PCT: x}),
                             {"ForceGridCHG_SOC": int(x * 10)})

    def test_encode_keeps_the_callers_order(self):
        got = self.c.encode({Setting.GRID_CHARGE_ENABLED: False,
                             Setting.GRID_CHARGE_START_BELOW_PCT: 15.0,
                             Setting.GRID_CHARGE_STOP_AT_PCT: 18.0,
                             Setting.AC_CHARGE_STOP_PCT: 30.0,
                             Setting.LOW_ALARM_PCT: 20.0})
        self.assertEqual(list(got.items()), [("ACDCForceCHGEN", 0), ("ForceGridCHG_SOC", 150),
                                             ("ForceGridStopCHG_SOC", 180),
                                             ("ACDCStopCHGSOC", 300), ("LowBatterySoc", 200)])

    def test_work_mode(self):
        self.assertEqual(self.c.encode({Setting.WORK_MODE: WorkMode.SELF_CONSUMPTION}),
                         {"DumpEnergy_En": 0, "Meter_En": 0})
        self.assertEqual(self.c.encode({Setting.WORK_MODE: WorkMode.EXPORT_SURPLUS}),
                         {"DumpEnergy_En": 1, "Meter_En": 1})
        self.assertIsNone(self.c.work_mode({"DumpEnergy_En": 0, "Meter_En": 1}))
        self.assertIsNone(self.c.work_mode({"DumpEnergy_En": 1, "Meter_En": 0}))
        self.assertIsNone(self.c.work_mode(None))
        for pair, label in (((0, 0), "SELF_SUFFICIENCY"), ((1, 1), "EXCESS_SOLAR_TO_GRID"),
                            ((0, 1), "METER_ZERO?"), ((1, 0), "MIXED?")):
            cfg = {"DumpEnergy_En": pair[0], "Meter_En": pair[1]}
            self.assertEqual(self.c.work_mode_label(cfg), label)
            self.assertEqual(mode_name(cfg), label)
        self.assertEqual(self.c.work_mode_label({}), "UNKNOWN")
        self.assertEqual(self.c.work_mode_label({"DumpEnergy_En": "x", "Meter_En": 0}),
                         "UNKNOWN")

    def test_watts_hours_and_flags(self):
        self.assertEqual(self.c.encode({Setting.PACK_MAX_DISCHARGE_W: 4000.0}),
                         {"BMSMaxDSGPower": 4000})
        self.assertEqual(self.c.encode({Setting.DEVICE_UTC_OFFSET_H: 2}), {"TimeZone": 2})
        self.assertEqual(self.c.encode({Setting.MANUAL_FILL_FLAG: True}), {"FillUp": 1})

    def test_the_snapshot_matches_the_old_telemetry_mapping(self):
        st = status_frame(soc_pct=55.5, pv_w=0, load_w=700, grid_w=0, battery_p=-385)
        t = self.c.snapshot(st, 1.0).to_telemetry()
        self.assertEqual((t.soc_pct, t.grid_w, t.solar_w, t.load_w, t.battery_w),
                         (555 * 0.1, 0.0, 0.0, 700, 385))
        with self.assertRaises(ValueError):
            self.c.snapshot({"Battery": {"P": 1}}, 1.0)


if __name__ == "__main__":
    unittest.main()
