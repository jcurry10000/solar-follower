"""The fake driver passes the driver conformance suite, which shows the suite itself is
satisfiable and gives contributors a reference to compare their driver with."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
from conformance.driver_suite import DriverConformance  # noqa: E402
from solar_follower.drivers.fake import FakeDriver  # noqa: E402


class FakeDevice:
    """The test double for the fake driver: the fake driver is its own device."""
    def __init__(self):
        self.t = 1_900_000_000.0
        self.driver = FakeDriver({}, clock=self.clock)

    def clock(self):
        return self.t

    def advance(self, s):
        self.t += s

    def set_state(self, soc_pct, pv_w, load_w, battery_w=None):
        self.driver.soc_pct = soc_pct
        self.driver.pv_w = lambda ts: pv_w
        self.driver.load_w = lambda ts: load_w

    def offline(self, on=True):
        self.driver.offline(on)

    def drop_next_ack(self, n=1):
        self.driver.drop_next_ack(n)

    def lose_next_write(self, n=1):
        self.driver.lose_next_write(n)

    def refuse_next_write(self, n=1):
        self.driver.refuse_next_write(n)

    def echo_stale_window(self, on=True):
        self.driver.echo_stale_window(on)

    def writes(self):
        return sum(1 for c in self.driver.calls if c[0] in
                   ("write_settings", "create_hold", "modify_hold", "release_hold"))


class FakeDriverConforms(DriverConformance, unittest.TestCase):
    def make(self):
        d = FakeDevice()
        return d.driver, d


class Registry(unittest.TestCase):
    def test_the_builtin_drivers_are_listed(self):
        from solar_follower import drivers
        self.assertIn("pomcube", drivers.available())
        self.assertIn("fake", drivers.available())

    def test_an_unknown_name_lists_the_available_ones(self):
        from solar_follower import drivers
        with self.assertRaisesRegex(ValueError, "available: .*fake"):
            drivers.driver_class("no-such-driver")

    def test_selection_order(self):
        from unittest import mock
        from solar_follower import drivers
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SOLAR_FOLLOWER_DRIVER", None)
            self.assertEqual(drivers.selected_name({}), "pomcube")
            self.assertEqual(drivers.selected_name({"SOLAR_FOLLOWER_DRIVER": "fake"}), "fake")
            os.environ["SOLAR_FOLLOWER_DRIVER"] = "fake"
            self.assertEqual(drivers.selected_name({"SOLAR_FOLLOWER_DRIVER": "x"}), "fake")
            self.assertEqual(drivers.selected_name({}, cli="pomcube"), "pomcube")

    def test_the_template_is_a_driver_and_is_not_registered(self):
        from solar_follower import drivers
        from solar_follower.drivers import _template
        from solar_follower.drivers.base import DeviceDriver, validate_driver_class
        self.assertTrue(issubclass(_template.TemplateDriver, DeviceDriver))
        self.assertNotIn("template", drivers.available())
        from solar_follower.drivers.base import Capability
        # Its methods are still stubs, so even its one capability is refused...
        with self.assertRaises(ValueError) as e:
            validate_driver_class(_template.TemplateDriver)
        self.assertIn("template's stub", str(e.exception))

        # ...until the stub is replaced.
        class Mine(_template.TemplateDriver):
            NAME = "mine"

            def read_status(self):
                raise NotImplementedError
        validate_driver_class(Mine)

        class Lying(Mine):
            NAME = "lying"
            CAPABILITIES = frozenset(Mine.CAPABILITIES | {Capability.READ_SETTINGS})
        with self.assertRaises(ValueError):
            validate_driver_class(Lying)

    def test_an_impossible_capability_set_is_refused(self):
        from solar_follower.drivers.base import Capability, validate_driver_class
        class Bad(FakeDriver):
            CAPABILITIES = frozenset({Capability.READ_STATUS, Capability.SOC_THRESHOLDS})
        with self.assertRaises(ValueError):
            validate_driver_class(Bad)


if __name__ == "__main__":
    unittest.main()
