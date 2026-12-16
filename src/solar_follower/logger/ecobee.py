#!/usr/bin/env python3
"""
Ecobee collector -> same SQLite DB (indoor temp + HVAC runtime + setpoints).

Cloud-side (no LAN adjacency is needed) and NO
ecobee developer key -- ecobee shut that program down in 2024. Instead we use
the SAME Auth0 login the ecobee.com website uses, with ecobee's public web client_id.
Flow reverse-engineered by github.com/pjordanandrsn/ha-ecobee; ported here to a
standalone stdlib+requests collector.

  one-time:  python3 pomcube_ecobee.py --login      (interactive; email/pw [+OTP])
             -> saves a 1-year refresh token to the token file (chmod 600)
  ongoing :  python3 pomcube_ecobee.py --interval 300
             -> refresh -> GET /1/thermostat -> write the `hvac` table

Also logs per-SmartSensor occupancy + temperature (the `sensors` table) and can WRITE
setpoints via `set_hold()` / clear them via `resume_program()` -- see those functions'
docstrings for the hold-vs-firmware-program semantics. Manual CLI test:
  --set-hold-cool 74 --set-hold-heat 68 [--hold-type nextTransition|indefinite|holdHours --hold-hours 2]
  --resume-program [--resume-all]

UNOFFICIAL: uses ecobee's web Auth0 client for your own account. May break if ecobee
changes the flow. First --login run validates it live.
"""
import argparse, base64, getpass, hashlib, json, os, secrets, sqlite3, sys, tempfile, time
import urllib.parse
from solar_follower.common import ratelimit as _ratelimit
from solar_follower.common.env import data_path, default_db_path

# Hard floor UNDER the decision engine's own deadband/min_hold_interval_min -- see
# solar_follower.common.ratelimit's docstring: this is defense in depth, not a substitute for
# the engine deciding not to write. Never expected to trigger in normal operation
# (engine-level gating is much more conservative than this); only a backstop if it isn't.
MIN_WRITE_INTERVAL_S = 240
DEFAULT_RATELIMIT_STATE = data_path("ecobee_write_ratelimit.json")
# (connect, read) seconds for EVERY ecobee/Auth0 request. `requests` has no default
# timeout: one stalled socket would otherwise hang the collector, or the climate
# controller mid-write, forever -- with no exception for any guard to catch.
HTTP_TIMEOUT = (10, 30)

def _requests():
    try:
        import requests
        return requests
    except ImportError:
        sys.exit("needs `requests` (Debian or Raspberry Pi OS: sudo apt install -y python3-requests)")

# ---- constants (from ha-ecobee const.py) --------------------------------------
WEB_CLIENT_ID = "183eORFPlXyz9BbDZwqexHPBQoVjgadh"
AUTHORIZE_URL = "https://auth.ecobee.com/authorize"
RESUME_URL    = "https://auth.ecobee.com/authorize/resume"
IDENTIFIER_URL= "https://auth.ecobee.com/u/login/identifier"
PASSWORD_URL  = "https://auth.ecobee.com/u/login/password"
TOKEN_URL     = "https://auth.ecobee.com/oauth/token"
REDIRECT_URI  = "https://www.ecobee.com/home/authCallback"
AUDIENCE      = "https://prod.ecobee.com/api/v1"
SCOPES        = "openid smartRead smartWrite piiRead piiWrite offline_access"
API_THERMOSTAT= "https://api.ecobee.com/1/thermostat"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TOKEN = data_path("ecobee_token.json")


def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _state_from(location):
    """Pull the ?state=... out of a redirect Location."""
    q = urllib.parse.urlparse(location).query
    return urllib.parse.parse_qs(q).get("state", [None])[0]


class MFARequired(Exception):
    def __init__(self, url, state):
        self.url, self.state = url, state


# ---- interactive login (Auth0 authorization-code + PKCE) ----------------------
def login(token_path):
    requests = _requests()
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    verifier = _b64url(os.urandom(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())

    r = s.get(AUTHORIZE_URL, params={
        "response_type": "code", "client_id": WEB_CLIENT_ID,
        "redirect_uri": REDIRECT_URI, "audience": AUDIENCE, "scope": SCOPES,
        "state": secrets.token_urlsafe(16), "nonce": secrets.token_urlsafe(16),
        "code_challenge": challenge, "code_challenge_method": "S256",
        "prompt": "login",
    }, allow_redirects=False, headers={"Accept": "text/html"}, timeout=HTTP_TIMEOUT)
    # follow into the universal-login page to obtain the login `state`
    loc = r.headers.get("Location")
    while loc and "/u/login" not in loc and r.is_redirect:
        r = s.get(urllib.parse.urljoin("https://auth.ecobee.com", loc),
                  allow_redirects=False, timeout=HTTP_TIMEOUT)
        loc = r.headers.get("Location")
    state = _state_from(loc or r.url) or _state_from(r.url)
    if not state:
        # some flows land directly on the identifier page; scrape ?state= from URL
        state = urllib.parse.parse_qs(urllib.parse.urlparse(r.url).query).get("state",[None])[0]
    if not state:
        raise SystemExit("could not obtain Auth0 login state (flow may have changed)")

    email = (os.environ.get("ECOBEE_USER") or "").strip() or input("ecobee email: ").strip()
    hdr = {"Content-Type": "application/x-www-form-urlencoded",
           "Origin": "https://auth.ecobee.com", "Referer": IDENTIFIER_URL}

    r = s.post(IDENTIFIER_URL, params={"state": state},
               data={"state": state, "username": email,
                     "js-available": "true", "action": "default"},
               headers=hdr, allow_redirects=False, timeout=HTTP_TIMEOUT)
    state = _state_from(r.headers.get("Location", "")) or state

    pw = os.environ.get("ECOBEE_CRED") or getpass.getpass("ecobee password: ")
    r = s.post(PASSWORD_URL, params={"state": state},
               data={"state": state, "username": email, "password": pw,
                     "action": "default"}, headers=hdr, allow_redirects=False,
               timeout=HTTP_TIMEOUT)
    if r.status_code == 400:
        raise SystemExit("password rejected by ecobee/Auth0")
    loc = r.headers.get("Location", "")
    state = _state_from(loc) or state

    code = _follow_to_code(s, loc, state)
    tok = s.post(TOKEN_URL, data={
        "grant_type": "authorization_code", "client_id": WEB_CLIENT_ID,
        "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT_URI,
    }, headers={"Accept": "application/json"}, timeout=HTTP_TIMEOUT).json()
    if "refresh_token" not in tok:
        raise SystemExit(f"token exchange failed: {_token_error(tok)}")
    _save_token(token_path, tok)
    print(f"OK: refresh token saved to {token_path} (scope: {tok.get('scope')})")


def _follow_to_code(s, loc, state, max_hops=8):
    """Walk /authorize/resume + /u/* prompts (incl. MFA) until authCallback?code=."""
    for _ in range(max_hops):
        if loc and "authCallback" in loc:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
            if "code" in q:
                return q["code"][0]
        # MFA prompt?
        if loc and "/u/mfa" in loc:
            state = _state_from(loc) or state
            otp = (os.environ.get("ECOBEE_OTP") or "").strip()
            if not otp:
                if not sys.stdin.isatty():
                    raise SystemExit("MFA required: set ECOBEE_OTP=<code> and re-run (no TTY here)")
                otp = input("ecobee MFA code: ").strip()
            r = s.post(urllib.parse.urljoin("https://auth.ecobee.com", loc),
                       params={"state": state},
                       data={"state": state, "code": otp, "action": "default"},
                       headers={"Content-Type": "application/x-www-form-urlencoded",
                                "Origin": "https://auth.ecobee.com"},
                       allow_redirects=False, timeout=HTTP_TIMEOUT)
            loc = r.headers.get("Location", ""); state = _state_from(loc) or state
            continue
        # resume / generic prompt
        target = RESUME_URL if not loc else urllib.parse.urljoin("https://auth.ecobee.com", loc)
        r = s.get(target, params=({"state": state} if "resume" in target else None),
                  allow_redirects=False, timeout=HTTP_TIMEOUT)
        if r.status_code in (301, 302, 303):
            loc = r.headers.get("Location", ""); state = _state_from(loc) or state
        else:
            # a /u/* page needing action=default
            r = s.post(target, params={"state": state},
                       data={"state": state, "action": "default"},
                       headers={"Content-Type": "application/x-www-form-urlencoded",
                                "Origin": "https://auth.ecobee.com"},
                       allow_redirects=False, timeout=HTTP_TIMEOUT)
            loc = r.headers.get("Location", ""); state = _state_from(loc) or state
    raise SystemExit("did not reach authCallback (flow changed or MFA loop)")


def _token_error(resp):
    """The printable part of an OAuth token response: its error fields and nothing else.

    A token response is never printed or raised whole -- on the paths that reach here it
    did not contain what we wanted, but it can still carry an access_token or id_token."""
    if not isinstance(resp, dict):
        return f"unexpected {type(resp).__name__} response"
    err = {k: resp[k] for k in ("error", "error_description") if k in resp}
    return json.dumps(err) if err else f"no error field (fields: {sorted(map(str, resp))})"


def _save_token(path, tok):
    """Replace the token file atomically, never exposing or losing the refresh token.

    Written to a temp file in the SAME directory, fsynced, then renamed over the real
    name. The old code opened the real file with "w" -- truncating it -- and only then
    wrote: a crash or a full disk in between left an EMPTY token file, and the only way
    back from that is an interactive --login. mkstemp creates the file 0600 from the
    first byte, where the old chmod-after-write left the token readable under the
    process umask until the chmod ran.
    """
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tok["_obtained"] = int(time.time())
    fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(tok, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _access_token(token_path):
    with open(token_path) as f:
        tok = json.load(f)
    r = _requests().post(TOKEN_URL, data={
        "grant_type": "refresh_token", "client_id": WEB_CLIENT_ID,
        "refresh_token": tok["refresh_token"],
    }, headers={"Accept": "application/json", "User-Agent": UA},
        timeout=HTTP_TIMEOUT).json()
    if "access_token" not in r:
        raise RuntimeError(f"refresh failed (re-run --login): {_token_error(r)}")
    if r.get("refresh_token") and r["refresh_token"] != tok["refresh_token"]:
        tok["refresh_token"] = r["refresh_token"]; _save_token(token_path, tok)
    return r["access_token"]


# ---- polling ------------------------------------------------------------------
HVAC_COLS = ["indoor_f", "humidity_pct", "desired_heat_f", "desired_cool_f",
             "hvac_mode", "heat_on", "cool_on", "fan_on"]


def read_thermostat(access_token):
    sel = {"selection": {"selectionType": "registered", "selectionMatch": "",
            "includeRuntime": True, "includeSettings": True,
            "includeEquipmentStatus": True, "includeSensors": True}}
    r = _requests().get(API_THERMOSTAT,
                     params={"json": json.dumps(sel)},
                     headers={"Authorization": f"Bearer {access_token}",
                              "Content-Type": "application/json", "User-Agent": UA},
                     timeout=HTTP_TIMEOUT)
    return r.json()


def _sensor_rows(therm):
    """Unpack therm['remoteSensors'] (thermostat's own sensor + every SmartSensor) into
    one dict per sensor: {sensor_id, name, type, occupied, temp_f, humidity_pct, in_use, raw}.

    Ecobee's `capability` array holds one entry per measurement, keyed by `type`
    ("temperature" in tenths-of-a-degree string, "occupancy" as "true"/"false" string,
    "humidity" as a whole-percent string -- only some sensor models report it). `inUse` is
    a top-level field on the sensor itself: whether it's currently included in a Comfort
    Setting's sensor selection (a signal worth having if you ever want to weight a room a
    person actually assigned to climate control higher than one that isn't).

    "occupancy" here is Ecobee's *computed* occupancy: true if motion was seen on that
    sensor in the last 30 minutes -- coarse, but adequate for HVAC's slow thermal response.
    A sensor missing a capability (e.g. some models' thermostat-own entry has no occupancy)
    just gets None for that field. `raw` keeps the untouched capability array as JSON so a
    future capability type (e.g. CO2 on newer hardware) isn't silently dropped.
    """
    rows = []
    for rs in therm.get("remoteSensors", []) or []:
        temp_f = occupied = humidity_pct = None
        caps = rs.get("capability", []) or []
        for cap in caps:
            ctype, val = cap.get("type"), cap.get("value")
            if ctype == "temperature":
                try:
                    temp_f = int(val) / 10.0
                except (TypeError, ValueError):
                    temp_f = None
            elif ctype == "occupancy":
                occupied = 1 if val == "true" else (0 if val == "false" else None)
            elif ctype == "humidity":
                try:
                    humidity_pct = float(val)
                except (TypeError, ValueError):
                    humidity_pct = None
        rows.append({"sensor_id": rs.get("id"), "name": rs.get("name"), "type": rs.get("type"),
                     "occupied": occupied, "temp_f": temp_f, "humidity_pct": humidity_pct,
                     "in_use": 1 if rs.get("inUse") else 0 if rs.get("inUse") is not None else None,
                     "raw": json.dumps(caps, separators=(",", ":"))})
    return rows


def _row(therm):
    rt = therm.get("runtime", {}) or {}
    st = therm.get("settings", {}) or {}
    eq = therm.get("equipmentStatus", "") or ""
    eql = eq.lower()   # ecobee uses camelCase: compCool1, heatPump, auxHeat, fan
    def f10(v): return (v / 10.0) if isinstance(v, (int, float)) else None
    return {
        "indoor_f":       f10(rt.get("actualTemperature")),
        "humidity_pct":   rt.get("actualHumidity"),
        "desired_heat_f": f10(rt.get("desiredHeat")),
        "desired_cool_f": f10(rt.get("desiredCool")),
        "hvac_mode":      st.get("hvacMode"),
        "heat_on":        1 if "heat" in eql else 0,
        "cool_on":        1 if "cool" in eql else 0,
        "fan_on":         1 if "fan" in eql else 0,
    }, eq


def _ensure_columns(db, table, col_defs):
    """Idempotently ALTER TABLE ADD COLUMN for any of col_defs {name: sqltype} missing from
    an already-existing `table` -- CREATE TABLE IF NOT EXISTS alone only shapes a brand-new
    DB; a DB created before these fields existed needs this to pick them up."""
    existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    for name, sqltype in col_defs.items():
        if name not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sqltype}")


def init_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    cols = ", ".join(
        f"{c} {'TEXT' if c=='hvac_mode' else 'REAL'}" for c in HVAC_COLS)
    db.execute(f"CREATE TABLE IF NOT EXISTS hvac (ts INTEGER PRIMARY KEY, ok INTEGER, "
               f"{cols}, equipment TEXT, name TEXT, raw TEXT, "
               f"any_occupied INTEGER, occupied_count INTEGER)")
    _ensure_columns(db, "hvac", {"any_occupied": "INTEGER", "occupied_count": "INTEGER"})
    db.execute("CREATE TABLE IF NOT EXISTS sensors (ts INTEGER, sensor_id TEXT, name TEXT, "
               "type TEXT, occupied INTEGER, temp_f REAL, humidity_pct REAL, in_use INTEGER, "
               "raw TEXT, PRIMARY KEY (ts, sensor_id))")
    _ensure_columns(db, "sensors", {"humidity_pct": "REAL", "in_use": "INTEGER", "raw": "TEXT"})
    db.commit()
    return db


def log_once(db, token_path):
    ts = int(time.time())
    # ONE try around the WHOLE iteration -- fetch, parse, and both DB writes. Any failure
    # (expired token, odd field shape, locked DB, even a SystemExit raised by _requests()
    # when `requests` is missing) records an ok=0 miss row and returns False instead of
    # killing the daemon. BaseException (not just Exception) is deliberate so SystemExit /
    # KeyboardInterrupt-adjacent exits from called helpers can't escape the poll loop;
    # a genuine KeyboardInterrupt is handled by the caller in main().
    try:
        data = read_thermostat(_access_token(token_path))
        therm = (data.get("thermostatList") or [None])[0]
        if not therm:
            raise RuntimeError(f"no thermostat in response: {data.get('status')}")
        return _log_thermostat(db, ts, therm)
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        try:
            db.execute("INSERT OR REPLACE INTO hvac (ts, ok) VALUES (?,0)", (ts,)); db.commit()
        except Exception as e2:
            print(f"[{ts}] hvac MISS (and failed to record it: {e2!r})", flush=True)
        print(f"[{ts}] hvac MISS: {e!r}", flush=True)
        return False


def _log_thermostat(db, ts, therm):
    row, eq = _row(therm)
    sensors = _sensor_rows(therm)
    known_occ = [s["occupied"] for s in sensors if s["occupied"] is not None]
    any_occupied = int(any(known_occ)) if known_occ else None
    occupied_count = sum(known_occ) if known_occ else None

    ph = ", ".join(["?"] * (2 + len(HVAC_COLS) + 5))
    vals = ([ts, 1] + [row[c] for c in HVAC_COLS] + [eq, therm.get("name"),
            json.dumps(therm.get("runtime", {}), separators=(",", ":")),
            any_occupied, occupied_count])
    db.execute(f"INSERT OR REPLACE INTO hvac (ts, ok, {', '.join(HVAC_COLS)}, equipment, name, raw, "
               f"any_occupied, occupied_count) VALUES ({ph})", vals)
    for s in sensors:
        db.execute("INSERT OR REPLACE INTO sensors (ts, sensor_id, name, type, occupied, temp_f, "
                   "humidity_pct, in_use, raw) VALUES (?,?,?,?,?,?,?,?,?)",
                   (ts, s["sensor_id"], s["name"], s["type"], s["occupied"], s["temp_f"],
                    s["humidity_pct"], s["in_use"], s["raw"]))
    db.commit()
    occ = ", ".join(f"{s['name']}={'occ' if s['occupied'] else 'empty'}@{s['temp_f']}F"
                    for s in sensors if s["occupied"] is not None)
    print(f"[{ts}] indoor={row['indoor_f']}F set(H/C)={row['desired_heat_f']}/{row['desired_cool_f']} "
          f"mode={row['hvac_mode']} equip='{eq}' occupied={occupied_count} sensors=[{occ}]", flush=True)
    return True


# ---- writing (setpoint / schedule override) ------------------------------------
def _checked_write(r, what):
    """The response JSON of a thermostat write, or RuntimeError if it did not succeed.

    ecobee answers a refused write with a body whose status.code is non-zero (14 = token
    expired, 3 = authorization failed, ...), and may do so under HTTP 200 or 500.
    Returning that body unchecked let every caller record a hold that was never set.
    Only the status code and message are put in the error -- never the body.
    """
    http = getattr(r, "status_code", None)
    try:
        body = r.json()
    except Exception:
        body = None
    status = body.get("status") if isinstance(body, dict) else None
    code = status.get("code") if isinstance(status, dict) else None
    if not getattr(r, "ok", False) or code != 0:
        msg = status.get("message") if isinstance(status, dict) else None
        raise RuntimeError(f"ecobee {what} failed: HTTP {http}, status.code={code!r}, "
                           f"message={msg!r}")
    return body


def set_hold(access_token, cool_f, heat_f, hold_type="nextTransition", hold_hours=None,
            ratelimit_state=DEFAULT_RATELIMIT_STATE):
    """Write a temperature hold -- this is the ONLY way to externally set a setpoint;
    ecobee has no lower-level "just set desiredCool" call.

    Pass BOTH cool_f and heat_f every time (ecobee's API requires both `coolHoldTemp` and
    `heatHoldTemp`), even if you only care about one side -- pass the thermostat's current
    `desired_heat_f`/`desired_cool_f` (from `_row()`) for the side you don't want to change,
    so you don't accidentally move a setpoint you didn't mean to touch.

    hold_type (this is what keeps us from "fighting" the thermostat's own program):
      "nextTransition" (default, recommended) -- suspends the program only until its next
          scheduled climate change, then ecobee's own schedule resumes automatically. If
          this process crashes or loses network, the thermostat self-heals instead of
          being stuck on a stale hold forever.
      "indefinite" -- holds until `resume_program()` is called explicitly. Use only once
          the engine's own resume-on-away-cleared logic is trusted.
      "holdHours" -- holds for `hold_hours` hours, then reverts to the program.

    A hold SUSPENDS the thermostat's program (incl. its own built-in Smart Home/Away
    occupancy logic) rather than competing with it -- only one instruction is ever active.
    A human changing the setpoint at the thermostat/app also creates a hold of their own;
    poll `read_thermostat()` and compare against what you last wrote (see
    solar_follower.climate for the human-override backoff this is meant to feed) before re-writing.

    RATE-LIMITED (see solar_follower.common.ratelimit): raises RateLimitExceeded if called again
    within MIN_WRITE_INTERVAL_S of the last successful call -- a hard floor UNDER the
    engine's own deadband, so a bug can never turn into a flood against ecobee's API.
    """
    _ratelimit.check_and_record("ecobee_write", MIN_WRITE_INTERVAL_S, ratelimit_state)
    params = {"holdType": hold_type,
              "coolHoldTemp": int(round(cool_f * 10)), "heatHoldTemp": int(round(heat_f * 10))}
    if hold_type == "holdHours":
        if not hold_hours:
            raise ValueError("hold_hours required when hold_type='holdHours'")
        params["holdHours"] = hold_hours
    payload = {"selection": {"selectionType": "registered", "selectionMatch": ""},
               "functions": [{"type": "setHold", "params": params}]}
    r = _requests().post(API_THERMOSTAT, json=payload,
                          headers={"Authorization": f"Bearer {access_token}",
                                   "Content-Type": "application/json;charset=UTF-8",
                                   "User-Agent": UA},
                          timeout=HTTP_TIMEOUT)
    return _checked_write(r, "setHold")


def resume_program(access_token, resume_all=False, ratelimit_state=DEFAULT_RATELIMIT_STATE):
    """Clear our hold and hand control back to ecobee's own program immediately.
    resume_all=True also clears any OTHER holds stacked underneath (e.g. a prior manual
    one) -- normally leave False so you only ever undo your own layer.

    RATE-LIMITED the same as set_hold() -- shares the same "ecobee_write" bucket, since
    both are writes to the same account/thermostat."""
    _ratelimit.check_and_record("ecobee_write", MIN_WRITE_INTERVAL_S, ratelimit_state)
    payload = {"selection": {"selectionType": "registered", "selectionMatch": ""},
               "functions": [{"type": "resumeProgram", "params": {"resumeAll": resume_all}}]}
    r = _requests().post(API_THERMOSTAT, json=payload,
                          headers={"Authorization": f"Bearer {access_token}",
                                   "Content-Type": "application/json;charset=UTF-8",
                                   "User-Agent": UA},
                          timeout=HTTP_TIMEOUT)
    return _checked_write(r, "resumeProgram")


def current_hold(therm):
    """Best-effort read of the presently-running hold's (cool_f, heat_f), or None if the
    thermostat is following its program (no hold active). Used to detect a human override:
    compare this against the values you last wrote via set_hold() before writing again.
    NOTE: ecobee's Event object field names here are best-effort from public docs --
    confirm against a live `--once` raw dump before relying on this in the engine."""
    for ev in therm.get("events", []) or []:
        if ev.get("type") == "hold" and ev.get("running"):
            ch, hh = ev.get("coolHoldTemp"), ev.get("heatHoldTemp")
            return (ch / 10.0 if ch is not None else None,
                    hh / 10.0 if hh is not None else None)
    return None


def main():
    ap = argparse.ArgumentParser(description="Ecobee cloud collector (no dev key) -> SQLite")
    ap.add_argument("--db", default=default_db_path())
    ap.add_argument("--token", default=DEFAULT_TOKEN)
    ap.add_argument("--login", action="store_true", help="interactive one-time login")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--set-hold-cool", type=float, help="manual test: write a cool hold (F)")
    ap.add_argument("--set-hold-heat", type=float, help="manual test: write a heat hold (F)")
    ap.add_argument("--hold-type", default="nextTransition",
                    choices=["nextTransition", "indefinite", "holdHours"])
    ap.add_argument("--hold-hours", type=float, default=None)
    ap.add_argument("--resume-program", action="store_true", help="manual test: clear our hold")
    ap.add_argument("--resume-all", action="store_true")
    ap.add_argument("--env", default=os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(HERE))), ".env"),
                    help="path to .env (for ECOBEE_USER/ECOBEE_CRED at --login)")
    args = ap.parse_args()

    # load ECOBEE_* from .env into the environment (does not overwrite real env vars)
    if os.path.exists(args.env):
        for line in open(args.env):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.startswith("ECOBEE_") and k not in os.environ:
                    os.environ[k] = v

    if args.login:
        login(args.token); return
    if not os.path.exists(args.token):
        sys.exit(f"no token at {args.token} -- run: {sys.argv[0]} --login")

    if args.resume_program:
        print(resume_program(_access_token(args.token), resume_all=args.resume_all)); return
    if args.set_hold_cool is not None or args.set_hold_heat is not None:
        if args.set_hold_cool is None or args.set_hold_heat is None:
            sys.exit("pass both --set-hold-cool and --set-hold-heat (ecobee requires both)")
        print(set_hold(_access_token(args.token), args.set_hold_cool, args.set_hold_heat,
                        hold_type=args.hold_type, hold_hours=args.hold_hours)); return

    db = init_db(args.db)
    print(f"ecobee up: db={args.db} interval={args.interval}s", flush=True)
    if args.once:
        log_once(db, args.token); return
    # log_once() already swallows per-iteration failures (writing an ok=0 miss row), but
    # keep a belt-and-suspenders guard so nothing -- not even an error while recording the
    # miss -- can break out of the poll loop and hand a crash-loop to systemd Restart=always.
    while True:
        try:
            log_once(db, args.token)
        except KeyboardInterrupt:
            print("ecobee: interrupted, exiting", flush=True); return
        except BaseException as e:
            print(f"ecobee: unexpected loop error, continuing: {e!r}", flush=True)
        time.sleep(max(120, args.interval))


if __name__ == "__main__":
    main()
