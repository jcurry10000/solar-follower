"""Offline tests for the transport and collector fixes.

One class per finding. Everything here runs against fakes: no network, no socket to a
device, no real token or environment file, and no state under ~/pomcube-data.
"""
import ast, contextlib, importlib, io, json, os, sqlite3, stat, sys, tempfile, time, types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import solar_follower.drivers.pomcube.protocol as L
from solar_follower.drivers.pomcube.protocol import LocalControl as LC
from solar_follower.common import db as _db
from solar_follower.common.ratelimit import RateLimitExceeded
from solar_follower.logger import battery, ecobee as e, weather

HOST = "192.0.2.10"            # TEST-NET-1: never a real device
SRC = os.path.join(os.path.dirname(__file__), "..", "src")


def _quiet():
    return contextlib.redirect_stdout(io.StringIO())


def _tmp(name):
    return os.path.join(tempfile.mkdtemp(), name)


class _NoSleep(unittest.TestCase):
    """Timer writes sleep between sends; make that instant and keep the limiter's state
    in a throwaway file."""
    def setUp(self):
        p = mock.patch.object(L.time, "sleep", lambda s: None)
        p.start(); self.addCleanup(p.stop)
        self.rl = _tmp("rl.json")


# ---- 1. read_timers: no slot list = unknown, never "no slots" -------------------------
class _ReplyUnit(LC):
    """Acks every timer write; answers every 0x88 read with one fixed reply."""
    def __init__(self, timers_reply):
        self.timers_reply, self.sent = timers_reply, 0

    def call(self, cmd, fields=None, **kw):
        if cmd == self.SET_TIMERS:
            self.sent += 1
            return {"Cmd": 135, "Ret": 0}
        return self.timers_reply


class ReadTimersUnknown(_NoSleep):
    NOT_A_SLOT_LIST = [None, {"Cmd": 136, "Ret": 1}, {"Cmd": 136}, {"Cmd": 136, "Rept": None},
                       {"Cmd": 136, "Rept": "x"}, {"Cmd": 136, "Rept": 5},
                       {"Cmd": 136, "Rept": [1, 2]}, [1, 2], "x"]

    def test_reply_without_a_slot_list_is_unknown(self):
        for reply in self.NOT_A_SLOT_LIST:
            self.assertIsNone(_ReplyUnit(reply).read_timers(), reply)

    def test_a_real_empty_list_is_no_slots(self):
        self.assertEqual(_ReplyUnit({"Cmd": 136, "Rept": []}).read_timers(), {})

    def test_a_real_slot_list_still_parses(self):
        r = {"Cmd": 136, "Rept": [{"7": {"StartTime": 1, "EndTime": 2, "Power": -500,
                                         "Week": "", "Valid": 1}}]}
        self.assertEqual(sorted(_ReplyUnit(r).read_timers()), ["7"])

    def test_delete_is_not_confirmed_by_a_reply_with_no_slot_list(self):
        for reply in self.NOT_A_SLOT_LIST:
            u = _ReplyUnit(reply)
            self.assertFalse(u.delete_timer(7, ratelimit_state=_tmp("rl.json")), reply)
            self.assertEqual(u.sent, LC.TIMER_WRITE_ATTEMPTS)    # it kept trying

    def test_delete_is_confirmed_by_a_real_empty_list(self):
        self.assertTrue(_ReplyUnit({"Cmd": 136, "Rept": []})
                        .delete_timer(7, ratelimit_state=self.rl))

    def test_create_is_not_confirmed_by_a_reply_with_no_slot_list(self):
        ok, _ = _ReplyUnit({"Cmd": 136, "Ret": 1}).create_timer(
            1, 2, -700, timer_id=7, ratelimit_state=self.rl)
        self.assertFalse(ok)


# ---- 2. Modify verified on the window too ---------------------------------------------
class _SlotUnit(LC):
    """Holds a slot table; drops the first `drop` timer writes; `echo` shapes what a
    read reports for each stored slot."""
    def __init__(self, slots=None, drop=0, echo=None):
        self.slots, self.drop, self.sent = dict(slots or {}), drop, 0
        self.echo = echo or (lambda s: s)

    def call(self, cmd, fields=None, **kw):
        if cmd != self.SET_TIMERS:
            return None
        self.sent += 1
        if self.sent <= self.drop:
            return None
        r = fields["Rept"]
        if "Create" in r or "Modify" in r:
            self.slots.update(r["List"])
        for tid in r.get("Delete", []):
            self.slots.pop(tid, None)
        return {"Ret": 0}

    def read_timers(self):
        return {k: self.echo(dict(v)) for k, v in self.slots.items()}


class ModifyVerifiesTheWindow(_NoSleep):
    SLOT = {"7": {"StartTime": 100, "EndTime": 200, "Power": -500, "Week": "", "Valid": 1}}

    def test_a_lost_renewal_is_not_reported_as_landed(self):
        """Same watts, later EndTime, every write lost: power alone would say 'landed'."""
        u = _SlotUnit(self.SLOT, drop=99)
        self.assertFalse(u.modify_timer(7, 100, 260, -500, ratelimit_state=self.rl))
        self.assertEqual(u.sent, LC.TIMER_WRITE_ATTEMPTS)
        self.assertEqual(u.slots["7"]["EndTime"], 200)

    def test_a_renewal_that_lands_is_verified(self):
        u = _SlotUnit(self.SLOT)
        self.assertTrue(u.modify_timer(7, 100, 260, -500, ratelimit_state=self.rl))
        self.assertEqual(u.sent, 1)

    def test_a_renewal_lost_once_is_resent(self):
        u = _SlotUnit(self.SLOT, drop=1)
        self.assertTrue(u.modify_timer(7, 100, 260, -500, ratelimit_state=self.rl))
        self.assertEqual(u.sent, 2)
        self.assertEqual(u.slots["7"]["EndTime"], 260)

    def test_start_time_is_compared_too(self):
        check = LC._modify_check(7, 100, 200, -500)
        self.assertTrue(check(self.SLOT))
        moved = {"7": dict(self.SLOT["7"], StartTime=101)}
        self.assertFalse(check(moved))

    def test_power_is_still_compared(self):
        self.assertFalse(LC._modify_check(7, 100, 200, -900)(self.SLOT))

    def test_numeric_strings_and_floats_compare_equal(self):
        check = LC._modify_check(7, 100, 200, -500)
        self.assertTrue(check({"7": {"StartTime": "100", "EndTime": 200.0, "Power": "-500"}}))

    def test_missing_or_unreadable_times_never_pass(self):
        check = LC._modify_check(7, 100, 200, -500)
        self.assertFalse(check({"7": {"Power": -500}}))
        self.assertFalse(check({"7": {"StartTime": "17:00", "EndTime": "20:00", "Power": -500}}))
        self.assertFalse(check({}))


# ---- 3. replies must come from the unit and be objects --------------------------------
class _FakeSock:
    def __init__(self, frames):
        self.frames, self.sent, self.closed = list(frames), [], False

    def setsockopt(self, *a): pass
    def bind(self, addr): pass
    def settimeout(self, t): pass
    def sendto(self, data, addr): self.sent.append((data, addr))
    def close(self): self.closed = True

    def recvfrom(self, n):
        if not self.frames:
            raise L.socket.timeout()
        return self.frames.pop(0)


class ReplyCorrelation(unittest.TestCase):
    GOOD = json.dumps({"Cmd": 0x6e, "DumpEnergy_En": 0}).encode()

    def _exchange(self, frames, host=HOST):
        lc = LC({"POMCUBE_DEV_SN": "sn", "POMCUBE_DEV_CODE": "code"}, host=host, timeout=0.5)
        sock = _FakeSock(frames)
        with mock.patch.object(L.socket, "socket", lambda *a, **k: sock), \
             mock.patch.object(L.socket, "gethostbyname", lambda h: HOST), \
             mock.patch.object(LC, "_my_ip", lambda self: "192.0.2.2"):
            r = lc._call_once(0x6e)
        self.assertTrue(sock.closed)
        self.assertEqual(sock.sent[0][1], (host, L.UNI_PORT))
        return r

    def test_reply_from_the_unit_is_accepted(self):
        self.assertEqual(self._exchange([(self.GOOD, (HOST, L.UNI_PORT))])["DumpEnergy_En"], 0)

    def test_reply_from_another_host_is_ignored(self):
        forged = json.dumps({"Cmd": 0x6e, "DumpEnergy_En": 1}).encode()
        self.assertIsNone(self._exchange([(forged, ("192.0.2.66", L.UNI_PORT))]))

    def test_it_keeps_waiting_past_a_foreign_reply(self):
        forged = json.dumps({"Cmd": 0x6e, "DumpEnergy_En": 1}).encode()
        r = self._exchange([(forged, ("192.0.2.66", L.UNI_PORT)), (self.GOOD, (HOST, 4321))])
        self.assertEqual(r["DumpEnergy_En"], 0)

    def test_json_that_is_not_an_object_is_skipped_not_raised(self):
        junk = [(b, (HOST, L.UNI_PORT)) for b in (b"5", b"[1,2]", b'"x"', b"null", b"\xff\xfe")]
        self.assertIsNone(self._exchange(list(junk)))
        self.assertEqual(self._exchange(junk + [(self.GOOD, (HOST, L.UNI_PORT))])["Cmd"], 0x6e)

    def test_a_host_name_is_resolved_before_comparing(self):
        r = self._exchange([(self.GOOD, (HOST, L.UNI_PORT))], host="unit.invalid")
        self.assertEqual(r["Cmd"], 0x6e)

    def test_set_config_survives_a_non_object_ack(self):
        lc = LC({"POMCUBE_DEV_SN": "sn", "POMCUBE_DEV_CODE": "code"}, host=HOST, timeout=0.5)
        sock = _FakeSock([(b"0", (HOST, L.UNI_PORT))])
        with mock.patch.object(L.socket, "socket", lambda *a, **k: sock), \
             mock.patch.object(L.socket, "gethostbyname", lambda h: HOST), \
             mock.patch.object(LC, "_my_ip", lambda self: "192.0.2.2"), \
             mock.patch.object(L._portlock, "hold", lambda *a, **k: contextlib.nullcontext()):
            self.assertEqual(lc.set_config({"FillUp": 0}, ratelimit_state=_tmp("rl.json")),
                             (False, None))


# ---- 4. delete has its own rate bucket ------------------------------------------------
class DeleteBucket(_NoSleep):
    """Run at the REAL 30 s floor: nothing here waits, so anything admitted was admitted
    by the limiter, not by time passing."""
    def test_delete_right_after_create_is_admitted(self):
        u = _SlotUnit()
        u.create_timer(1, 2, -700, timer_id=1, ratelimit_state=self.rl)
        self.assertTrue(u.delete_timer(1, ratelimit_state=self.rl))
        self.assertNotIn("1", u.slots)

    def test_delete_right_after_modify_is_admitted(self):
        u = _SlotUnit({"1": {"StartTime": 1, "EndTime": 2, "Power": -700}})
        self.assertTrue(u.modify_timer(1, 1, 9, -700, ratelimit_state=self.rl))
        self.assertTrue(u.delete_timer(1, ratelimit_state=self.rl))

    def test_delete_after_delete_is_still_floored(self):
        u = _SlotUnit({"1": {}, "2": {}})
        u.delete_timer(1, ratelimit_state=self.rl)
        with self.assertRaises(RateLimitExceeded):
            u.delete_timer(2, ratelimit_state=self.rl)
        self.assertIn("2", u.slots)

    def test_create_and_modify_still_share_their_floor(self):
        u = _SlotUnit()
        u.create_timer(1, 2, -700, timer_id=1, ratelimit_state=self.rl)
        with self.assertRaises(RateLimitExceeded):
            u.modify_timer(1, 1, 9, -900, ratelimit_state=self.rl)
        with self.assertRaises(RateLimitExceeded):
            u.create_timer(1, 2, -700, timer_id=2, ratelimit_state=self.rl)

    def test_a_delete_does_not_spend_the_create_budget(self):
        u = _SlotUnit({"1": {}})
        u.delete_timer(1, ratelimit_state=self.rl)
        ok, _ = u.create_timer(1, 2, -700, timer_id=3, ratelimit_state=self.rl)
        self.assertTrue(ok)


# ---- 5. nothing secret is printed -----------------------------------------------------
SECRETS = {"devid": "DEVCODE-0123456789", "ip": "192.0.2.10"}


class LocalCliRedaction(unittest.TestCase):
    """The read-only command line masks identifiers unless asked not to."""

    def _run(self, *extra):
        reply = {"Cmd": 100, "DevCode": SECRETS["devid"], "IP": SECRETS["ip"],
                 "Bms": {"Soc": 990}}

        class Fake:
            READ_ATTEMPTS, READ_TIMEOUT_S, READ_RETRY_WAIT_S = 1, 1.0, 0.0
            def __init__(self, *a, **k): self.host = HOST
            def call(self, *a, **k): return reply

        out = io.StringIO()
        with mock.patch.object(L, "LocalControl", Fake), \
             mock.patch.object(L, "load_env", lambda p=None: {"POMCUBE_DEV_CODE": "x"}), \
             mock.patch.object(sys, "argv", ["local.py", "status", "--host", HOST, *extra]), \
             contextlib.redirect_stdout(out):
            L.main()
        return out.getvalue()

    def test_identifiers_are_masked_by_default(self):
        text = self._run()
        for name in ("devid", "ip"):
            self.assertNotIn(SECRETS[name], text, name)
        self.assertIn('"Soc": 990', text)          # the output is still useful

    def test_show_ids_prints_them(self):
        self.assertIn(SECRETS["devid"], self._run("--show-ids"))


class _Resp:
    def __init__(self, body=None, status=200, raises=False):
        self._body, self.status_code, self._raises = body, status, raises
        self.ok = 200 <= status < 400
        self.headers, self.url, self.is_redirect = {}, "https://example.invalid/", False

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._body


class _FakeRequests:
    """Stands in for the `requests` module: records every call, returns queued replies."""
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def _do(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)

    def post(self, url, **kw): return self._do("POST", url, **kw)
    def get(self, url, **kw): return self._do("GET", url, **kw)


def _ecobee_source():
    with open(os.path.join(SRC, "solar_follower", "logger", "ecobee.py")) as f:
        return f.read()


def _token_file(refresh="REFRESH-old"):
    p = _tmp("ecobee_token.json")
    with open(p, "w") as f:
        json.dump({"refresh_token": refresh}, f)
    return p


class EcobeeRedaction(unittest.TestCase):
    BODY = {"error": "invalid_grant", "error_description": "Unknown or invalid refresh token.",
            "access_token_hint": "AT-leak", "id_token": "IDT-leak", "refresh_token": "RT-leak"}

    def test_token_error_keeps_only_the_error_fields(self):
        text = e._token_error(self.BODY)
        self.assertIn("invalid_grant", text)
        for leak in ("AT-leak", "IDT-leak", "RT-leak"):
            self.assertNotIn(leak, text)

    def test_token_error_without_error_fields_names_fields_not_values(self):
        text = e._token_error({"id_token": "IDT-leak", "scope": "openid"})
        self.assertNotIn("IDT-leak", text)
        self.assertIn("id_token", text)
        self.assertIn("unexpected", e._token_error(["x"]))

    def test_refresh_failure_message_has_no_token_values(self):
        fake = _FakeRequests(_Resp(self.BODY))
        with mock.patch.object(e, "_requests", lambda: fake):
            with self.assertRaises(RuntimeError) as cm:
                e._access_token(_token_file())
        for leak in ("AT-leak", "IDT-leak", "RT-leak", "REFRESH-old"):
            self.assertNotIn(leak, str(cm.exception))
        self.assertIn("invalid_grant", str(cm.exception))

    def test_login_no_longer_formats_the_token_response(self):
        src = _ecobee_source()
        self.assertNotIn("token exchange failed: {tok}", src)
        self.assertNotIn("(re-run --login): {r}", src)


# ---- 6. every ecobee request has a timeout --------------------------------------------
class EcobeeTimeouts(unittest.TestCase):
    OK = {"status": {"code": 0, "message": ""}}

    def test_runtime_calls_pass_the_timeout(self):
        fake = _FakeRequests(_Resp({"access_token": "AT"}), _Resp({"thermostatList": []}),
                             _Resp(self.OK), _Resp(self.OK))
        rl = _tmp("rl.json")
        with mock.patch.object(e, "_requests", lambda: fake), \
             mock.patch.object(e, "MIN_WRITE_INTERVAL_S", 0):
            e._access_token(_token_file())
            e.read_thermostat("AT")
            e.set_hold("AT", 76, 68, ratelimit_state=rl)
            e.resume_program("AT", ratelimit_state=rl)
        self.assertEqual(len(fake.calls), 4)
        for method, url, kw in fake.calls:
            self.assertEqual(kw.get("timeout"), (10, 30), f"{method} {url}")

    def test_no_http_call_in_the_module_lacks_a_timeout(self):
        """Covers the interactive login flow too, which cannot be driven offline."""
        tree = ast.parse(_ecobee_source())
        http = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("get", "post")):
                continue
            recv = node.func.value
            is_session = isinstance(recv, ast.Name) and recv.id == "s"
            is_module = (isinstance(recv, ast.Call) and isinstance(recv.func, ast.Name)
                         and recv.func.id == "_requests")
            if is_session or is_module:
                http.append(node)
        self.assertGreaterEqual(len(http), 12)      # 8 in the login flow + 4 at runtime
        for node in http:
            kws = {k.arg: k.value for k in node.keywords}
            self.assertIn("timeout", kws, f"line {node.lineno}")
            self.assertEqual(ast.unparse(kws["timeout"]), "HTTP_TIMEOUT", f"line {node.lineno}")
        self.assertEqual(e.HTTP_TIMEOUT, (10, 30))


# ---- 7. the token file is replaced atomically, 0600 from the first byte ----------------
class EcobeeSaveToken(unittest.TestCase):
    def setUp(self):
        self.path = _token_file("REFRESH-old")
        self.dir = os.path.dirname(self.path)

    def _stored(self):
        with open(self.path) as f:
            return json.load(f)

    def test_saves_and_is_owner_only(self):
        e._save_token(self.path, {"refresh_token": "REFRESH-new"})
        self.assertEqual(self._stored()["refresh_token"], "REFRESH-new")
        self.assertIn("_obtained", self._stored())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(os.listdir(self.dir), [os.path.basename(self.path)])

    def test_a_crash_while_writing_leaves_the_old_token_intact(self):
        with mock.patch.object(e.json, "dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                e._save_token(self.path, {"refresh_token": "REFRESH-new"})
        self.assertEqual(self._stored(), {"refresh_token": "REFRESH-old"})
        self.assertEqual(os.listdir(self.dir), [os.path.basename(self.path)])   # no litter

    def test_a_crash_before_the_rename_leaves_the_old_token_intact(self):
        with mock.patch.object(e.os, "replace", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                e._save_token(self.path, {"refresh_token": "REFRESH-new"})
        self.assertEqual(self._stored(), {"refresh_token": "REFRESH-old"})
        self.assertEqual(os.listdir(self.dir), [os.path.basename(self.path)])

    def test_the_temp_file_is_complete_synced_and_0600_before_the_rename(self):
        seen, real_replace, real_fsync = {}, os.replace, os.fsync

        def fsync(fd):
            seen["fsynced"] = True
            return real_fsync(fd)

        def replace(src, dst):
            seen["dir"] = os.path.dirname(src)
            seen["mode"] = stat.S_IMODE(os.stat(src).st_mode)
            with open(src) as f:
                seen["body"] = json.load(f)
            seen["fsynced_first"] = seen.get("fsynced", False)
            return real_replace(src, dst)

        old = os.umask(0)                 # the worst case for a chmod-after-write
        try:
            with mock.patch.object(e.os, "fsync", fsync), \
                 mock.patch.object(e.os, "replace", replace):
                e._save_token(self.path, {"refresh_token": "REFRESH-new"})
        finally:
            os.umask(old)
        self.assertEqual(seen["mode"], 0o600)
        self.assertEqual(seen["dir"], self.dir)                 # same filesystem
        self.assertEqual(seen["body"]["refresh_token"], "REFRESH-new")
        self.assertTrue(seen["fsynced_first"])

    def test_refresh_cadence_is_unchanged(self):
        """One refresh request per call; the file is rewritten ONLY when ecobee rotates
        the refresh token, and then with the new one."""
        fake = _FakeRequests(_Resp({"access_token": "AT1"}),
                             _Resp({"access_token": "AT2", "refresh_token": "REFRESH-old"}),
                             _Resp({"access_token": "AT3", "refresh_token": "REFRESH-rot"}))
        with mock.patch.object(e, "_requests", lambda: fake), \
             mock.patch.object(e, "_save_token", wraps=e._save_token) as save:
            self.assertEqual(e._access_token(self.path), "AT1")
            self.assertEqual(e._access_token(self.path), "AT2")
            self.assertEqual(save.call_count, 0)
            self.assertEqual(e._access_token(self.path), "AT3")
            self.assertEqual(save.call_count, 1)
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(self._stored()["refresh_token"], "REFRESH-rot")
        self.assertEqual(fake.calls[2][2]["data"]["refresh_token"], "REFRESH-old")


# ---- 8. a thermostat write that failed raises -----------------------------------------
class EcobeeCheckedWrites(unittest.TestCase):
    OK = {"status": {"code": 0, "message": ""}}

    def _write(self, fn, resp):
        fake = _FakeRequests(resp)
        with mock.patch.object(e, "_requests", lambda: fake):
            if fn == "set_hold":
                return e.set_hold("AT", 76, 68, ratelimit_state=_tmp("rl.json"))
            return e.resume_program("AT", ratelimit_state=_tmp("rl.json"))

    def test_success_returns_the_body(self):
        for fn in ("set_hold", "resume_program"):
            self.assertEqual(self._write(fn, _Resp(self.OK)), self.OK)

    def test_http_error_raises(self):
        for fn in ("set_hold", "resume_program"):
            with self.assertRaises(RuntimeError) as cm:
                self._write(fn, _Resp(self.OK, status=500))
            self.assertIn("500", str(cm.exception))

    def test_ecobee_status_code_under_http_200_raises(self):
        body = {"status": {"code": 14, "message": "Authentication token has expired."}}
        for fn in ("set_hold", "resume_program"):
            with self.assertRaises(RuntimeError) as cm:
                self._write(fn, _Resp(body))
            self.assertIn("14", str(cm.exception))

    def test_a_body_with_no_status_raises(self):
        for body in ({}, {"status": {}}, {"status": "ok"}, [], None):
            with self.assertRaises(RuntimeError):
                self._write("set_hold", _Resp(body))

    def test_a_non_json_body_raises(self):
        with self.assertRaises(RuntimeError):
            self._write("set_hold", _Resp(raises=True))

    def test_the_error_never_carries_the_response_body(self):
        body = {"status": {"code": 3, "message": "denied"}, "access_token": "AT-leak"}
        with self.assertRaises(RuntimeError) as cm:
            self._write("set_hold", _Resp(body))
        self.assertNotIn("AT-leak", str(cm.exception))


# ---- 9. strip_private: every depth, any case ------------------------------------------
# Real key names: the unit's device config schema, the status leaves the logger and the
# telemetry map read, and the keys used in the client test fixtures. Every one of these must SURVIVE.
KEPT_CONFIG = """ACCoupledEn ACCoupledStartCHGSOC ACCoupledStopCHGSOC ACDCForceCHGEN
 ACDCMaxCHGCurr ACDCMaxCHGVolt ACDCStarCHGSOC ACDCStopCHGSOC Ac_Coupled AlarmDSG_SOC
 BMSMaxCHGPower BMSMaxDSGPower CHG_DSGForce_En CutOffCHG_SOC DumpEnergy_En FillUp
 ForceGridCHG_SOC ForceGridStopCHG_SOC GenMaxPower GenStart GenType GridFrist_Mode GridType
 LowBatterySoc Meter_En NotDisturbStart NotDisturbEnd OffGridSafeMinSOC OnGridLoadDSGSOC
 OnGridLoadStopDSGSOC OnGridSafeMinSOC OnGridSafeMinSOC_openCHG PCSChg_DSGPower
 PCSLoadTrace_En PVInHighVolt PowerFactorSet SolarStart SolarEnd Location TimeZone Buzz_En
 PCSPowerMode PVLoadTrace_En PVexist_Judge Cmd Ret Time Timezone 72""".split()
KEPT_STATUS = """Bms Soc TotalVolt TotalCurr Power Spec Battery P T ChT Grid Solar Load
 Inverter TotalGridVolt TotalGridCurr GridFreq GridVoltA GridVoltB GridVoltage
 GridTotalVoltage GridCurrent GridPower BatteryCurr BatteryVoltage PVVolt SolarPower
 Status Alarm IsOnline Model DevName FwNotMatch groupId groupName List Rept StartTime
 EndTime Week Valid TimeId""".split()
# Lookalikes that only CONTAIN a marker; hypothetical, but they pin the word rule.
KEPT_LOOKALIKES = ["BypassEn", "CapNum", "MachineType", "MaxCHGPower", "ClassId",
                   "TimeInterval", "Snapshot", "Shipping", "Keyboard"]
STRIPPED = ["DevSN", "devsn", "DEVSN", "DevCode", "devcode", "DevId", "IP", "ip", "GPS", "gps",
            "MobileNum", "mobilenum", "apn", "APN", "Apn", "imsi", "IMSI", "user", "User",
            "USER", "password", "Password", "PASSWORD", "pass", "Pass", "pwd", "PWD", "imei",
            "IMEI", "iccid", "ICCID", "ssid", "SSID", "psk", "PSK", "token", "Token",
            "key", "Key", "WifiPassword", "wifi_password", "wifipassword", "WifiSSID",
            "wifi_ssid", "LocalKey", "local_key", "AccessToken", "access_token",
            "accesstoken", "ApnName", "APNName", "UserName", "user_name", "UserEmail",
            "SimIccid", "MacAddr", "WifiMac", "LocalIP", "SN", "secret", "Cookie"]


class StripPrivate(unittest.TestCase):
    def test_every_real_key_is_kept(self):
        for k in KEPT_CONFIG + KEPT_STATUS + KEPT_LOOKALIKES:
            self.assertFalse(_db.is_private_key(k), k)
        d = {k: 1 for k in KEPT_CONFIG + KEPT_STATUS + KEPT_LOOKALIKES}
        self.assertEqual(_db.strip_private(dict(d)), d)

    def test_private_keys_are_stripped_in_any_case(self):
        for k in STRIPPED:
            self.assertTrue(_db.is_private_key(k), k)
            self.assertEqual(_db.strip_private({k: "v", "Soc": 1}), {"Soc": 1}, k)

    def test_nested_dicts_and_lists_are_stripped(self):
        cfg = {"DumpEnergy_En": 0,
               "Net": {"apn": "a", "IMSI": "i", "Mode": 4, "Sim": {"Password": "p", "Slot": 1}},
               "Rept": [{"Wifi": {"SSID": "home", "psk": "k", "Rssi": -60}}, 7, [{"IP": "x"}]],
               "PASSWORD": "p"}
        self.assertEqual(_db.strip_private(cfg),
                         {"DumpEnergy_En": 0, "Net": {"Mode": 4, "Sim": {"Slot": 1}},
                          "Rept": [{"Wifi": {"Rssi": -60}}, 7, [{}]]})
        self.assertNotIn("home", json.dumps(cfg))

    def test_top_level_is_edited_in_place(self):
        """The logger calls it for the side effect and ignores the return value."""
        st = {"DevSN": "x", "Bms": {"Soc": 990, "DevCode": "y"}}
        self.assertIs(_db.strip_private(st), st)
        self.assertEqual(st, {"Bms": {"Soc": 990}})

    def test_a_shallow_copy_protects_the_callers_original(self):
        """modeguard passes dict(cfg) and goes on using cfg."""
        inner = {"apn": "a", "Mode": 4}
        original = {"Net": inner, "DevSN": "x"}
        self.assertEqual(_db.strip_private(dict(original)), {"Net": {"Mode": 4}})
        self.assertEqual(original, {"Net": {"apn": "a", "Mode": 4}, "DevSN": "x"})
        self.assertEqual(inner, {"apn": "a", "Mode": 4})

    def test_non_containers_and_odd_keys_pass_through(self):
        self.assertIsNone(_db.strip_private(None))
        self.assertEqual(_db.strip_private("apn"), "apn")
        self.assertEqual(_db.strip_private({1: "a", "72": {"0": 60000}}),
                         {1: "a", "72": {"0": 60000}})
        self.assertEqual(_db.strip_private([{"apn": "a", "Soc": 1}]), [{"Soc": 1}])

    def test_the_logger_alias_is_the_same_function(self):
        self.assertIs(battery._strip_ids, _db.strip_private)


# ---- 10. latest(max_age_s) ------------------------------------------------------------
class LatestMaxAge(unittest.TestCase):
    def setUp(self):
        self.con = _db.connect(_tmp("t.db"))
        self.addCleanup(self.con.close)
        self.con.execute("CREATE TABLE weather (ts INTEGER PRIMARY KEY, ok INTEGER, temp_f REAL)")
        self.now = int(time.time())
        for age, ok in ((7200, 1), (600, 1), (30, 0)):
            self.con.execute("INSERT INTO weather VALUES (?,?,?)", (self.now - age, ok, 70.0))
        self.con.commit()

    def test_default_is_unbounded(self):
        self.assertEqual(_db.latest(self.con, "weather")["ts"], self.now - 600)
        self.assertEqual(_db.latest(self.con, "weather", None, None)["ts"], self.now - 600)

    def test_fresh_enough_row_is_returned(self):
        self.assertEqual(_db.latest(self.con, "weather", max_age_s=900)["ts"], self.now - 600)

    def test_stale_row_is_none(self):
        self.assertIsNone(_db.latest(self.con, "weather", max_age_s=300))

    def test_a_failed_newer_row_does_not_make_it_fresh(self):
        self.assertIsNone(_db.latest(self.con, "weather", max_age_s=60))   # ok=0 at -30 s

    def test_age_is_measured_from_as_of_ts(self):
        as_of = self.now - 3600
        self.assertEqual(_db.latest(self.con, "weather", as_of_ts=as_of)["ts"], self.now - 7200)
        self.assertEqual(_db.latest(self.con, "weather", as_of, max_age_s=3700)["ts"],
                         self.now - 7200)
        self.assertIsNone(_db.latest(self.con, "weather", as_of, max_age_s=3500))

    def test_missing_table_is_none(self):
        self.assertIsNone(_db.latest(self.con, "nope", max_age_s=60))


# ---- 11. poll loops survive, and last_snap means "a row was written" -------------------
class _Stop(BaseException):
    """Ends a `while True` loop from the patched sleep; not an Exception, so the loop's
    own guard cannot swallow it."""


def _sleeper(iterations):
    n = {"left": iterations}

    def sleep(s):
        n["left"] -= 1
        if n["left"] <= 0:
            raise _Stop()
    return sleep


STATUS = {"Bms": {"Soc": 500, "TotalVolt": 40900, "TotalCurr": 0}, "Battery": {"P": 0},
          "Grid": {"P": 10}, "Solar": {"P": 0}, "Load": {"P": 10}, "DevSN": "SN-leak"}


class _FakeLC:
    host, last_attempts = HOST, 1

    def __init__(self, configs):
        self.configs, self.config_reads = list(configs), 0

    def read_status(self):
        return json.loads(json.dumps(STATUS))

    def read_config(self):
        self.config_reads += 1
        c = self.configs.pop(0) if self.configs else None
        if isinstance(c, Exception):
            raise c
        return c


class BatteryLoop(unittest.TestCase):
    def _run(self, lc, iterations, log_once=None, retry_s=None, extra=()):
        self.dbpath = _tmp("p.db")
        patches = [mock.patch.object(battery, "LocalControl", lambda env: lc),
                   mock.patch.object(battery, "load_env", lambda p=None: {}),
                   mock.patch.object(battery.time, "sleep", _sleeper(iterations)),
                   mock.patch.object(sys, "argv", ["battery.py", "--db", self.dbpath,
                                                   "--peak-hours", "17-20", *extra])]
        if log_once is not None:
            patches.append(mock.patch.object(battery, "log_once", log_once))
        if retry_s is not None:
            patches.append(mock.patch.object(battery, "_SNAP_RETRY_S", retry_s))
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(contextlib.redirect_stdout(out))
            with self.assertRaises(_Stop):
                battery.main()
        return out.getvalue()

    def _snaps(self):
        con = sqlite3.connect(self.dbpath)
        try:
            return con.execute("SELECT COUNT(*) FROM config_snap").fetchone()[0]
        finally:
            con.close()

    def test_a_db_error_does_not_end_the_logger(self):
        calls = []

        def log_once(lc, db, snapshot_config=False):
            calls.append(snapshot_config)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return True
        out = self._run(_FakeLC([]), 3, log_once=log_once)
        self.assertEqual(len(calls), 3)
        self.assertIn("database is locked", out)

    def test_last_snap_does_not_advance_when_no_config_row_was_written(self):
        """First config read returns nothing; with the retry gap out of the way the very
        next iteration must try again (the old loop waited the full hour)."""
        lc = _FakeLC([None, {"DumpEnergy_En": 0, "DevSN": "SN-leak"}])
        out = self._run(lc, 4, retry_s=0)
        self.assertEqual(lc.config_reads, 2)        # failed, retried, then satisfied
        self.assertEqual(self._snaps(), 1)
        self.assertIn("config snapshot not stored", out)

    def test_a_config_read_that_raises_is_retried_too(self):
        lc = _FakeLC([OSError("link down"), {"DumpEnergy_En": 0}])
        self._run(lc, 4, retry_s=0)
        self.assertEqual(lc.config_reads, 2)
        self.assertEqual(self._snaps(), 1)

    def test_a_failed_snapshot_is_not_retried_on_every_sample(self):
        """The retry is paced: one failed read must not become a read per poll."""
        lc = _FakeLC([None, None, None, None])
        self._run(lc, 4)                            # default _SNAP_RETRY_S
        self.assertEqual(lc.config_reads, 1)
        self.assertEqual(self._snaps(), 0)

    def test_a_written_snapshot_advances_last_snap(self):
        lc = _FakeLC([{"DumpEnergy_En": 0}, {"DumpEnergy_En": 0}])
        self._run(lc, 4, retry_s=0)
        self.assertEqual(lc.config_reads, 1)        # written once, not due again for an hour

    def test_config_every_zero_still_means_never(self):
        lc = _FakeLC([{"DumpEnergy_En": 0}])
        self._run(lc, 3, extra=("--config-every", "0"))
        self.assertEqual(lc.config_reads, 0)


class _BrokenDB:
    def execute(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")

    def commit(self):
        raise sqlite3.OperationalError("database is locked")

    def rollback(self):
        raise sqlite3.OperationalError("database is locked")


class WeatherLoop(unittest.TestCase):
    def test_a_fetch_miss_that_cannot_be_recorded_does_not_raise(self):
        with mock.patch.object(weather, "fetch_weather", side_effect=OSError("no route")), \
             _quiet():
            self.assertFalse(weather.log_once(_BrokenDB(), 1.0, 2.0))

    def test_a_fetch_miss_is_still_recorded_when_the_db_works(self):
        db = weather.init_db(_tmp("w.db"))
        self.addCleanup(db.close)
        with mock.patch.object(weather, "fetch_weather", side_effect=OSError("no route")), \
             _quiet():
            self.assertFalse(weather.log_once(db, 1.0, 2.0))
        self.assertEqual(db.execute("SELECT ok FROM weather").fetchall(), [(0,)])

    def test_a_db_error_does_not_end_the_collector(self):
        calls = []

        def log_once(db, lat, lon):
            calls.append(1)
            raise sqlite3.OperationalError("database is locked")
        out = io.StringIO()
        with mock.patch.object(weather, "log_once", log_once), \
             mock.patch.object(weather.time, "sleep", _sleeper(3)), \
             mock.patch.object(sys, "argv", ["weather.py", "--db", _tmp("w.db"),
                                             "--lat", "1", "--lon", "2"]), \
             contextlib.redirect_stdout(out):
            with self.assertRaises(_Stop):
                weather.main()
        self.assertEqual(len(calls), 3)
        self.assertIn("database is locked", out.getvalue())


if __name__ == "__main__":
    unittest.main()
