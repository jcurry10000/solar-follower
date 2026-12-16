#!/usr/bin/env python3
"""
Shared SQLite access for the logged data (samples / weather / hvac) and the
adaptive controller's own tables (strategy_eval). Pure stdlib.

The collectors each create their own table; this module is the READER used by the
adaptive layer, plus a place for the controller's shadow-evaluation table.
"""
from __future__ import annotations
import os, re, sqlite3, time
import datetime as _dt
from solar_follower.common.env import default_db_path

DEFAULT_DB = default_db_path()

# Fields of a unit read that must never be stored: device IDs, and the cellular modem's
# apn/imsi/user/password (the config read carries them). Every stored config/status goes
# through strip_private().
PRIVATE_FIELDS = ("DevSN", "DevCode", "IP", "GPS", "MobileNum", "apn", "imsi", "user", "password")

# A key is private when one of its WORDS is in _PRIVATE_WORDS, or when the whole key
# contains one of _PRIVATE_SUBSTRINGS. Both tests are case-insensitive.
#
# Words rather than plain substrings on purpose: the short markers collide with honest
# telemetry names. "pass" is inside "Bypass", "apn" inside "CapNum", "mac" inside
# "Machine", "ssid" inside "ClassId", "imei" inside "TimeInterval".
# A key is split on case changes, digits and punctuation ("MobileNum" -> mobile, num;
# "DevSN" -> dev, sn; "wifi_password" -> wifi, password), and a short marker only counts
# as a whole word. The substring list is reserved for markers long and distinctive enough
# to be safe anywhere, which is what catches an all-lowercase run-together key such as
# "wifipassword" or "devsn" that has no word boundary to split on.
_PRIVATE_WORDS = frozenset(
    [f.lower() for f in PRIVATE_FIELDS] +
    ["apn", "imsi", "imei", "iccid", "ssid", "bssid", "psk", "pwd", "pass", "passwd",
     "password", "user", "username", "key", "token", "secret", "cookie", "gps", "mac",
     "ip", "sn", "mobile", "devid"])
_PRIVATE_SUBSTRINGS = ("password", "passwd", "token", "secret", "cookie", "iccid",
                       "devsn", "devcode", "devid", "mobilenum")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def is_private_key(key) -> bool:
    """True if a field NAME marks its value as an identifier or a credential."""
    if not isinstance(key, str):
        return False
    low = key.lower()
    if low in _PRIVATE_WORDS or any(s in low for s in _PRIVATE_SUBSTRINGS):
        return True
    return any(w.lower() in _PRIVATE_WORDS for w in _WORD.findall(key))


def _without_private(v):
    """A copy of a nested value with every private key removed, at any depth."""
    if isinstance(v, dict):
        return {k: _without_private(x) for k, x in v.items() if not is_private_key(k)}
    if isinstance(v, list):
        return [_without_private(x) for x in v]
    return v


def strip_private(d):
    """Remove private fields from a dict, at every depth; returns it.

    The TOP-LEVEL dict is edited in place (callers such as the logger rely on that and
    ignore the return value). Anything nested is replaced by a cleaned COPY, so a caller
    that passes `dict(original)` to keep its original intact really does keep it intact.
    A top-level list is cleaned in place the same way; anything else passes through.
    """
    if isinstance(d, dict):
        for k in list(d):
            if is_private_key(k):
                del d[k]
            else:
                d[k] = _without_private(d[k])
    elif isinstance(d, list):
        d[:] = [_without_private(x) for x in d]
    return d


def connect(path: str = DEFAULT_DB) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def db_path(con) -> str:
    """The file this connection is actually open on.

    cost.buckets_from_samples takes a PATH (it opens its own connection), so a caller
    handed a non-default database -- a copy pulled off another machine, a test fixture -- was
    silently pricing the ACTUAL meter from the default database while scoring the
    strategies from the file it was given. sqlite3.Connection allows no attributes, so
    ask SQLite itself rather than carrying the path alongside the handle.
    """
    try:
        for _, name, file in con.execute("PRAGMA database_list"):
            if name == "main":
                return file or DEFAULT_DB
    except Exception:
        pass
    return DEFAULT_DB


def has_table(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def samples(con, start_ts: int = 0, end_ts: int = 2 ** 31) -> list:
    return con.execute("SELECT * FROM samples WHERE ok=1 AND ts>=? AND ts<=? ORDER BY ts",
                       (start_ts, end_ts)).fetchall()


def latest(con, table: str, as_of_ts: int | None = None, max_age_s: float | None = None):
    """Newest ok row in `table`, or the newest one no later than `as_of_ts`.

    `as_of_ts` exists so a backtest can ask what the controller COULD have known at a
    given moment. Without it a replay silently reads tomorrow's weather forecast into
    yesterday's decision, and the resulting numbers describe a controller that cannot be
    built.

    `max_age_s` bounds how old that row may be: None when the newest ok row is more than
    `max_age_s` seconds older than `as_of_ts` (or than now, when `as_of_ts` is None). The
    default None keeps the unbounded behaviour, where a collector that died last week
    still answers with last week's row."""
    if not has_table(con, table):
        return None
    where, args = ["ok=1"], []
    if as_of_ts is not None:
        where.append("ts<=?"); args.append(as_of_ts)
    if max_age_s is not None:
        ref = time.time() if as_of_ts is None else as_of_ts
        where.append("ts>=?"); args.append(ref - max_age_s)
    return con.execute(f"SELECT * FROM {table} WHERE {' AND '.join(where)} "
                       "ORDER BY ts DESC LIMIT 1", args).fetchone()


def daily_solar(con, as_of_ts: int | None = None) -> list[tuple]:
    """(date_str, peak solar_day Wh) pairs — solar_day is a within-day cumulative counter,
    so its daily max ~= that day's PV production Wh."""
    if not has_table(con, "samples"):
        return []
    rows = con.execute("SELECT ts, solar_day FROM samples WHERE ok=1 AND solar_day IS NOT NULL "
                       "AND ts < ? ORDER BY ts", (as_of_ts or 2 ** 31,)).fetchall()
    by_day: dict[str, float] = {}
    for r in rows:
        d = _dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d")
        by_day[d] = max(by_day.get(d, 0.0), r["solar_day"] or 0.0)
    return sorted(by_day.items())


def ensure_autotune_log(con) -> None:
    """Append-only audit trail for every autonomous parameter change (climate comfort
    bands, battery grid-charge TIMING toggles) -- never for battery safety floors/
    ceilings, which stay human-gated per policy. Every row records not just the change
    but the EVIDENCE behind it, so "why did this change" is always answerable later."""
    con.execute("""CREATE TABLE IF NOT EXISTS autotune_log (
        ts INTEGER, domain TEXT, field TEXT, old_value TEXT, new_value TEXT,
        reason TEXT, evidence_json TEXT)""")
    con.commit()


def record_autotune(con, ts: int, domain: str, field: str, old_value, new_value,
                    reason: str, evidence_json: str) -> None:
    ensure_autotune_log(con)
    con.execute("INSERT INTO autotune_log (ts, domain, field, old_value, new_value, "
               "reason, evidence_json) VALUES (?,?,?,?,?,?,?)",
               (ts, domain, field, str(old_value), str(new_value), reason, evidence_json))
    con.commit()


def recent_autotune(con, since_ts: int = 0) -> list:
    if not has_table(con, "autotune_log"):
        return []
    return con.execute("SELECT * FROM autotune_log WHERE ts >= ? ORDER BY ts",
                       (since_ts,)).fetchall()


def ensure_strategy_eval(con) -> None:
    """Create (and forward-migrate) the strategy tournament table.

    `end_soc_pct` is not cosmetic: a day is scored from a fixed
    starting SoC but each strategy ends wherever it likes, and the bill estimator gives no
    credit for charge left in the pack. Ranking on `cost` alone therefore penalises exactly
    the strategies that correctly carry cheap energy past midnight, and on the days logged on
    one installation it inverted the rule-versus-planner verdict. Storing the end state lets a reader value the
    residual instead of silently discarding it."""
    con.execute("""CREATE TABLE IF NOT EXISTS strategy_eval (
        ts INTEGER, day TEXT, strategy TEXT,
        import_kwh REAL, export_kwh REAL, cost REAL, detail TEXT,
        PRIMARY KEY (day, strategy))""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(strategy_eval)")}
    # `cost` is the day's ENERGY cost out of a continuous run. `adjusted_cost` is that
    # less the day's own residual credit -- the charge the day left in (or took out of)
    # the pack, priced. It exists because ranking a day on `cost` alone punishes
    # whichever strategy ends the day holding cheap energy, which is the entire point of
    # a time-of-use battery: the daily "who won" row flipped between strategies almost at
    # random while the span-level ranking was stable. Rank on adjusted_cost.
    # cov_pct/peak_cov_pct record how much of the day the logger actually saw, so a day
    # that is really evidence about logger uptime can be excluded rather than believed.
    for name, decl in (("end_soc_pct", "REAL"), ("adjusted_cost", "REAL"),
                       ("residual_credit", "REAL"), ("cov_pct", "REAL"),
                       ("peak_cov_pct", "REAL"), ("high_fidelity", "INTEGER")):
        if name not in cols:
            con.execute(f"ALTER TABLE strategy_eval ADD COLUMN {name} {decl}")
    con.commit()


def record_eval(con, day: str, strategy: str, ts: int,
                import_kwh: float, export_kwh: float, cost: float, detail: str = "",
                end_soc_pct: float | None = None, adjusted_cost: float | None = None,
                residual_credit: float | None = None, cov_pct: float | None = None,
                peak_cov_pct: float | None = None,
                high_fidelity: bool | None = None) -> None:
    ensure_strategy_eval(con)
    con.execute("INSERT OR REPLACE INTO strategy_eval "
                "(ts, day, strategy, import_kwh, export_kwh, cost, detail, end_soc_pct, "
                " adjusted_cost, residual_credit, cov_pct, peak_cov_pct, high_fidelity) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, day, strategy, import_kwh, export_kwh, cost, detail, end_soc_pct,
                 adjusted_cost, residual_credit, cov_pct, peak_cov_pct,
                 None if high_fidelity is None else int(high_fidelity)))
    con.commit()


def ensure_prepos_log(con) -> None:
    """Every HVAC pre-positioning decision that was a WRITE (or would have been).

    Exists so the shadow period can be judged from the daily digest rather than from a
    grep of journald. The question a shadow run has to answer is a COUNT -- how many
    slot writes would a real peak window buy? -- and a count that lives only in a log
    that rotates is a count nobody will have when the decision is made.

    `live` distinguishes a decision that reached the unit from one that only would have,
    so a table spanning the go-live is still readable afterwards.
    """
    con.execute("""CREATE TABLE IF NOT EXISTS prepos_log (
        ts INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,          -- create | modify | delete
        watts INTEGER,               -- AC watts the slot was to cover (NULL for delete)
        timer_id TEXT,
        live INTEGER NOT NULL,       -- 1 = actually written, 0 = shadow
        ok INTEGER,                  -- did the device confirm it (NULL in shadow)
        reason TEXT)""")
    con.commit()


def ensure_mode_guard_log(con) -> None:
    """Every time the controller found the unit OUT of Self Sufficiency and re-asserted it.

    Nothing on our side writes the mode except this guard, so each row is evidence that
    something else -- the app, the vendor cloud, a firmware update -- changed it. `live`=1
    rows count against modeguard.MAX_PER_DAY whether or not the write was acked.
    """
    con.execute("""CREATE TABLE IF NOT EXISTS mode_guard_log (
        ts INTEGER PRIMARY KEY,
        from_mode TEXT NOT NULL,     -- what the unit read back as
        live INTEGER NOT NULL,       -- 1 = actually written, 0 = shadow
        ok INTEGER,                  -- acked (NULL in shadow; 0 = no ack or refused)
        reason TEXT)""")
    con.commit()


def ensure_follow_log(con) -> None:
    """Every off-peak load-following decision that was a WRITE (or would have been).

    Same shape and same reason as `prepos_log`: judging a shadow period means COUNTING
    writes per night and pricing the kWh they would have moved, and a count that lives
    only in journald is a count nobody will have when the go-live decision gets made.
    Kept as its OWN table rather than a `source` column on prepos_log so the two shadow
    periods stay independently readable -- they overlap in time and answer different
    questions.
    """
    con.execute("""CREATE TABLE IF NOT EXISTS follow_log (
        ts INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,          -- create | modify | delete
        watts INTEGER,               -- AC watts the slot was to cover (NULL for delete)
        timer_id TEXT,
        live INTEGER NOT NULL,       -- 1 = actually written, 0 = shadow
        ok INTEGER,                  -- did the device confirm it (NULL in shadow)
        reason TEXT)""")
    con.commit()


def ensure_follow_shadow_log(con) -> None:
    """What the SHADOW copy of the load follower (the one with the burst options on) would
    have written, plus a heartbeat every 60 s.

    Its own table, never `follow_log`: that table is the record of what the live follower
    sent to the unit, and mixing would-be writes into it would make every reader of it
    (the replay tools, the daily report, the write-cost scorer) count writes that never
    happened. `kind` is create, modify, delete, or hb for a heartbeat. A write row and a
    heartbeat row can share a second, so the key is a counter and `ts` is only indexed.
    The text in `reason` is cut to 200 characters by the writer.
    """
    con.execute("""CREATE TABLE IF NOT EXISTS follow_shadow_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        kind TEXT NOT NULL,          -- create | modify | delete | hb
        watts INTEGER,               -- AC watts the shadow slot was to cover (NULL for delete, hb)
        timer_id TEXT,
        reason TEXT,
        live_slot_w INTEGER,         -- watts of the slot the LIVE follower holds at this instant
        shadow_slot_w_after INTEGER, -- watts of the shadow's slot after this decision
        soc_pct REAL,
        load_w REAL,
        grid_w REAL,
        shadow_writes_today INTEGER) -- the shadow's own write count for the day""")
    con.execute("CREATE INDEX IF NOT EXISTS follow_shadow_log_ts ON follow_shadow_log(ts)")
    con.commit()
