#!/usr/bin/env python3
"""
Battery LOGGER — pure-stdlib, read-only time-series capture.

Polls the device's status through its driver (for a Pomcube unit, the local protocol over
the LAN: no vendor cloud, no writes) on a fixed interval and appends one row per sample to
a SQLite database. This is the data
foundation for cost analysis: reconstruct the daily load/solar/battery shape,
see when the pack hits its floor, and measure kWh imported DURING the TOU peak.

Design goals for 24/7 operation on a small machine such as a Raspberry Pi:
  - stdlib ONLY (socket/json/sqlite3) -> no pip, provisioning cannot fail on deps
  - READ-ONLY toward the unit (getDeviceStatus / getDeviceConfig); never writes
  - gentle: one status read per interval (default 60 s), one config snapshot/hour
  - resilient: a missed reply or transient error is logged, never crashes the loop
  - WAL mode so you can query the DB live while it's being written

Fields, as the Pomcube driver fills them (raw device units -> real); another driver
fills the same columns in the same units:
  SoC  Bms.Soc x0.1 (%)          | grid/solar/load/batt power in W
  batt_p_raw = Battery.P  (LOCAL sign: + charging / - discharging). We also store batt_w with
             the +discharge convention (= -Battery.P) for convenience.
  grid_v Inverter.TotalGridVolt x0.01 | grid_hz Inverter.GridFreq x0.01
  batt_v Bms.TotalVolt x0.01 | batt_a Bms.TotalCurr x0.01
  *_day  today's kWh counters (Wh): load_day/solar_day/grid_day/batt_chg_day/batt_dsg_day
"""
import argparse, datetime, json, os, socket, sqlite3, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))   # src/ on path for package imports
from solar_follower.drivers.pomcube.protocol import LocalControl
from solar_follower.drivers.base import Capability, DeviceDriver, DeviceUnavailable
from solar_follower.drivers.pomcube.codec import PomcubeCodec
from solar_follower.common.env import load_env
from solar_follower.common.db import strip_private
from solar_follower.common.env import data_path


def _snap_interval_s(config_every, interval):
    """Seconds between config snapshots, from the legacy "every N samples" count.

    The count is kept for compatibility with the deployed unit file (--config-every 60
    at --interval 60 = one an hour) but is applied as ELAPSED TIME, and deliberately
    against --interval rather than whatever the loop is currently sleeping. Otherwise
    speeding the loop up to 15 s inside the peak window would quietly quadruple the
    number of config reads -- extra device traffic bought by a change that was about
    sampling, not about config.
    """
    return max(0, config_every) * max(5, interval)


try:                                        # thresholds shared with the pre-positioner,
    from solar_follower.adaptive.prepos import (   # so the two cannot drift apart
        OFFPEAK_MIN_SOC_PCT as _FAST_SOC_PCT, DAYLIGHT_PV_W as _FAST_PV_W)
except Exception:                           # logger must run even on a cut-down install
    _FAST_SOC_PCT, _FAST_PV_W = 90.0, 150.0
_FAST_DAYLIGHT_LOOKBACK_S = 1800
# The load follower works the hours this logger used to sleep through. Its estimator is a
# quantile over a 90 s window and its response floor is the unit's own ~15 s scheduler
# tick; fed 60 s samples that window holds one or two readings and the noise rejection it
# exists for is fiction. So the pack having ANY headroom is now reason enough to sample
# fast -- below this there is nothing either module could do anyway.
#
# WHAT THIS COSTS, since the peak-window comment above worried about exactly this: device
# reads go from ~1,440 to ~5,760 a day at ~40 ms each (on a healthy link a read needs about
# one attempt), config snapshots are
# unaffected because _snap_interval_s is keyed to --interval and not to the current sleep,
# and the db grows by roughly 1.5 MB a day. None of that is a reason to keep
# deciding on minute-old telemetry.
_FAST_FOLLOW_SOC_PCT = 25.0     # policy reserve floor (20) + follow.SOC_MARGIN_PCT (5)


class _FastWindow:
    """Decides when to sample every few seconds instead of every minute.

    The peak window always qualifies. Outside it, so does a pack above the off-peak floor
    in daylight -- because that is when the controller may cover a compressor cycle from
    the pack, and such cycles can run from 3 to 13 minutes. Sampling them at 60 s
    means seeing a cycle once, or not at all.

    Daylight is judged on a rolling MAX of PV, never the latest sample: with the pack full
    the array makes only what the home is asking for, so PV can read 2 W under 636 W/m2 of
    sun, and an instantaneous test would call it night.
    """

    def __init__(self, is_peak):
        self.is_peak = is_peak
        self._solar = []

    def note(self, ts, solar_w, soc_pct):
        self._solar.append((ts, float(solar_w or 0.0)))
        self._solar = [r for r in self._solar if r[0] >= ts - _FAST_DAYLIGHT_LOOKBACK_S]
        self._soc = soc_pct

    def wanted(self, now):
        if self.is_peak(now):
            return True
        soc = (getattr(self, "_soc", 0.0) or 0.0)
        daylight = any(w >= _FAST_PV_W for _, w in self._solar)
        if daylight and soc >= _FAST_SOC_PCT:
            return True                     # pre-positioning may cover a cycle
        return soc >= _FAST_FOLLOW_SOC_PCT  # the load follower may hold a slot


def _peak_test(rate_path, peak_hours):
    """A callable saying whether a datetime is inside the TOU peak window.

    Prefers the real tariff so there is ONE definition of peak in the system -- the
    controller already decides everything off it, and a logger carrying its own private
    copy of the hours would quietly disagree the day the rate plan changes. The hour
    fallback exists because this logger is meant to keep running on a box with nothing
    but stdlib and its local identifiers, so a missing or malformed rateplan must never
    be what stops it sampling.
    """
    if rate_path:
        try:
            from solar_follower.common.rateplan import load_tariff
            tariff = load_tariff(rate_path)
            print(f"peak window from tariff {tariff.name}", flush=True)
            return tariff.is_peak
        except Exception as e:
            print(f"[peak] tariff {rate_path} unusable ({type(e).__name__}: {e}); "
                  f"falling back to hours {peak_hours}", flush=True)
    try:
        a, b = (int(x) for x in str(peak_hours).split("-"))
    except Exception:
        a, b = 17, 20
    print(f"peak window from hours {a}-{b}", flush=True)
    return lambda now: a <= now.hour < b


def _num(d, *path):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d if isinstance(d, (int, float)) else None


def _row_from_status(st):
    """Flatten a Cmd-100 status frame into the columns we log. None where absent."""
    return PomcubeCodec().sample_columns(st)


SAMPLE_COLS = ["soc_pct", "grid_w", "solar_w", "load_w", "batt_p_raw", "batt_w",
               "grid_v", "grid_hz", "batt_v", "batt_a", "load_day", "solar_day",
               "grid_day", "batt_dsg_day", "batt_chg_day"]


def init_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    cols = ", ".join(f"{c} REAL" for c in SAMPLE_COLS)
    db.execute(f"""CREATE TABLE IF NOT EXISTS samples (
        ts INTEGER PRIMARY KEY,   -- unix epoch (seconds)
        ok INTEGER NOT NULL,      -- 1 = got a reply, 0 = missed
        {cols},
        raw TEXT                  -- full status JSON (identifiers stripped)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS config_snap (
        ts INTEGER PRIMARY KEY, kind TEXT, json TEXT
    )""")
    # How many UDP attempts this sample cost. A wireless link to the unit can be
    # marginal, and retries hide that until the day they stop being enough. Recording the count makes link health a measured trend instead of a
    # surprise: `ok` alone only turns bad after the retry budget is already exhausted.
    if "attempts" not in {r[1] for r in db.execute("PRAGMA table_info(samples)")}:
        db.execute("ALTER TABLE samples ADD COLUMN attempts INTEGER")
    db.commit()
    return db


_strip_ids = strip_private

# How soon to try the config snapshot again after an attempt that stored nothing. The
# snapshot is due once an hour; retrying it on every sample instead would turn one failed
# getDeviceConfig into a read per poll (every 15 s in the fast window, each up to
# LocalControl.READ_ATTEMPTS x READ_TIMEOUT_S under the shared port lock) -- exactly the
# extra device traffic _snap_interval_s exists to prevent.
_SNAP_RETRY_S = 300


def _config_snapped_since(db, since_ts):
    """True if a config_snap row exists with ts >= since_ts.

    log_once() returns True for a stored SAMPLE whether or not the config read that rode
    along with it produced a row, so the loop asks the table rather than inferring it.
    (The controller's mode guard writes this table too; a row of its own landing in the
    same few seconds also answers True, and a fresh config row does then exist.)"""
    return db.execute("SELECT 1 FROM config_snap WHERE kind='config' AND ts >= ? LIMIT 1",
                      (int(since_ts),)).fetchone() is not None


# --- the pack's own health figures, once a day ----------------------------------------
# getDeviceInfo (Cmd 0x65) carries what the battery management system says about itself:
# Bms.Cycles, Bms.Soh (0.1 % units), Bms.Cap, Bms.Spec, and the unit's runtime HL. One
# reading is not a trend, so it is kept daily. It reports NO temperature; the outdoor temperature is in the
# `weather` table. Stored in config_snap with kind='info', private fields stripped.
INFO_CMD = 0x65
INFO_EVERY_S = 24 * 3600
INFO_RETRY_S = 3600             # after a read that stored nothing


def last_info_ts(db):
    r = db.execute("SELECT max(ts) FROM config_snap WHERE kind='info'").fetchone()
    return float(r[0]) if r and r[0] is not None else 0.0


def snapshot_info(lc, db, ts=None):
    """Read the unit's info reply and store it. True when a row was written. A reply
    with no Bms block is a partial frame and is not stored. `lc` is a device driver, or
    the Pomcube protocol client itself."""
    ts = int(time.time() if ts is None else ts)
    if isinstance(lc, DeviceDriver):
        if Capability.READ_INFO not in lc.CAPABILITIES:
            return False
        lc = getattr(lc, "lc", lc)
    try:
        # Short timeouts, few tries: this shares the port lock with the status read, and a
        # silent unit must not cost the sampler more than a few seconds.
        info = lc.call(INFO_CMD, attempts=3, timeout=getattr(lc, "READ_TIMEOUT_S", 2.5),
                       retry_wait_s=getattr(lc, "READ_RETRY_WAIT_S", 0.4))
    except Exception as e:
        print(f"[{ts}] info snapshot error: {type(e).__name__}: {e}", flush=True)
        return False
    if not isinstance(info, dict) or not isinstance(info.get("Bms"), dict):
        print(f"[{ts}] info snapshot: no Bms block in the reply; not stored", flush=True)
        return False
    _strip_ids(info)
    # config_snap is keyed on ts alone, and the hourly config row may carry this very
    # second: step past any row already there rather than replace it.
    while db.execute("SELECT 1 FROM config_snap WHERE ts=?", (ts,)).fetchone():
        ts += 1
    db.execute("INSERT INTO config_snap (ts, kind, json) VALUES (?,?,?)",
               (ts, "info", json.dumps(info, separators=(",", ":"))))
    db.commit()
    b = info["Bms"]
    print(f"[{ts}] pack health: cycles={b.get('Cycles')} soh={b.get('Soh')} "
          f"cap={b.get('Cap')}Ah spec={b.get('Spec')} runtime_min={info.get('HL')}",
          flush=True)
    return True


def log_once(lc, db, snapshot_config=False):
    """Take one sample. `lc` is a device driver, or the Pomcube protocol client itself."""
    ts = int(time.time())
    st = None
    if isinstance(lc, DeviceDriver):
        row, st, tries = lc.read_sample()
    else:
        try:
            st = lc.read_status()
        except Exception as e:
            print(f"[{ts}] read_status error: {e}", flush=True)
        tries = getattr(lc, "last_attempts", None)
        row = _row_from_status(st) if st else None
    if not st:
        db.execute("INSERT OR REPLACE INTO samples (ts, ok, attempts) VALUES (?, 0, ?)",
                   (ts, tries))
        db.commit()
        print(f"[{ts}] MISS (no reply after {tries} attempts)", flush=True)
        return False
    if row.get("soc_pct") is None:
        # A reply without a state of charge is a partial frame. Stored as ok=1 it reads
        # as "0%, no load" to everything downstream, and the print below crashed on it.
        db.execute("INSERT OR REPLACE INTO samples (ts, ok, attempts) VALUES (?, 0, ?)",
                   (ts, tries))
        db.commit()
        print(f"[{ts}] MISS (reply had no SoC after {tries} attempts)", flush=True)
        return False
    _strip_ids(st)
    placeholders = ", ".join(["?"] * (2 + len(SAMPLE_COLS) + 2))
    vals = ([ts, 1] + [row[c] for c in SAMPLE_COLS]
            + [json.dumps(st, separators=(",", ":")), tries])
    db.execute(f"INSERT OR REPLACE INTO samples "
               f"(ts, ok, {', '.join(SAMPLE_COLS)}, raw, attempts) "
               f"VALUES ({placeholders})", vals)
    if snapshot_config:
        try:
            if isinstance(lc, DeviceDriver):
                try:
                    cfg = (lc.read_settings() if Capability.READ_SETTINGS in lc.CAPABILITIES
                           else None)
                except DeviceUnavailable:
                    cfg = None
            else:
                cfg = lc.read_config()
            if cfg:
                db.execute("INSERT OR REPLACE INTO config_snap (ts, kind, json) VALUES (?,?,?)",
                           (ts, "config", json.dumps(_strip_ids(cfg), separators=(",", ":"))))
        except Exception as e:
            print(f"[{ts}] config snapshot error: {e}", flush=True)
    db.commit()
    soc = row["soc_pct"]
    print(f"[{ts}] SoC={soc:.1f}% grid={row['grid_w']}W solar={row['solar_w']}W "
          f"load={row['load_w']}W batt={row['batt_w']}W(+dsg)"
          + (f" [{tries} tries]" if tries and tries > 1 else ""), flush=True)
    return True


def _open_driver(env, name=None, allow_simulated=False):
    """The device driver for the logger. Building it touches no network."""
    from solar_follower import drivers
    name = drivers.selected_name(env, name)
    drivers.check_simulated(name, allow_simulated, "the logger")
    if name == "pomcube":
        from solar_follower.drivers.pomcube.driver import PomcubeDriver
        # read timeout/retries come from LocalControl.READ_*
        return PomcubeDriver(env, lc=LocalControl(env))
    return drivers.load_driver(name, env)


def main():
    ap = argparse.ArgumentParser(description="solar-follower read-only battery logger -> SQLite")
    ap.add_argument("--db", default=None,
                    help="SQLite path (default: SOLAR_FOLLOWER_DB, else solar_follower.db "
                         "in the data directory)")
    ap.add_argument("--driver", default=None,
                    help="the device driver (default: SOLAR_FOLLOWER_DRIVER, else pomcube)")
    ap.add_argument("--allow-simulated", action="store_true",
                    help="allow a simulated driver such as 'fake' (for trying things out)")
    ap.add_argument("--env", default=None,
                    help="path to the environment file (the Pomcube driver needs "
                         "POMCUBE_DEV_CODE; POMCUBE_LOCAL_IP is optional)")
    ap.add_argument("--interval", type=int, default=60, help="seconds between samples")
    ap.add_argument("--fast-interval", type=int, default=0,
                    help="seconds between samples INSIDE the peak window (0 = same as "
                         "--interval). 15 matches the unit's own ~15 s scheduler tick, "
                         "which is the point: HVAC pre-positioning has to see a "
                         "compressor start early in a 9-minute cycle, and at 60 s it "
                         "could be a minute late.")
    ap.add_argument("--rate", default=None,
                    help="rateplan.json; when given, the peak window comes from the "
                         "tariff rather than --peak-hours, so there is one source of "
                         "truth for when peak is")
    ap.add_argument("--peak-hours", default="17-20",
                    help="fallback peak window as START-END local hours, used only when "
                         "--rate is not given")
    ap.add_argument("--config-every", type=int, default=60,
                    help="snapshot getDeviceConfig every N samples AT --interval; kept "
                         "as a count for compatibility but applied as elapsed TIME, so "
                         "speeding the loop up in the peak window does not silently "
                         "multiply the number of config reads (0=never)")
    ap.add_argument("--once", action="store_true", help="log a single sample and exit")
    args = ap.parse_args()

    env = load_env(args.env)
    lc = _open_driver(env, args.driver, allow_simulated=args.allow_simulated)
    if args.db is None:
        from solar_follower.common.db import DEFAULT_DB
        args.db = DEFAULT_DB
    db = init_db(args.db)
    print(f"logger up: db={args.db} interval={args.interval}s device={lc.describe()}",
          flush=True)

    if args.once:
        log_once(lc, db, snapshot_config=True)
        return

    fast = _FastWindow(_peak_test(args.rate, args.peak_hours))
    snap_every_s = _snap_interval_s(args.config_every, args.interval)
    last_snap = 0.0             # when a config row was last actually WRITTEN
    last_snap_try = 0.0         # when a snapshot was last attempted and stored nothing
    last_info = last_info_ts(db)    # survives a restart: the table is asked, not a variable
    last_info_try = 0.0
    while True:
        # One guard around the whole iteration. log_once() catches a failed device read,
        # but every one of its DB writes is bare, and a single sqlite3.OperationalError
        # ("database is locked" -- the controller and the other collectors share this
        # file) used to end the logger. Log it, drop any half-open transaction, sleep,
        # and sample again.
        nap = args.interval
        try:
            now = time.time()
            snap = (snap_every_s > 0 and (now - last_snap) >= snap_every_s
                    and (now - last_snap_try) >= _SNAP_RETRY_S)
            if log_once(lc, db, snapshot_config=snap) and snap:
                # Advance only on a row that exists. A config read that failed used to
                # count as the hourly snapshot and leave an hour-long hole behind it.
                if _config_snapped_since(db, now):
                    last_snap = now
                else:
                    last_snap_try = now
                    print(f"[{int(now)}] config snapshot not stored; retrying in "
                          f"{_SNAP_RETRY_S}s", flush=True)
            # After the sample, never before it: the sample is what must not be late.
            if (now - last_info) >= INFO_EVERY_S and (now - last_info_try) >= INFO_RETRY_S:
                last_info_try = now
                if snapshot_info(lc, db, now):
                    last_info = now
            try:                # feed the fast-window test from the row just written
                r = db.execute("SELECT ts, soc_pct, solar_w FROM samples WHERE ok=1 "
                               "ORDER BY ts DESC LIMIT 1").fetchone()
                if r:
                    fast.note(r[0], r[2], r[1])
            except Exception as e:
                print(f"[fast-window] {type(e).__name__}: {e}", flush=True)
            if args.fast_interval and fast.wanted(datetime.datetime.now()):
                nap = args.fast_interval
        except Exception as e:
            print(f"logger: loop error, continuing: {type(e).__name__}: {e}", flush=True)
            try:
                db.rollback()
            except Exception:
                pass
        time.sleep(max(5, nap))


if __name__ == "__main__":
    main()
