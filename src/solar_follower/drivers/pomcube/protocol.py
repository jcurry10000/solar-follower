#!/usr/bin/env python3
"""
Pomcube LOCAL UDP client: read and write the unit over the LAN, with no vendor cloud.

The unit answers plaintext JSON commands on UDP port 11018. Every command is a JSON
object with an integer "Cmd". The client adds DevId and DevCode (both set to the
device's DevCode, which is not its serial number), the sender's IP, a Time stamp and a
Timezone offset. The unit authorizes a command by its DevCode. No encryption, key or
token is involved. See docs/drivers/pomcube-protocol.md for the commands and fields this code uses.

REACHABILITY: the unit's address is not fixed, so `LocalControl` finds it by itself. An
instance that was not given an explicit host starts from the shared address cache file
(<data dir>/unit_addr.json), then from the environment variable POMCUBE_LOCAL_IP if it is
set. After three consecutive reads that get no answer, or at once when no address is
known, it sends one status request to the broadcast address of each of the machine's own
IPv4 networks and adopts the address of the single unit that answers with our DevCode. It
writes the cache only when the address changes, so the other services pick up the new
address. It runs discovery at most once per 300 seconds across all processes. A host
passed explicitly (for example a command line --host) is pinned: that instance never
reads the cache and never runs discovery. A write goes only to an address that answered a
read within the last 600 seconds, and never to a broadcast address.
"""
import socket, json, os, sys, time, argparse, subprocess, ipaddress
from solar_follower.common.env import load_env, data_path
from solar_follower.common import ratelimit as _ratelimit
from solar_follower.common import portlock as _portlock
from solar_follower.drivers.pomcube import unitclock as _unitclock

UNI_PORT = 0x2b0a  # 11018

# Every process that talks to the unit must bind UNI_PORT to hear the reply, and the
# most-recent binder wins -- so they take turns under this lock. See portlock.hold().
PORT_LOCK_NAME = "pomcube_udp_11018"

# Hard floor UNDER whatever cadence the calling controller uses -- defense in depth
# (see solar_follower.common.ratelimit), not a substitute for the controller's own gating.
# Rapid config churn could interact badly with the unit's own firmware state machine,
# so writes are spaced out.
SET_CONFIG_MIN_INTERVAL_S = 60
# Timer writes (Cmd 135) go through a DIFFERENT command than setDeviceConfig and so are
# not covered by the config limiter above. A control loop driving timers to follow the home
# load could otherwise write as fast as it ticks, with nothing underneath it -- the same
# unguarded shape that let a crash-looping controller poll the unit far too often and
# destroy the logger's samples. This is a SAFETY FLOOR, not the control interval:
# the policy layer should pace itself well above it (deadband + its own minimum gap).
SET_TIMER_MIN_INTERVAL_S = 30
DEFAULT_RATELIMIT_STATE = data_path("battery_write_ratelimit.json")

# Shared record of where the unit was last found, read by every service on the machine.
DEFAULT_ADDR_CACHE = data_path("unit_addr.json")
# Consecutive read calls that returned nothing before a discovery is attempted.
DISCOVERY_AFTER_FAILURES = 3
# At most one discovery attempt per this many seconds, counted across all processes.
DISCOVERY_MIN_INTERVAL_S = 300
# How long discovery listens for answers after sending its requests.
DISCOVERY_WINDOW_S = 3.0
# A write needs a successful read from the same address within this many seconds.
WRITE_READ_MAX_AGE_S = 600
# Commands that change the unit: setDeviceConfig, setDeviceTimerConfig, setArm.
WRITE_CMDS = frozenset({0x82, 0x87, 0x8a})
# Interface names that never lead to the unit.
_SKIP_IFACE_PREFIXES = ("lo", "tailscale", "docker", "br-", "veth")

# Read commands the command line can send. Writes go through LocalControl's own methods.
READ_CMDS = {
    "status":       0x64,  # live power and state of charge
    "info":         0x65,  # device information
    "config":       0x6e,  # the device configuration object
    "timers":       0x88,  # the schedule (timer slot) list
}

from solar_follower.common.db import is_private_key as _is_private_key


def _redacted(obj):
    """A copy that is safe to PRINT: every identifier/credential value (Token, DevId,
    DevCode, DevSN, IP, ...) replaced by a marker, at any depth. The field names stay so
    a trace still shows the shape of what was sent or received."""
    if isinstance(obj, dict):
        return {k: "<redacted>" if _is_private_key(k) else _redacted(v)
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redacted(v) for v in obj]
    return obj

def _valid_unit_ip(value):
    """True when `value` is a dotted IPv4 address that could be the unit: not a
    broadcast address, not loopback, not unspecified."""
    if not isinstance(value, str):
        return False
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_unspecified or ip.is_multicast
                or str(ip).endswith(".255") or str(ip) == "255.255.255.255")


def read_addr_cache(path=None):
    """The unit's cached address string, or None when the file is missing, unreadable,
    not a JSON object, or holds something that is not a usable IPv4 address."""
    try:
        with open(path or DEFAULT_ADDR_CACHE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    ip = data.get("ip") if isinstance(data, dict) else None
    return ip if _valid_unit_ip(ip) else None


def write_addr_cache(ip, path=None):
    """Record `ip` and the time of writing. Writes a temporary file and renames it, so a
    reader never sees a half-written file. Returns True on success; a disk error is
    reported on stdout and returns False instead of raising."""
    path = path or DEFAULT_ADDR_CACHE
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump({"ip": ip, "confirmed_at": int(time.time())}, f)
        os.replace(tmp, path)
        return True
    except OSError as e:
        print(f"   [discovery] could not write the address cache ({type(e).__name__}: {e})",
              flush=True)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def own_addresses():
    """The set of every IPv4 address configured on this machine, on all interfaces
    including loopback, tailscale and docker ones, read from `ip -j -4 addr show`.
    Discovery uses it to recognise its own broadcast request when the machine hears it
    back. Returns an empty set when the command fails."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True,
                             text=True, timeout=5).stdout
        data = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    return {a["local"] for itf in (data if isinstance(data, list) else [])
            if isinstance(itf, dict)
            for a in itf.get("addr_info", [])
            if isinstance(a, dict) and isinstance(a.get("local"), str)}


# A real status reply carries at least one of these; our own request does not.
_STATUS_KEYS = ("Battery", "Solar", "Grid", "Load")


def enumerate_interfaces():
    """[(name, own_ip, broadcast_ip)] for this machine's IPv4 interfaces that have a
    broadcast address, read from `ip -j -4 addr show`. Loopback, tailscale, docker,
    bridge and veth interfaces are left out. Returns [] when the command fails."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True,
                             text=True, timeout=5).stdout
        data = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    found = []
    for itf in data if isinstance(data, list) else []:
        name = itf.get("ifname", "") if isinstance(itf, dict) else ""
        if not name or name.startswith(_SKIP_IFACE_PREFIXES):
            continue
        for a in itf.get("addr_info", []):
            if isinstance(a, dict) and a.get("local") and a.get("broadcast"):
                found.append((name, a["local"], a["broadcast"]))
    return found


class LocalControl:
    """Local read and write over the LAN, with no vendor cloud.

    Working recipe, as observed on one installation:
      - transport: plaintext JSON, UDP to unit:11018, listen on :11018
      - identity : DevId == DevCode == the device DevCode (not the serial number); a
                   command that names the serial number gets no reply
      - reads    : Cmd 0x64 status, 0x6e getDeviceConfig
      - write    : Cmd 0x82 setDeviceConfig, a field-level patch, acknowledged with
                   {"Cmd":130,"Ret":0}
      - a heartbeat is not required for control
    State-of-charge config fields are in units of 0.1% (LowBatterySoc 200 is 20%).
    """
    STATUS = 0x64
    GET_CONFIG = 0x6e
    SET_CONFIG = 0x82

    # Defaults that make an instance built without __init__ (as some tests do) behave as
    # a pinned instance that has never read.
    _pinned = True
    _cache_path = None
    _fail_streak = 0
    _last_ok_read = 0.0
    _last_ok_host = None

    def __init__(self, env, host=None, devcode=None, tz=None, timeout=5.0,
                 lock_timeout=30.0, addr_cache_path=None):
        """REACHABILITY: if `host` is given the instance is pinned to it; it never reads
        the address cache and never runs discovery. Otherwise the starting address is
        the first of: the cache file (`addr_cache_path`, default <data dir>/
        unit_addr.json) and the environment variable POMCUBE_LOCAL_IP. When neither
        exists the address is unknown (None) and the first read runs discovery.
        Before each call an unpinned instance re-reads the cache, so an address found
        by another process is used. After DISCOVERY_AFTER_FAILURES consecutive read
        calls with no answer, it runs discovery (see _discover), which is limited to
        one attempt per DISCOVERY_MIN_INTERVAL_S across all processes. Writes never
        trigger discovery and go only to an address that answered a read recently."""
        self.devcode = devcode or env.get('POMCUBE_DEV_CODE')
        if not self.devcode:
            raise ValueError("POMCUBE_DEV_CODE required (the unit's DevCode; see "
                             "docs/HOWTO-SETUP.md)")
        self._pinned = bool(host)
        self._cache_path = addr_cache_path or DEFAULT_ADDR_CACHE
        if self._pinned:
            self.host = host
        else:
            self.host = (read_addr_cache(self._cache_path)
                         or env.get('POMCUBE_LOCAL_IP') or None)
        # None (the default): send this machine's CURRENT offset on every command, so it
        # follows daylight saving; see unitclock.py.
        self.tz = tz
        self.timeout = timeout
        self.lock_timeout = lock_timeout   # max wait for the shared UDP port (fail-open)
        self.last_attempts = 0             # attempts the most recent call() needed
        # No socket is created or bound here (see _call_once): holding the port for the
        # life of the process starves every other process that talks to the unit.

    def _my_ip(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((self.host, 1)); return s.getsockname()[0]
        finally:
            s.close()

    def _call_once(self, cmd, fields=None, timeout=None):
        """One request/reply exchange on a FRESH socket; the reply map, or None.

        Binds UNI_PORT for this one exchange and closes it, rather than binding once
        in __init__ and holding it for the whole process's life. The unit replies to
        the fixed port 11018 regardless of who's asking, so two LONG-LIVED processes
        each bound there (e.g. the logger and the adaptive controller, both always-on
        systemd services) permanently starve one another: Linux's SO_REUSEADDR (not
        SO_REUSEPORT) routes ALL subsequent traffic to whichever socket bound MOST
        RECENTLY, not round-robin. Observed on one installation: `ss -ulnp` showed both
        processes bound, and the logger's reads failed almost every time after the
        controller started.

        The per-call bind narrows the collision window to the duration of one exchange
        but does NOT close it. Measured on one installation, samples landing within 5 s of
        another process's poll came back ok only about 19% of the time, against about 77%
        when clear of one. `call()` wraps this in the cross-process port lock that does.
        """
        m = dict(fields or {})
        m.update({"Cmd": cmd, "DevId": self.devcode, "DevCode": self.devcode,
                  "IP": self._my_ip(), "Time": int(time.time()),
                  "Timezone": self.tz if self.tz is not None else _unitclock.command_offset()})
        # The address a genuine reply must come from. Resolved so a host NAME in the env
        # still compares equal to the dotted address recvfrom reports; a dotted address
        # comes back unchanged without a lookup.
        peer = socket.gethostbyname(self.host)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(('0.0.0.0', UNI_PORT))
            sock.sendto(json.dumps(m, separators=(',', ':')).encode('utf-8'),
                       (self.host, UNI_PORT))
            end = time.time() + (timeout or self.timeout)
            while time.time() < end:
                sock.settimeout(max(0.1, end - time.time()))
                try:
                    data, addr = sock.recvfrom(65535)
                except socket.timeout:
                    break
                # This port is bound on 0.0.0.0, so anything on the segment can land a
                # datagram here. Only the unit's own address may answer for the unit: a
                # frame from anyone else with the right Cmd would otherwise be taken as
                # its config, its slot list, or the ack for a write. Keep waiting.
                if addr[0] != peer:
                    continue
                try:
                    obj = json.loads(data.rstrip(b'\x00').decode('utf-8', 'replace'))
                except Exception:
                    continue
                # Valid JSON that is not an object (a bare number, a list, a string) has
                # no Cmd to correlate on; .get() on it raised AttributeError out of call().
                if not isinstance(obj, dict):
                    continue
                # A reply that names a different device is not ours, even from the
                # right address; keep waiting for one that is.
                dc = obj.get("DevCode")
                if dc is not None and str(dc) != str(self.devcode):
                    continue
                if obj.get("Cmd") == cmd:  # correlate; ignore unsolicited status frames
                    return obj
            return None
        finally:
            sock.close()

    def call(self, cmd, fields=None, timeout=None, attempts=1, retry_wait_s=1.0):
        """Send a plaintext command under the port lock; return the reply map or None.

        `attempts` > 1 retries a silent exchange -- UDP over a wireless link drops
        the odd datagram, and one lost packet should not become a permanent hole in the
        time series. READS set it (see read_status/read_config); writes deliberately do
        not, so a `set_config` that got no ack is reported to the caller rather than
        being re-sent blind.

        An unpinned instance first takes up any address another process stored in the
        cache. A read that gets no answer is counted, and the third consecutive one
        triggers discovery; if that yields a different address, the read is tried once
        more there. A write returns None without sending when the address has not
        answered a read recently (see _write_allowed); it never triggers discovery.
        """
        is_write = cmd in WRITE_CMDS
        if not self._pinned:
            self._refresh_from_cache()
        if self.host is None:
            # The address is not known yet (no cache file, no POMCUBE_LOCAL_IP). A write
            # never searches. A read searches the local networks for the unit.
            if is_write:
                return None
            self._maybe_discover()
            self._refresh_from_cache()
            if self.host is None:
                return None
        if is_write and not self._write_allowed():
            return None
        r = self._send_attempts(cmd, fields, timeout, attempts, retry_wait_s)
        if is_write:
            return r
        if r is not None:
            self._fail_streak = 0
            self._last_ok_read = time.time()
            self._last_ok_host = self.host
            return r
        if self._pinned:
            return None
        self._fail_streak += 1
        if self._fail_streak < DISCOVERY_AFTER_FAILURES:
            return None
        before = self.host
        self._maybe_discover()
        self._refresh_from_cache()
        if self.host == before:
            return None
        self._fail_streak = 0
        r = self._send_attempts(cmd, fields, timeout, attempts, retry_wait_s)
        if r is not None:
            self._last_ok_read = time.time()
            self._last_ok_host = self.host
        return r

    def _send_attempts(self, cmd, fields, timeout, attempts, retry_wait_s):
        n = max(1, attempts)
        for i in range(n):
            with _portlock.hold(PORT_LOCK_NAME, timeout_s=self.lock_timeout):
                r = self._call_once(cmd, fields, timeout)
            if r is not None:
                # How hard the link made us work for this reply. Recorded rather than
                # printed so a caller can persist it: a rising attempt count is the early
                # warning that the radio is degrading, visible long before it starts
                # costing whole samples.
                self.last_attempts = i + 1
                return r
            if i + 1 < n:
                time.sleep(retry_wait_s)
        self.last_attempts = n
        return None

    # ---- finding the unit ---------------------------------------------------------------
    def _refresh_from_cache(self):
        """Take the cached address when it differs from the one in use."""
        ip = read_addr_cache(self._cache_path)
        if ip and ip != self.host:
            print(f"   [discovery] using the address another process stored: "
                  f"{self.host} -> {ip}", flush=True)
            self.host = ip

    def _write_allowed(self):
        """True when this address answered a read within WRITE_READ_MAX_AGE_S. If it has
        not, one status read is made first. A broadcast or unusable address is refused
        without sending anything."""
        if not _valid_unit_ip(self.host) and self._looks_like_ip(self.host):
            print(f"   [write refused] {self.host} is not a unit address", flush=True)
            return False
        if self._last_ok_host == self.host and time.time() - self._last_ok_read <= WRITE_READ_MAX_AGE_S:
            return True
        if self.read_status() is None:
            print("   [write refused] the unit did not answer a read first", flush=True)
            return False
        return self._last_ok_host == self.host

    @staticmethod
    def _looks_like_ip(host):
        try:
            ipaddress.IPv4Address(host)
            return True
        except ValueError:
            return False

    def _maybe_discover(self):
        """Run discovery unless one was attempted within DISCOVERY_MIN_INTERVAL_S by any
        process. Never raises."""
        state = os.path.splitext(self._cache_path)[0] + "_discovery.json"
        try:
            _ratelimit.check_and_record("unit_discovery", DISCOVERY_MIN_INTERVAL_S, state)
        except _ratelimit.RateLimitExceeded:
            return
        except Exception as e:
            print(f"   [discovery] skipped ({type(e).__name__}: {e})", flush=True)
            return
        try:
            self._discover()
        except Exception as e:
            print(f"   [discovery] failed ({type(e).__name__}: {e})", flush=True)

    def _discover(self):
        """Ask every local IPv4 network where the unit is, and adopt the answer.

        Sends one status request to each interface's broadcast address, with IP set to
        that interface's own address, and listens for DISCOVERY_WINDOW_S seconds. A
        reply counts only if it is a JSON object with Cmd 100, our DevCode and at least one
        of the status keys Battery, Solar, Grid or Load, from a private IPv4 source
        address that is not one of this machine's own addresses. Exactly one distinct such address is adopted and
        cached; none leaves the current address; several are logged as ambiguous and
        also leave it."""
        ifaces = enumerate_interfaces()
        if not ifaces:
            print("   [discovery] no usable network interface found", flush=True)
            return
        tz = self.tz if self.tz is not None else _unitclock.command_offset()
        own = own_addresses()
        matches = set()
        with _portlock.hold(PORT_LOCK_NAME, timeout_s=self.lock_timeout):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind(('0.0.0.0', UNI_PORT))
                for name, own_ip, bcast in ifaces:
                    m = {"Cmd": self.STATUS, "DevId": self.devcode, "DevCode": self.devcode,
                         "IP": own_ip, "Time": int(time.time()), "Timezone": tz}
                    try:
                        sock.sendto(json.dumps(m, separators=(',', ':')).encode('utf-8'),
                                    (bcast, UNI_PORT))
                    except OSError as e:
                        print(f"   [discovery] send on {name} failed ({e})", flush=True)
                end = time.time() + DISCOVERY_WINDOW_S
                while time.time() < end:
                    sock.settimeout(max(0.05, end - time.time()))
                    try:
                        data, addr = sock.recvfrom(65535)
                    except socket.timeout:
                        break
                    src = addr[0]
                    try:
                        ip = ipaddress.IPv4Address(src)
                        obj = json.loads(data.rstrip(b'\x00').decode('utf-8', 'replace'))
                    except Exception:
                        continue
                    # The machine hears its own broadcast request, which has Cmd 100 and
                    # our DevCode too. It is not a reply: it comes from one of our own
                    # addresses and has none of the status fields.
                    if src in own:
                        continue
                    if (isinstance(obj, dict) and obj.get("Cmd") == self.STATUS
                            and any(k in obj for k in _STATUS_KEYS)
                            and str(obj.get("DevCode")) == str(self.devcode)
                            and ip.is_private and not ip.is_loopback):
                        matches.add(src)
            finally:
                sock.close()
        if not matches:
            print(f"   [discovery] no unit answered; keeping {self.host}", flush=True)
        elif len(matches) > 1:
            print(f"   [discovery] ambiguous, {len(matches)} addresses answered "
                  f"({', '.join(sorted(matches))}); keeping {self.host}", flush=True)
        else:
            new = next(iter(matches))
            old = self.host
            self.host = new
            if read_addr_cache(self._cache_path) != new:
                write_addr_cache(new, self._cache_path)
            print(f"   [discovery] unit found: address changed from {old} to {new}"
                  if old != new else f"   [discovery] unit confirmed at {new}", flush=True)

    # Retry budget for READS over a wireless link. Tuned on one installation; adjust for
    # yours. A sample fails only when every attempt fails, and each attempt is a request
    # plus a reply, so
    #     p(sample fails) = (1 - (1-loss)^2) ^ attempts
    # which at 3 attempts predicts 4.7% failed samples at 20% packet loss and 26% at 40%
    # loss. Measured failure rates on a marginal link matched this model, so the losses
    # were ordinary radio loss and not the unit being busy or poller contention.
    #
    # 8 attempts takes a 40%-loss link from 26% failed samples to 2.8%. The per-attempt
    # timeout is short because the measured round-trip time on a healthy link is
    # 3.5-37 ms, so a long timeout only bought time for a unit that had already gone
    # quiet. 8 x 2.5 s + 7 x 0.4 s = 22.8 s is the worst case, inside a 60 s poll
    # interval. None of this is a substitute for fixing the radio link; it is a floor
    # under it.
    READ_ATTEMPTS = 8
    READ_TIMEOUT_S = 2.5
    READ_RETRY_WAIT_S = 0.4

    def read_status(self, attempts=None, timeout=None):
        return self.call(self.STATUS, attempts=attempts or self.READ_ATTEMPTS,
                         timeout=timeout or self.READ_TIMEOUT_S,
                         retry_wait_s=self.READ_RETRY_WAIT_S)

    def read_config(self, attempts=None):
        cfg = self.call(self.GET_CONFIG, attempts=attempts or self.READ_ATTEMPTS,
                        timeout=self.READ_TIMEOUT_S,
                        retry_wait_s=self.READ_RETRY_WAIT_S)
        _unitclock.remember_location(cfg)   # the zone each command's Timezone is worked out in
        return cfg

    def set_config(self, fields, ratelimit_state=DEFAULT_RATELIMIT_STATE):
        """Field-level PATCH. Returns (ok, reply); ok == True when Ret == 0.

        RATE-LIMITED (see solar_follower.common.ratelimit): raises RateLimitExceeded if called
        again within SET_CONFIG_MIN_INTERVAL_S of the last successful call -- a hard
        floor under any controller-level gating, so a bug can't turn into rapid-fire
        config writes against the unit's firmware."""
        if not isinstance(fields, dict) or not fields:
            raise ValueError("fields must be a non-empty dict")
        if ratelimit_state is not None:     # None: the caller's safety gate enforces it
            _ratelimit.check_and_record("battery_set_config", SET_CONFIG_MIN_INTERVAL_S,
                                        ratelimit_state)
        r = self.call(self.SET_CONFIG, fields)
        ok = bool(r) and str(r.get("Ret")) in ("0", "0.0")
        return ok, r

    # ---- schedules (timer slots) -------------------------------------------------------
    # Observed on one installation: a Create fires on time and holds battery plus PV at the
    # slot's watts (it does NOT load-follow; the surplus is exported), and a Delete removes
    # slots, including ones the vendor app cannot delete. The write only works when
    # "Rept" is an object keyed by the action, not a list.
    GET_TIMERS = 0x88
    SET_TIMERS = 0x87

    @staticmethod
    def parse_timers(reply):
        """{timer_id: {StartTime, EndTime, Power, Week, Valid}} from a 0x88 reply, or None
        when the reply does not carry a slot list.

        None means UNKNOWN and must never be read as "no slots". A reply with no "Rept"
        (`{"Cmd":136,"Ret":1}`, `{"Cmd":136}`), or with one that is not a list/object of
        slot objects, used to parse to {} -- and {} is exactly what a verified Delete
        looks for, so a refused or truncated read reported a live slot as gone. Only a
        "Rept" that really is a list (possibly empty) or an object counts as an answer.
        """
        if not isinstance(reply, dict):
            return None
        rept = reply.get("Rept")
        if isinstance(rept, dict):
            entries = [rept]
        elif isinstance(rept, list):
            entries = rept
        else:
            return None
        out = {}
        for e in entries:
            if not isinstance(e, dict):
                return None
            for tid, v in e.items():
                if isinstance(v, dict):
                    out[str(tid)] = {k: v.get(k) for k in
                                     ("StartTime", "EndTime", "Power", "Week", "Valid")}
        return out

    @staticmethod
    def timer_payload(action, timer_id, start_ts=None, end_ts=None, watts=None,
                      week="", valid=1):
        """The Cmd 135 fields for Create / Modify / Delete. watts < 0 = discharge."""
        tid = str(timer_id)
        if action == "Delete":
            return {"Rept": {"Delete": [tid], "List": {}}}
        if action not in ("Create", "Modify"):
            raise ValueError("action must be Create, Modify or Delete")
        timer = {"StartTime": int(start_ts), "EndTime": int(end_ts), "Power": int(watts),
                 "Week": week, "Valid": int(valid), "TimeId": tid, "Time": tid}
        return {"Rept": {action: [tid], "List": {tid: timer}}}

    def read_timers(self):
        """Current slots; None if the unit did not answer OR answered without a slot list
        (see parse_timers). None is "unknown" -- callers must not treat it as "no slots"."""
        r = self.call(self.GET_TIMERS, attempts=self.READ_ATTEMPTS,
                      timeout=self.READ_TIMEOUT_S, retry_wait_s=self.READ_RETRY_WAIT_S)
        return self.parse_timers(r)

    TIMER_WRITE_ATTEMPTS = 5
    TIMER_RETRY_WAIT_S = 8.0

    def _timer_write(self, fields, check):
        """Send, then VERIFY against a fresh 0x88 read (Ret 0 alone proves nothing); resend
        until `check(slots)` is satisfied. Checked BEFORE each resend, so a write that
        landed but lost its ack is never duplicated. Retries are required, not defensive:
        on one installation a Create was lost outright on a wireless link, and a Delete
        once took four sends.

        `check` is a predicate on the slot list rather than a presence flag because a
        Modify leaves presence unchanged -- verifying "the slot exists" would pass on the
        FIRST read, before anything was even sent, and report success for a write that
        never happened. Each caller states what its own success looks like.
        """
        for i in range(self.TIMER_WRITE_ATTEMPTS):
            slots = self.read_timers() if i else None
            if slots is not None and check(slots):
                return True
            self.call(self.SET_TIMERS, fields)
            time.sleep(2)
            slots = self.read_timers()
            if slots is not None and check(slots):
                return True
            time.sleep(self.TIMER_RETRY_WAIT_S)
        return False

    @staticmethod
    def _presence_check(timer_id, want_present):
        tid = str(timer_id)
        return lambda slots: (tid in slots) == want_present

    @staticmethod
    def _power_check(timer_id, watts):
        """A Modify landed when the slot reports the power we asked for."""
        tid = str(timer_id)

        def ok(slots):
            s = slots.get(tid)
            if not s:
                return False
            try:
                return int(float(s.get("Power"))) == int(watts)
            except (TypeError, ValueError):
                return False
        return ok

    @staticmethod
    def _modify_check(timer_id, start_ts, end_ts, watts):
        """A Modify landed when the slot reports the power AND the window we asked for.

        Power alone is not enough: a renewal is a Modify with the SAME watts and a later
        EndTime, so a power-only check passes on the read taken before anything is sent
        and reports a lost renewal as landed -- and the slot then expires under a
        controller that believes it extended it.

        The times are compared as the integer unix seconds timer_payload() sends. This
        code assumes the unit echoes them back in that same form; that has not been
        confirmed against every firmware. A missing or non-numeric echo counts as a
        mismatch, never as a pass.
        """
        tid = str(timer_id)
        power_ok = LocalControl._power_check(tid, watts)

        def same(echoed, sent):
            try:
                return int(float(echoed)) == int(sent)
            except (TypeError, ValueError):
                return False

        def ok(slots):
            s = slots.get(tid)
            return (bool(s) and power_ok(slots)
                    and same(s.get("StartTime"), start_ts)
                    and same(s.get("EndTime"), end_ts))
        return ok

    def create_timer(self, start_ts, end_ts, watts, week="", timer_id=None,
                     ratelimit_state=DEFAULT_RATELIMIT_STATE):
        """One slot; week "" = one-shot, "0,1,2,3,4,5,6," = every day. Returns (ok, id).

        Rate-limited as one OPERATION: the gate is here rather than in _timer_write so a
        retry chasing a lost ack is never itself throttled."""
        if ratelimit_state is not None:     # None: the caller's safety gate enforces it
            _ratelimit.check_and_record("battery_set_timer", SET_TIMER_MIN_INTERVAL_S,
                                        ratelimit_state)
        tid = str(timer_id or int(time.time()))
        ok = self._timer_write(self.timer_payload("Create", tid, start_ts, end_ts, watts, week),
                               self._presence_check(tid, True))
        return ok, tid

    def modify_timer(self, timer_id, start_ts, end_ts, watts, week="",
                     ratelimit_state=DEFAULT_RATELIMIT_STATE):
        """Retarget a LIVE slot in place -- observed to change delivered power on the
        fly (500 -> 1500 -> 2500 -> 3500 W on one slot, each landing within ~15 s).
        That makes resizing one write instead of a delete plus a create, which is why the
        pre-positioner can afford to track a cycle at all."""
        if ratelimit_state is not None:     # None: the caller's safety gate enforces it
            _ratelimit.check_and_record("battery_set_timer", SET_TIMER_MIN_INTERVAL_S,
                                        ratelimit_state)
        tid = str(timer_id)
        return self._timer_write(
            self.timer_payload("Modify", tid, start_ts, end_ts, watts, week),
            self._modify_check(tid, start_ts, end_ts, watts))

    def delete_timer(self, timer_id, ratelimit_state=DEFAULT_RATELIMIT_STATE):
        """Remove a slot. Rate-limited in its OWN bucket, not create/modify's.

        Delete is the safe direction -- it is how a discharge gets stopped -- so it must
        never be refused because a create or a modify went out a moment earlier. Sharing
        one bucket meant a slot written in error could not be withdrawn for up to
        SET_TIMER_MIN_INTERVAL_S. The floor still applies delete-after-delete, so a loop
        cannot hammer the unit with deletes either."""
        if ratelimit_state is not None:     # None: the caller's safety gate enforces it
            _ratelimit.check_and_record("battery_delete_timer", SET_TIMER_MIN_INTERVAL_S,
                                        ratelimit_state)
        return self._timer_write(self.timer_payload("Delete", timer_id),
                                 self._presence_check(timer_id, False))


def main():
    ap = argparse.ArgumentParser(
        description="Read-only command line for the Pomcube local UDP protocol. "
                    "It never writes to the unit.")
    ap.add_argument("cmd", nargs="?", default="status", choices=sorted(READ_CMDS),
                    help="which read to send (default: status)")
    ap.add_argument("--host", default=None,
                    help="unit IP address (default: the address cache, then POMCUBE_LOCAL_IP, "
                         "then discovery by broadcast)")
    ap.add_argument("--devcode", default=None,
                    help="the unit's DevCode (default: POMCUBE_DEV_CODE)")
    ap.add_argument("--tz", type=int, default=None,
                    help="UTC offset to send (default: this machine's current offset)")
    ap.add_argument("--env-file", default=None,
                    help="environment file to read (default: the file named .env in the repo root)")
    ap.add_argument("--show-ids", action="store_true",
                    help="print identifier fields (DevCode, IP, ...) instead of masking them")
    args = ap.parse_args()
    env = load_env(args.env_file)
    try:
        lc = LocalControl(env, host=args.host, devcode=args.devcode, tz=args.tz)
    except ValueError as e:
        sys.exit(str(e))
    reply = lc.call(READ_CMDS[args.cmd], attempts=lc.READ_ATTEMPTS,
                    timeout=lc.READ_TIMEOUT_S, retry_wait_s=lc.READ_RETRY_WAIT_S)
    if reply is None:
        sys.exit(f"no answer from the unit (address: {lc.host or 'unknown'}). "
                 "Check POMCUBE_DEV_CODE and that this machine is on the unit's network.")
    print(json.dumps(reply if args.show_ids else _redacted(reply), indent=2))


if __name__ == "__main__":
    main()
