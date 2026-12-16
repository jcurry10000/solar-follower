"""Write-on-change: the live controller must not re-send an unchanged config (each write
blips the unit's output), but must still re-assert a field the unit lost."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.adaptive import controller as C

T = {"ACDCForceCHGEN": 0, "ACDCStopCHGSOC": 300, "OnGridLoadStopDSGSOC": 300}


class ConfigDelta(unittest.TestCase):
    def test_in_sync_writes_nothing(self):
        unit = {"ACDCForceCHGEN": 0, "ACDCStopCHGSOC": 300.0, "OnGridLoadStopDSGSOC": 300,
                "BMSMaxDSGPower": 12500}
        self.assertEqual(C.config_delta(T, unit, None), {})

    def test_only_drifted_field_is_written(self):
        unit = {"ACDCForceCHGEN": 0, "ACDCStopCHGSOC": 200, "OnGridLoadStopDSGSOC": 300}
        self.assertEqual(C.config_delta(T, unit, dict(T)), {"ACDCStopCHGSOC": 300})

    def test_missing_field_on_unit_is_written(self):
        unit = {"ACDCForceCHGEN": 0, "ACDCStopCHGSOC": 300}
        self.assertEqual(C.config_delta(T, unit, None), {"OnGridLoadStopDSGSOC": 300})

    def test_failed_read_falls_back_to_last_applied(self):
        self.assertEqual(C.config_delta(T, None, dict(T)), {})
        last = dict(T, ACDCStopCHGSOC=200)
        self.assertEqual(C.config_delta(T, None, last), {"ACDCStopCHGSOC": 300})

    def test_no_reference_writes_everything(self):
        self.assertEqual(C.config_delta(T, None, {}), T)



class InSyncRecordsTheReference(unittest.TestCase):
    """An in-sync tick must remember what the unit holds, or a later dropped read undoes it.

    config_delta falls back to _last_applied when the config read fails. The in-sync path
    returns early, so if it does not populate _last_applied the fallback is empty -- and an
    empty reference means "write everything". Observed on one installation: a tick logged
    "in sync, no write", the next config read got no reply, and the controller re-sent all
    five fields.
    """
    def setUp(self):
        C._last_applied.clear()
        self.addCleanup(C._last_applied.clear)

    def test_empty_reference_writes_everything(self):
        cfg = {"LowBatterySoc": 200, "ACDCStopCHGSOC": 200}
        self.assertEqual(C.config_delta(cfg, None, {}), cfg)

    def test_recorded_reference_suppresses_the_resend(self):
        cfg = {"LowBatterySoc": 200, "ACDCStopCHGSOC": 200}
        C._last_applied.update(cfg)          # what the in-sync path now does
        self.assertEqual(C.config_delta(cfg, None, C._last_applied), {})

    def test_recorded_reference_still_lets_a_real_change_through(self):
        C._last_applied.update({"LowBatterySoc": 200, "ACDCStopCHGSOC": 200})
        changed = {"LowBatterySoc": 300, "ACDCStopCHGSOC": 200}
        self.assertEqual(C.config_delta(changed, None, C._last_applied),
                         {"LowBatterySoc": 300})

if __name__ == "__main__":
    unittest.main()
