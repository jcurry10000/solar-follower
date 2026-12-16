"""A Pomcube unit simulated at the level of one UDP request and reply.

`FakeUnit.install()` replaces `LocalControl._call_once`, so everything above it (the port
lock, the read retries, the write-freshness check, the slot verification, the clients and
the controller) runs unchanged. Each exchange is recorded as `[cmd, fields]`, where
`fields` is the JSON text of the fields the caller passed, in the caller's order. The
transport fields that `_call_once` itself adds (Cmd, DevId, DevCode, IP, Time, Timezone)
are not part of the record.

Every value here is invented. The DevCode is `PC-TEST-DEVCODE-1` and the address is in the
192.0.2.0/24 documentation range.
"""
import copy
import json
from unittest import mock

DEVCODE = "PC-TEST-DEVCODE-1"
HOST = "192.0.2.10"
TEST_ENV = {"POMCUBE_DEV_CODE": DEVCODE, "POMCUBE_LOCAL_IP": HOST}


def status_frame(soc_pct=50.0, pv_w=1000, load_w=800, grid_w=0, battery_p=-200):
    """A status frame in the unit's own units: SoC in 0.1 %, Battery.P + = charging."""
    return {"Bms": {"Soc": int(round(soc_pct * 10))}, "Battery": {"P": battery_p},
            "Solar": {"P": pv_w}, "Load": {"P": load_w},
            "Grid": {"P": grid_w, "V": 2300, "S": 1}}


def base_config():
    return {"ACDCForceCHGEN": 0, "ForceGridCHG_SOC": 150, "ForceGridStopCHG_SOC": 180,
            "ACDCStopCHGSOC": 300, "OnGridLoadDSGSOC": 1000, "OnGridLoadStopDSGSOC": 300,
            "LowBatterySoc": 200, "FillUp": 0, "DumpEnergy_En": 0, "Meter_En": 0,
            "BMSMaxDSGPower": 10000, "BMSMaxCHGPower": 5000, "TimeZone": 1,
            "Location": "Europe/Berlin"}


class FakeUnit:
    def __init__(self, status=None, config=None, timers=None):
        self.status = status if status is not None else status_frame()
        self.config = config if config is not None else base_config()
        self.timers = timers if timers is not None else {}
        self.record = []
        # Fault knobs. Each is a count of exchanges of that kind to affect.
        self.silent_reads = {}          # cmd -> how many of the next reads get no reply
        self.drop_ack = 0               # next N writes land but their ack is lost
        self.lose_write = 0             # next N writes are lost (no effect, no ack)
        self.stale_modify = 0           # next N timer Modifies keep the old window
        self.refuse_write = 0           # next N writes are answered with Ret 1
        self.offline = False            # no exchange is answered
        self.expire_timers = False      # a slot list read leaves out slots past EndTime

    def install(self, test):
        from solar_follower.drivers.pomcube import protocol as local
        unit = self

        def _call_once(lc, cmd, fields=None, timeout=None):
            return unit.exchange(cmd, fields)
        p = mock.patch.object(local.LocalControl, "_call_once", _call_once)
        p.start()
        test.addCleanup(p.stop)
        # The port lock file goes to a temp folder, never to the real data directory.
        import tempfile
        from types import SimpleNamespace
        lock_dir = tempfile.mkdtemp(prefix="solar-follower-test-lock-")
        import shutil
        test.addCleanup(shutil.rmtree, lock_dir, True)
        real = local._portlock

        def hold(name, **kw):
            kw.setdefault("lock_dir", lock_dir)
            return real.hold(name, **kw)
        p = mock.patch.object(local, "_portlock", SimpleNamespace(hold=hold))
        p.start()
        test.addCleanup(p.stop)
        return self

    def note(self, *item):
        self.record.append(list(item))

    def exchange(self, cmd, fields):
        self.record.append([cmd, json.dumps(fields or {}, separators=(",", ":"))])
        if self.offline:
            return None
        if cmd in (100, 110, 136) and self.silent_reads.get(cmd, 0) > 0:
            self.silent_reads[cmd] -= 1
            return None
        if cmd == 100:
            return dict(copy.deepcopy(self.status), Cmd=100, DevCode=DEVCODE)
        if cmd == 110:
            return dict(copy.deepcopy(self.config), Cmd=110, DevCode=DEVCODE)
        if cmd == 136:
            if self.expire_timers:
                import time
                now = time.time()
                for tid in [k for k, v in self.timers.items()
                            if v.get("EndTime") is not None and v["EndTime"] <= now]:
                    del self.timers[tid]
            return {"Cmd": 136, "DevCode": DEVCODE, "Rept": [copy.deepcopy(self.timers)]}
        if cmd in (130, 135):
            if self.lose_write > 0:
                self.lose_write -= 1
                return None
            if self.refuse_write > 0:
                self.refuse_write -= 1
                return {"Cmd": cmd, "Ret": 1, "DevCode": DEVCODE}
            if cmd == 130:
                self.config.update(fields or {})
            else:
                self._timer_write(fields or {})
            if self.drop_ack > 0:
                self.drop_ack -= 1
                return None
            return {"Cmd": cmd, "Ret": 0, "DevCode": DEVCODE}
        return None

    def _timer_write(self, fields):
        rept = fields.get("Rept") or {}
        listing = rept.get("List") or {}
        for tid in rept.get("Delete") or []:
            self.timers.pop(str(tid), None)
        for tid in rept.get("Create") or []:
            t = listing.get(tid) or {}
            self.timers[str(tid)] = {k: t.get(k) for k in
                                     ("StartTime", "EndTime", "Power", "Week", "Valid")}
        for tid in rept.get("Modify") or []:
            if str(tid) not in self.timers:
                continue
            t = listing.get(tid) or {}
            if self.stale_modify > 0:
                self.stale_modify -= 1
                self.timers[str(tid)]["Power"] = t.get("Power")
                continue
            self.timers[str(tid)].update({k: t.get(k) for k in
                                          ("StartTime", "EndTime", "Power")})
