"""The strategy's output, pinned: every field, its value, its type and its order.

`engine.decide()`, `lp_live.intent_to_cfg()`, `engine._grid_off()` and
`engine.fill_step()` are run over a fixed grid of times, states of charge, policies,
signals and saved states. The full ordered output (mode, reason, each config field with the
repr of its value, and the next state) is hashed with SHA-256. The digest and the count were
recorded once, on the code as it was before the driver interface existed, and are stored in
`fixtures/engine_golden.json` together with a small readable sample for diagnosis.

The fixture is never regenerated. `ENGINE_GOLDEN_REGEN=1` writes it only when it does not
exist yet.
"""
import dataclasses, datetime as dt, hashlib, json, os, sys, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

# ---- the parts of the harness that follow the code's layout --------------------------------
from solar_follower.adaptive import engine, lp_live  # noqa: E402
from solar_follower.adaptive.policy import Policy, BridgeState  # noqa: E402
from solar_follower.common.rateplan import load_tariff  # noqa: E402
from solar_follower.common.readings import Telemetry  # noqa: E402


def decision_config(d):
    """The native config a Decision asks for."""
    return d.config


def lp_config(intent, soc, plan_kwh, pol):
    return lp_live.intent_to_cfg(intent, soc, plan_kwh, pol)


def grid_off(pol):
    return engine._grid_off(pol)
# ---------------------------------------------------------------------------------------------

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "engine_golden.json")
TARIFF = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")

POLICIES = [
    Policy(),
    Policy(reserve_floor_pct=27.5, peak_target_floor_pct=33.3, low_alarm_pct=12.5,
           grid_charge_emergency_pct=11.1, safety_soc_pct=7.7, full_target_pct=92.5),
    Policy(prepeak_topup_enabled=False, ev_hold_battery_offpeak=True),
    Policy(topup_to_peak_need=True, prepeak_topup_enabled=False, safety_soc_pct=0.0,
           reserve_floor_pct=20.0),
]


def _signals():
    return [
        engine.ExternalSignals(),
        engine.ExternalSignals(hvac_running=True, solar_forecast_kwh_today=1.0),
        engine.ExternalSignals(ev_charging_w=7000.0),
        engine.ExternalSignals(peak_need_kwh=6.0, tmax_f_today=95.0),
        engine.ExternalSignals(hvac_expected_soon=True, topup_override_pct=98.0),
    ]


STATES = [
    None,
    BridgeState(fill_active=True, fill_mode="now", fill_target_pct=92.5),
    BridgeState(fill_active=True, fill_mode="offpeak", fill_target_pct=88.0),
    BridgeState(peak_floor_override_pct=44.4),
]
SOCS = [0.0, 5.0, 12.5, 20.0, 29.9, 30.0, 37.25, 41.7, 50.0, 66.6, 80.0, 88.0, 91.9, 95.0, 100.0]
TIMES = [(0, 0), (6, 0), (12, 0), (14, 0), (15, 0), (16, 0), (16, 40), (17, 0), (18, 30),
         (19, 59), (20, 0), (23, 0)]
DAYS = [(2027, 1, 12), (2027, 1, 16), (2027, 7, 13), (2027, 7, 17)]


def _state(s):
    return None if s is None else dataclasses.asdict(s)


def _pairs(cfg):
    return [[k, repr(v)] for k, v in cfg.items()]


def records():
    tariff = load_tariff(TARIFF)
    out = []
    for day in DAYS:
        for hh, mm in TIMES:
            now = dt.datetime(*day, hh, mm)
            plan = tariff.to_rateplan(now)
            for pi, pol in enumerate(POLICIES):
                for si, ext in enumerate(_signals()):
                    for ti, st in enumerate(STATES):
                        for soc in SOCS:
                            t = Telemetry(soc_pct=soc, grid_w=0.0, solar_w=500.0, load_w=700.0,
                                          battery_w=200.0, status=0)
                            stc = None if st is None else dataclasses.replace(st)
                            d = engine.decide(now, t, plan, pol, ext, stc)
                            out.append(["decide", now.isoformat(), pi, si, ti, soc, d.mode,
                                        d.reason, _pairs(decision_config(d)), _state(d.state)])
    for pi, pol in enumerate(POLICIES):
        for intent in ("GRID-CHARGE", "DISCHARGE", "PV-CHARGE", "HOLD", "OTHER"):
            for soc in SOCS:
                for plan_kwh in (None, 0.0, 3.3, 10.0, 25.0):
                    cfg, reason = lp_config(intent, soc, plan_kwh, pol)
                    out.append(["lp", pi, intent, soc, plan_kwh, reason, _pairs(cfg)])
        out.append(["grid_off", pi, _pairs(grid_off(pol))])
        for st in STATES[1:3]:
            for soc in SOCS:
                for peak in (False, True):
                    cfg, ns, note = engine.fill_step(soc, peak, dataclasses.replace(st), pol)
                    out.append(["fill", pi, soc, peak, note,
                                None if cfg is None else _pairs(cfg), _state(ns)])
    return out


def digest(recs):
    h = hashlib.sha256()
    for r in recs:
        h.update(json.dumps(r, separators=(",", ":")).encode())
        h.update(b"\n")
    return h.hexdigest()


class EngineGolden(unittest.TestCase):
    def setUp(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()

        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)

    def test_strategy_output_is_unchanged(self):
        recs = records()
        got = {"count": len(recs), "sha256": digest(recs)}
        if not os.path.exists(FIXTURE):
            if os.environ.get("ENGINE_GOLDEN_REGEN") != "1":
                self.fail("fixtures/engine_golden.json is missing")
            sample = recs[:: max(1, len(recs) // 150)]
            with open(FIXTURE, "w") as f:
                json.dump(dict(got, sample=sample), f, indent=1)
                f.write("\n")
        with open(FIXTURE) as f:
            want = json.load(f)
        if got != {"count": want["count"], "sha256": want["sha256"]}:
            # Name the first sampled record that differs, to make the failure readable.
            index = {json.dumps(r[:-2] if r[0] == "decide" else r[:5]): r for r in recs}
            for s in want["sample"]:
                key = json.dumps(s[:-2] if s[0] == "decide" else s[:5])
                if index.get(key) != s:
                    self.fail(f"first differing sampled record:\n want {s}\n got  "
                              f"{index.get(key)}")
        self.assertEqual(got["count"], want["count"])
        self.assertEqual(got["sha256"], want["sha256"])


if __name__ == "__main__":
    unittest.main()
