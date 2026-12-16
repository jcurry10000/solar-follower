"""Offline tests for finding the unit's address by itself.

Everything runs against fakes: the socket layer and the interface list are replaced, the
address cache and the discovery rate-limit state live in a temporary folder, and the port
lock is a no-op. Nothing here touches the network or ~/pomcube-data.
"""
import contextlib, io, json, os, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import solar_follower.drivers.pomcube.protocol as L
from solar_follower.drivers.pomcube.protocol import LocalControl as LC

REAL_TIME = time.time
REAL_ENUMERATE = L.enumerate_interfaces
REAL_OWN = L.own_addresses

CODE = "DEV-CODE-1"
ENV = {"POMCUBE_DEV_CODE": CODE, "POMCUBE_LOCAL_IP": "192.0.2.100"}
OLD, NEW, OTHER = "192.0.2.100", "198.51.100.37", "198.51.100.99"
IFACES = [("eth0", "198.51.100.77", "198.51.100.255")]


def status(ip, code=CODE):
    return json.dumps({"Cmd": 100, "DevCode": code, "IP": ip, "DevSN": "x",
                       "Battery": {"P": 0}, "Grid": {"P": 1}}).encode()


class FakeNet:
    """Stands in for socket.socket. `script(dest, sent_msg)` returns the list of
    (payload, source_ip) datagrams the network answers with for each send."""
    def __init__(self, script):
        self.script, self.sent = script, []

    def __call__(self, *a, **k):
        return FakeSock(self)


class FakeSock:
    def __init__(self, net):
        self.net, self.queue = net, []

    def setsockopt(self, *a): pass
    def bind(self, addr): pass
    def settimeout(self, t): pass
    def connect(self, addr): self._peer = addr
    def getsockname(self): return ("198.51.100.77", 1234)
    def close(self): pass

    def sendto(self, data, dest):
        msg = json.loads(data.decode())
        self.net.sent.append((dest[0], msg))
        for payload, src in self.net.script(dest[0], msg):
            self.queue.append((payload, (src, L.UNI_PORT)))

    def recvfrom(self, n):
        if not self.queue:
            raise L.socket.timeout()
        return self.queue.pop(0)


@contextlib.contextmanager
def _nolock(*a, **k):
    yield True


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.cache = os.path.join(d, "unit_addr.json")
        self.rl_state = os.path.join(d, "unit_addr_discovery.json")
        for target, new in ((L._portlock, "hold"),):
            p = mock.patch.object(target, new, _nolock); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(L.time, "sleep", lambda s: None); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(L, "enumerate_interfaces", lambda: list(IFACES))
        p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(L, "own_addresses", lambda: {"198.51.100.77", "127.0.0.1"})
        p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(L._unitclock, "command_offset", lambda: 1)
        p.start(); self.addCleanup(p.stop)
        out = io.StringIO()
        p = mock.patch("sys.stdout", out); p.start(); self.addCleanup(p.stop)
        self.out = out

    def net(self, script):
        net = FakeNet(script)
        p = mock.patch.object(L.socket, "socket", net); p.start(); self.addCleanup(p.stop)
        return net

    def lc(self, host=None, env=None):
        return LC(env or ENV, host=host, addr_cache_path=self.cache, timeout=0.1)

    def put_cache(self, ip, raw=None):
        with open(self.cache, "w") as f:
            f.write(raw if raw is not None else json.dumps({"ip": ip, "confirmed_at": 1}))

    def count_cache_writes(self):
        real = L.write_addr_cache
        calls = []
        def spy(ip, path=None):
            calls.append(ip); return real(ip, path)
        p = mock.patch.object(L, "write_addr_cache", spy); p.start(); self.addCleanup(p.stop)
        return calls


def unit_at(ip, **kw):
    """A network in which the unit at `ip` answers unicast and broadcast requests."""
    def script(dest, msg):
        if dest in (ip, "198.51.100.255"):
            return [(status(ip), ip)]
        return []
    return script


def silent(dest, msg):
    return []


class AddressChoice(Base):
    def test_pinned_host_ignores_cache_and_never_discovers(self):
        self.put_cache(NEW)
        net = self.net(silent)
        lc = self.lc(host="192.0.2.5")
        self.assertEqual(lc.host, "192.0.2.5")
        with mock.patch.object(LC, "_discover") as disc:
            for _ in range(6):
                self.assertIsNone(lc.call(LC.STATUS))
            disc.assert_not_called()
        self.assertTrue(all(d == "192.0.2.5" for d, _ in net.sent))
        self.assertEqual(lc.host, "192.0.2.5")

    def test_cache_beats_env_and_env_beats_default(self):
        env = dict(ENV, POMCUBE_LOCAL_IP="203.0.113.7")
        self.put_cache(NEW)
        self.assertEqual(self.lc(env=env).host, NEW)
        os.unlink(self.cache)
        self.assertEqual(self.lc(env=env).host, "203.0.113.7")
        self.assertEqual(self.lc().host, OLD)

    def test_corrupt_or_unusable_cache_falls_back(self):
        env = dict(ENV, POMCUBE_LOCAL_IP="203.0.113.7")
        for raw in ("{not json", "[]", '{"ip": 5}', '{"ip": "198.51.100.255"}',
                    '{"ip": "garbage"}', ""):
            self.put_cache(None, raw=raw)
            self.assertEqual(self.lc(env=env).host, "203.0.113.7", raw)

    def test_a_cache_change_by_another_process_is_picked_up_before_a_call(self):
        net = self.net(unit_at(NEW))
        lc = self.lc()
        self.put_cache(NEW)
        self.assertIsNotNone(lc.call(LC.STATUS))
        self.assertEqual(lc.host, NEW)
        self.assertEqual(net.sent[0][0], NEW)


class Discovery(Base):
    def test_three_consecutive_failures_trigger_exactly_one_discovery(self):
        self.net(silent)
        lc = self.lc()
        with mock.patch.object(LC, "_discover") as disc:
            lc.call(LC.STATUS); lc.call(LC.STATUS)
            disc.assert_not_called()
            lc.call(LC.STATUS)
            self.assertEqual(disc.call_count, 1)

    def test_a_success_resets_the_failure_count(self):
        answer = {"on": False}
        self.net(lambda d, m: [(status(OLD), OLD)] if answer["on"] and d == OLD else [])
        lc = self.lc()
        with mock.patch.object(LC, "_discover") as disc:
            lc.call(LC.STATUS); lc.call(LC.STATUS)
            answer["on"] = True
            self.assertIsNotNone(lc.call(LC.STATUS))
            answer["on"] = False
            lc.call(LC.STATUS); lc.call(LC.STATUS)
            disc.assert_not_called()

    def test_rate_limit_is_shared_across_processes(self):
        self.net(silent)
        a, b = self.lc(), self.lc()      # two instances stand in for two processes
        with mock.patch.object(LC, "_discover") as disc:
            for _ in range(3): a.call(LC.STATUS)
            for _ in range(3): b.call(LC.STATUS)
            self.assertEqual(disc.call_count, 1)
            self.assertTrue(os.path.exists(self.rl_state))
            # 301 seconds later a new attempt is allowed.
            with mock.patch.object(L._ratelimit.time, "time", lambda: REAL_TIME() + 301):
                b.call(LC.STATUS)
            self.assertEqual(disc.call_count, 2)

    def test_discovery_sends_one_request_per_interface_with_its_own_address(self):
        ifaces = [("eth0", "198.51.100.77", "198.51.100.255"),
                  ("wlan0", "203.0.113.5", "203.0.113.255")]
        net = self.net(silent)
        with mock.patch.object(L, "enumerate_interfaces", lambda: ifaces):
            self.lc()._discover()
        self.assertEqual([(d, m["IP"]) for d, m in net.sent],
                         [("198.51.100.255", "198.51.100.77"), ("203.0.113.255", "203.0.113.5")])
        self.assertTrue(all(m["Cmd"] == 100 and m["DevCode"] == CODE for _, m in net.sent))

    def test_reply_with_wrong_devcode_is_ignored_in_discovery(self):
        self.net(lambda d, m: [(status(OTHER, code="SOMEONE-ELSE"), OTHER)])
        lc = self.lc()
        lc._discover()
        self.assertEqual(lc.host, OLD)
        self.assertFalse(os.path.exists(self.cache))

    def test_non_private_or_malformed_replies_are_ignored(self):
        self.net(lambda d, m: [(status("8.8.8.8"), "8.8.8.8"), (b"not json", NEW),
                               (b"[1,2]", NEW),
                               (json.dumps({"Cmd": 101, "DevCode": CODE}).encode(), NEW)])
        lc = self.lc()
        lc._discover()
        self.assertEqual(lc.host, OLD)

    def test_two_different_matching_sources_leave_the_address_unchanged(self):
        self.net(lambda d, m: [(status(NEW), NEW), (status(OTHER), OTHER)])
        lc = self.lc()
        lc._discover()
        self.assertEqual(lc.host, OLD)
        self.assertFalse(os.path.exists(self.cache))
        self.assertIn("ambiguous", self.out.getvalue())

    def test_the_machines_own_request_heard_back_is_not_a_unit(self):
        ifaces = [("eth0", "198.51.100.77", "198.51.100.255"),
                  ("wlan0", "192.0.2.103", "192.0.2.255")]
        own = {"198.51.100.77", "192.0.2.103", "127.0.0.1", "198.51.100.9"}

        def script(dest, msg):
            # Every request is heard back from the sender's own address, as it appears
            # on the wire (it carries Cmd 100 and our DevCode but no status fields).
            echo = (json.dumps(msg).encode(), msg["IP"])
            return [echo, (status(NEW), NEW)] if dest == "198.51.100.255" else [echo]
        self.net(script)
        lc = self.lc()
        with mock.patch.object(L, "enumerate_interfaces", lambda: ifaces), \
             mock.patch.object(L, "own_addresses", lambda: own):
            lc._discover()
        self.assertEqual(lc.host, NEW)
        self.assertEqual(L.read_addr_cache(self.cache), NEW)

    def test_an_own_address_is_ignored_even_with_status_fields(self):
        self.net(lambda d, m: [(status("198.51.100.9"), "198.51.100.9")])
        lc = self.lc()
        with mock.patch.object(L, "own_addresses", lambda: {"198.51.100.9"}):
            lc._discover()
        self.assertEqual(lc.host, OLD)

    def test_a_foreign_reply_without_status_keys_is_not_adopted(self):
        bare = json.dumps({"Cmd": 100, "DevCode": CODE, "IP": NEW}).encode()
        self.net(lambda d, m: [(bare, NEW)])
        lc = self.lc()
        lc._discover()
        self.assertEqual(lc.host, OLD)
        self.assertFalse(os.path.exists(self.cache))

    def test_own_addresses_come_from_every_interface(self):
        data = [{"ifname": n, "addr_info": [{"local": ip}]}
                for n, ip in (("lo", "127.0.0.1"), ("tailscale0", "198.51.100.9"),
                              ("docker0", "198.51.100.17"), ("eth0", "198.51.100.77"))]
        res = mock.Mock(stdout=json.dumps(data))
        with mock.patch.object(L.subprocess, "run", return_value=res):
            self.assertEqual(REAL_OWN(), {"127.0.0.1", "198.51.100.9", "198.51.100.17",
                                          "198.51.100.77"})
        with mock.patch.object(L.subprocess, "run", side_effect=OSError):
            self.assertEqual(REAL_OWN(), set())

    def test_the_same_source_answering_twice_is_one_match(self):
        self.net(lambda d, m: [(status(NEW), NEW), (status(NEW), NEW)])
        lc = self.lc()
        lc._discover()
        self.assertEqual(lc.host, NEW)

    def test_successful_discovery_writes_cache_once_and_the_read_retries(self):
        writes = self.count_cache_writes()
        net = self.net(unit_at(NEW))
        lc = self.lc()
        for _ in range(2):
            self.assertIsNone(lc.call(LC.STATUS))     # silent at OLD
        r = lc.call(LC.STATUS)                        # third failure: discover, then retry
        self.assertEqual(r["Cmd"], 100)
        self.assertEqual(lc.host, NEW)
        self.assertEqual(writes, [NEW])
        self.assertEqual(L.read_addr_cache(self.cache), NEW)
        self.assertIn(f"{OLD} to {NEW}", self.out.getvalue())
        self.assertEqual(net.sent[-1][0], NEW)
        # Further reads use the new address and do not rewrite the cache.
        lc.call(LC.STATUS); lc.call(LC.STATUS)
        self.assertEqual(writes, [NEW])

    def test_an_unchanged_address_is_not_rewritten(self):
        self.put_cache(NEW)
        mtime = os.stat(self.cache).st_mtime_ns
        writes = self.count_cache_writes()
        self.net(unit_at(NEW))
        lc = self.lc()
        lc._discover()
        self.assertEqual(writes, [])
        self.assertEqual(os.stat(self.cache).st_mtime_ns, mtime)

    def test_discovery_never_raises(self):
        lc = self.lc()
        with mock.patch.object(LC, "_discover", side_effect=RuntimeError("boom")):
            lc._maybe_discover()
        with mock.patch.object(L, "enumerate_interfaces", lambda: []):
            lc._discover()

    def test_interface_parsing_skips_unusable_interfaces(self):
        data = [{"ifname": n, "addr_info": [dict(local="192.0.2.2", **({"broadcast": "192.0.2.255"} if b else {}))]}
                for n, b in (("lo", True), ("tailscale0", True), ("docker0", True), ("br-ab", True),
                             ("veth1", True), ("wlan1", False), ("eth0", True))]
        res = mock.Mock(stdout=json.dumps(data))
        with mock.patch.object(L.subprocess, "run", return_value=res):
            self.assertEqual(REAL_ENUMERATE(),
                             [("eth0", "192.0.2.2", "192.0.2.255")])
        with mock.patch.object(L.subprocess, "run", side_effect=OSError):
            self.assertEqual(REAL_ENUMERATE(), [])


class ReplyIdentity(Base):
    def test_reply_with_wrong_devcode_is_ignored_on_a_call(self):
        self.net(lambda d, m: [(status(d, code="SOMEONE-ELSE"), d)])
        self.assertIsNone(self.lc(host=NEW)._call_once(100, timeout=0.1))

    def test_reply_with_our_devcode_or_none_is_accepted(self):
        self.net(lambda d, m: [(status(d), d)])
        self.assertIsNotNone(self.lc(host=NEW)._call_once(100, timeout=0.1))
        self.net(lambda d, m: [(json.dumps({"Cmd": 100}).encode(), d)])
        self.assertIsNotNone(self.lc(host=NEW)._call_once(100, timeout=0.1))


class WriteGate(Base):
    def test_write_without_a_recent_read_reads_first(self):
        net = self.net(lambda d, m: [(json.dumps({"Cmd": m["Cmd"], "DevCode": CODE, "Ret": 0}).encode(), d)])
        lc = self.lc(host=NEW)
        ok, reply = lc.set_config({"LowBatterySoc": 200}, ratelimit_state=os.path.join(
            os.path.dirname(self.cache), "rl.json"))
        self.assertTrue(ok)
        self.assertEqual([m["Cmd"] for _, m in net.sent], [0x64, 0x82])

    def test_a_recent_read_allows_the_write_without_another_read(self):
        net = self.net(lambda d, m: [(json.dumps({"Cmd": m["Cmd"], "DevCode": CODE, "Ret": 0}).encode(), d)])
        lc = self.lc(host=NEW)
        lc.read_status()
        net.sent.clear()
        lc.call(0x82, {"X": 1})
        self.assertEqual([m["Cmd"] for _, m in net.sent], [0x82])

    def test_an_old_read_does_not_count(self):
        net = self.net(lambda d, m: [(json.dumps({"Cmd": m["Cmd"], "DevCode": CODE, "Ret": 0}).encode(), d)])
        lc = self.lc(host=NEW)
        lc.read_status()
        lc._last_ok_read -= L.WRITE_READ_MAX_AGE_S + 1
        net.sent.clear()
        lc.call(0x82, {"X": 1})
        self.assertEqual([m["Cmd"] for _, m in net.sent], [0x64, 0x82])

    def test_write_is_refused_when_the_read_fails_and_reports_like_a_lost_ack(self):
        net = self.net(silent)
        lc = self.lc(host=NEW)
        with mock.patch.object(LC, "READ_ATTEMPTS", 2):
            ok, reply = lc.set_config({"LowBatterySoc": 200}, ratelimit_state=os.path.join(
                os.path.dirname(self.cache), "rl.json"))
        self.assertEqual((ok, reply), (False, None))
        self.assertNotIn(0x82, [m["Cmd"] for _, m in net.sent])

    def test_timer_write_is_refused_when_the_read_fails(self):
        net = self.net(silent)
        lc = self.lc(host=NEW)
        with mock.patch.object(LC, "READ_ATTEMPTS", 1), mock.patch.object(LC, "TIMER_WRITE_ATTEMPTS", 1):
            ok = lc._timer_write({"Rept": {}}, lambda slots: True)
        self.assertFalse(ok)
        self.assertNotIn(0x87, [m["Cmd"] for _, m in net.sent])

    def test_a_write_is_never_sent_to_a_broadcast_address(self):
        net = self.net(lambda d, m: [(status(d), d)])
        for host in ("198.51.100.255", "255.255.255.255"):
            lc = self.lc(host=host)
            lc._last_ok_read, lc._last_ok_host = REAL_TIME(), host
            self.assertIsNone(lc.call(0x82, {"X": 1}))
            self.assertIsNone(lc.call(0x87, {"X": 1}))
            self.assertIsNone(lc.call(0x8a, {"X": 1}))
        self.assertEqual(net.sent, [])

    def test_writes_never_trigger_discovery(self):
        self.net(silent)
        lc = self.lc()
        with mock.patch.object(LC, "_discover") as disc, mock.patch.object(LC, "READ_ATTEMPTS", 1):
            lc._last_ok_read, lc._last_ok_host = REAL_TIME(), lc.host
            for _ in range(10):
                lc.call(0x82, {"X": 1})
                lc.call(0x87, {"X": 1})
            disc.assert_not_called()
            self.assertEqual(lc._fail_streak, 0)

    def test_a_write_to_a_new_address_needs_a_read_from_that_address(self):
        net = self.net(lambda d, m: [(json.dumps({"Cmd": m["Cmd"], "DevCode": CODE, "Ret": 0}).encode(), d)])
        lc = self.lc()
        lc.read_status()                       # good read at OLD
        self.put_cache(NEW)                    # another process found the unit elsewhere
        net.sent.clear()
        lc.call(0x82, {"X": 1})
        self.assertEqual([(d, m["Cmd"]) for d, m in net.sent], [(NEW, 0x64), (NEW, 0x82)])


if __name__ == "__main__":
    unittest.main()
