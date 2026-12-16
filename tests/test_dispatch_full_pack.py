"""A full pack must be a solvable state, not an impossible one. Needs scipy.

`full_target_pct` (95%) is a GRID-CHARGE setpoint. PV routinely pushes the pack past it
-- it can sit at 100% all afternoon -- and the LP was using it as a hard bound
on stored energy at the end of EVERY interval, including the first. With the pack above
the bound and a quiet house that cannot absorb the excess inside one 15-minute bucket
(export is capped at PV), the model had no feasible point and the whole horizon came back
INFEASIBLE on many live ticks of one day.
"""
import datetime as dt
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common.rateplan import load_tariff
from solar_follower.adaptive import dispatch
from solar_follower.adaptive.policy import load_policy

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")
POLICY = os.path.join(os.path.dirname(__file__), "fixtures", "policy.json")


def steps_for(load_kw, solar_kw, n=16, start=dt.datetime(2026, 9, 20, 17, 0)):
    return [dispatch.Step(ts=int((start + dt.timedelta(minutes=15 * i)).timestamp()),
                          dt_h=0.25, load_kw=load_kw, solar_kw=solar_kw)
            for i in range(n)]


@unittest.skipUnless(dispatch.HAVE_SOLVER, "scipy not installed")
class FullPackIsSolvable(unittest.TestCase):
    def setUp(self):
        self.pol = load_policy(POLICY)
        self.tariff = load_tariff(RATE)
        self.cap = self.pol.battery_capacity_kwh

    def solve_at(self, soc_pct, load_kw=0.55, solar_kw=0.65):
        return dispatch.solve(steps_for(load_kw, solar_kw), self.tariff, self.pol,
                              soc0_kwh=soc_pct / 100.0 * self.cap, pv_only_export=True)

    def test_a_full_pack_and_a_quiet_house_still_solves(self):
        """The exact live shape: SoC 100%, 0.55 kW load, a little sun."""
        self.assertEqual(self.solve_at(100.0).status, "optimal")

    def test_every_state_from_the_floor_to_full_solves(self):
        for soc in (100.0, 99.0, 97.0, 95.0, 80.0, 50.0, 25.0):
            with self.subTest(soc=soc):
                self.assertEqual(self.solve_at(soc).status, "optimal")

    def test_the_ceiling_still_forbids_charging_above_the_target(self):
        """Admitting the measured state must not become a licence to charge past it: with
        the pack below the target the LP may fill to 95%, and no further."""
        p = self.solve_at(50.0, load_kw=0.2, solar_kw=6.0)
        self.assertEqual(p.status, "optimal")
        ceiling = self.pol.full_target_pct / 100.0 * self.cap
        self.assertLessEqual(max(p.soc_kwh), ceiling + 1e-6,
                             "LP charged past the grid-charge target")

    def test_a_full_pack_is_never_asked_to_charge_further(self):
        p = self.solve_at(100.0, load_kw=0.55, solar_kw=0.65)
        self.assertEqual(p.status, "optimal")
        start = self.cap
        self.assertLessEqual(max(p.soc_kwh), start + 1e-6,
                             "LP charged a pack that was already full")


if __name__ == "__main__":
    unittest.main()
