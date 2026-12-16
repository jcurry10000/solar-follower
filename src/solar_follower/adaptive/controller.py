#!/usr/bin/env python3
"""
Adaptive controller: the decision loop that runs on a small always-on machine.

SHADOW (default): every tick it computes what the rule engine WOULD do AND what the LP
WOULD do (fed the generic tariff + data-learned signals / a day-ahead forecast), logs
both, and applies neither. Once per day it backtests self_consumption/rule/planner/lp
on the completed block and records projected bills to `strategy_eval` (the "who wins"
evidence). It NEVER writes to the battery.

LIVE (--live): additionally applies ONE strategy's decision to the battery via the
local control path, clamped to hard guardrails (discharge floor >= reserve, charge
ceiling <= full_target, nothing below the BMS safety floor) -- selected by --strategy
(default "rule"; "lp" applies solar_follower.adaptive.lp_live's receding-horizon decision
instead). Both strategies are still logged every tick regardless of which is applied,
so switching --strategy later is a config change, not a loss of the comparison. A live
FILL override (armed via engine.py) always takes the rule engine's decision for that
tick, whichever --strategy is selected -- FILL is an explicit manual request and should
never be silently overridden by an automated strategy choice.
"""
from __future__ import annotations
import argparse, datetime as _dt, json, os, threading, time
from dataclasses import replace as _replace
from solar_follower.common.rateplan import load_tariff
from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.adaptive.policy import Policy, load_policy, load_state, save_state, DEFAULT_STATE
from solar_follower.adaptive import engine, signals as _signals, planner, cost, lp_live
from solar_follower.common import readings as from_client
from solar_follower.drivers.base import Capability, Setting as S

# How stale the logger's newest sample may be before the controller polls the unit
# itself. The logger runs on a 60 s interval, so this tolerates a few consecutive
# misses while still refusing to decide on genuinely old telemetry.
MAX_SAMPLE_AGE_S = 300
# Minimum successful samples before a day is scoreable. The logger runs at 60 s, so a
# whole day is ~1440; 720 is half a day. Deliberately set where it cleanly separates
# the real days observed so far (886-1153) from the partial ones (106, 122) -- raise it
# toward ~1300 once the port-contention fix has coverage sitting above 95%.
MIN_EVAL_SAMPLES = 720
# The settings that must obey the guardrails. The order is the order the notes are
# printed in.
_FLOOR_SETTINGS = (S.AC_CHARGE_STOP_PCT, S.DISCHARGE_FLOOR_PCT)                # floors
_CEIL_SETTINGS = (S.GRID_CHARGE_STOP_AT_PCT, S.GRID_CHARGE_START_BELOW_PCT)    # targets
# Which fields are state-of-charge thresholds (and so must stay at or above the safety
# floor) is the codec's to say: codec.is_soc_threshold().


def _codec(client):
    """The codec of the device behind `client`, or the default one for a client that has
    none (the simulator, or a test double)."""
    from solar_follower.drivers.base import SettingsCodec
    c = getattr(client, "codec", None)
    return c if isinstance(c, SettingsCodec) else engine.DEFAULT_CODEC


from solar_follower.adaptive import modes, modeguard, prepos, follow, forecast as _forecast
from solar_follower.drivers.pomcube import unitclock as _unitclock
from solar_follower.common.env import data_path

# Pre-positioning runs on its own, much faster cadence than the strategy decision. 15 s
# is not a taste: the unit re-reads its schedule about every 15 s (measured on one installation),
# so nothing on this lever can respond faster, and sampling faster would only add reads.
# The old 60 s logger interval meant a compressor start could be noticed up to a minute
# late, against a median compressor cycle of about 9 minutes whose whole benefit is in the
# first six.
PREPOS_INTERVAL_S = 15
# How stale a logger row may be before a fast sub-tick simply skips. Deliberately NOT a
# fallback to polling the unit: the fast loop must stay a DB reader, or it becomes a
# second poller on UDP 11018 and takes the logger's samples with it (measured on one
# installation: contention cost the logger three quarters of its rows). Set above the logger's SLOW
# interval, not its fast one -- at 45 s it silently rejected every row in the hours the
# logger samples at 60 s, which is exactly when the off-peak rule needs to be awake.
PREPOS_MAX_AGE_S = 90


def clamp_cfg(cfg: dict, pol: Policy, codec=None) -> tuple[dict, list]:
    """Defense-in-depth: never let a write drive discharge below the reserve floor or
    grid-charge above the max SoC, and never any SOC field below the BMS safety floor.

    `cfg` is in the device's own fields. The bounds are put into the same fields with the
    device's codec, so the comparison is made on exactly the values that would be sent."""
    c = codec or engine.DEFAULT_CODEC
    supported = getattr(c, "SUPPORTED", None)

    def keys(settings):
        return [k for st in settings if supported is None or st in supported
                for k in c.native_keys(st)]

    def native(setting, pct):
        return c.encode({setting: pct})[c.native_keys(setting)[0]]

    out = dict(cfg)
    notes = []
    floor = native(S.DISCHARGE_FLOOR_PCT, max(pol.reserve_floor_pct, pol.safety_soc_pct))
    ceil = native(S.GRID_CHARGE_STOP_AT_PCT, pol.full_target_pct)
    for k in keys(_FLOOR_SETTINGS):
        if k in out and out[k] < floor:
            notes.append(f"{k} {out[k]}->{floor} (floor guard)"); out[k] = floor
    for k in keys(_CEIL_SETTINGS):
        if k in out and out[k] > ceil:
            notes.append(f"{k} {out[k]}->{ceil} (ceiling guard)"); out[k] = ceil
    out, more = safety_guard(out, pol, c)
    return out, notes + more


def safety_guard(cfg: dict, pol: Policy, codec=None) -> tuple[dict, list]:
    """Raise every state-of-charge threshold in `cfg` to at least the BMS safety floor.
    Applied to the strategy's write by clamp_cfg, and to a field-restore patch on its own."""
    c = codec or engine.DEFAULT_CODEC
    lo = c.encode({S.DISCHARGE_FLOOR_PCT: max(pol.safety_soc_pct, 0.0)})[
        c.native_keys(S.DISCHARGE_FLOOR_PCT)[0]]
    out, notes = dict(cfg), []
    for k, v in list(out.items()):
        if (c.is_soc_threshold(k) and isinstance(v, (int, float))
                and not isinstance(v, bool) and v < lo):
            notes.append(f"{k} {v}->{lo} (safety guard)"); out[k] = lo
    return out, notes


def contiguous_blocks(con, min_samples: int = MIN_EVAL_SAMPLES) -> list:
    """Runs of consecutive complete days. A logger outage ends a block, because what the
    battery did during an outage is unknown and no simulation can honestly bridge it."""
    days = [d for d in planner.distinct_days(con)
            if len(_db.samples(con, *planner._day_bounds(d))) >= min_samples]
    blocks, cur = [], []
    for d in days:
        if cur and (_dt.datetime.strptime(d, "%Y-%m-%d")
                    - _dt.datetime.strptime(cur[-1], "%Y-%m-%d")).days != 1:
            blocks.append(cur); cur = []
        cur.append(d)
    if cur:
        blocks.append(cur)
    return [b for b in blocks if b]


# The daily re-score runs INSIDE the tick loop, so its cost is a control outage. Each
# scored day costs ~96 LP solves plus ~96 more for the forecast-driven variant, and the
# block only grows, so an uncapped eval quietly turns into a longer and longer gap in
# which nothing polls or decides. A rolling window is also the better evidence: recent
# days, current season, current tariff. `--rescore` overrides it to rebuild all history
# once, where slow is fine because nothing else is running.
MAX_EVAL_DAYS = 21


def evaluate_days(con, tariff, pol, calib, min_samples: int = MIN_EVAL_SAMPLES,
                  max_days: int | None = MAX_EVAL_DAYS) -> int:
    """Score every strategy CONTINUOUSLY and record per-day costs. Returns #days scored.

    The battery carries its charge across midnight, so the simulation must too. This runs
    each strategy ONCE from end to end of a contiguous block, seeded from the pack's REAL
    logged state of charge, and then attributes cost to each day by summing that run's
    priced intervals. Per-day numbers, continuous physics.

    It replaces a harness that called the simulator once per day with a fixed 50% start,
    which silently deleted overnight carry-over -- and with it, all credit for banking
    cheap energy for tomorrow. That was not a rounding error: it inverted the
    rule-vs-planner ranking on the logged days. The simulator itself was never at fault;
    it only ever moves SoC by simulated charge and discharge against logged load and
    solar, and tests/test_continuity.py now pins that down.

    A logger outage ends a block rather than being bridged, so state is never carried
    across a gap where the real behaviour is unknown.

    Each daily row carries BOTH numbers: `cost` (that day's energy out of the continuous
    run) and `adjusted_cost` (that same day less the charge it left in the pack, priced).
    Rank on adjusted_cost. `cost` alone charges a strategy for banking cheap energy and
    refunds nothing when it spends it the next evening, which made the daily winner flip
    strategy almost at random while the span ranking never moved. The row also records
    how much of the day the logger saw, so a day that is really evidence about logger
    uptime can be set aside instead of believed.
    """
    _db.ensure_strategy_eval(con)
    scored = 0
    for block in contiguous_blocks(con, min_samples):
        if len(block) < 1:
            continue
        if max_days and len(block) > max_days:
            block = block[-max_days:]
        r = planner.compare_span(con, tariff, pol, block[0], block[-1], calib=calib)
        if not r.get("strategies"):
            continue
        print(f"[eval] {block[0]}..{block[-1]} ({len(block)}d) continuous from real "
              f"SoC {r.get('start_soc_pct')}% -- winner={r.get('winner')}", flush=True)
        fid = r.get("fidelity", {})
        for name, v in r["strategies"].items():
            for day, day_cost in v["by_day"].items():
                ts = int(_dt.datetime.strptime(day, "%Y-%m-%d").timestamp())
                f = fid.get(day, {})
                _db.record_eval(con, day, name, ts, 0.0, 0.0, day_cost,
                                json.dumps({"span": f"{block[0]}..{block[-1]}",
                                            "span_adjusted_cost": v["adjusted_cost"],
                                            "end_soc_pct": v["end_soc_pct"],
                                            "continuous": True}),
                                end_soc_pct=v["end_soc_pct"],
                                adjusted_cost=v["by_day_adjusted"].get(day),
                                residual_credit=v["by_day_residual"].get(day),
                                cov_pct=f.get("cov_pct"),
                                peak_cov_pct=f.get("peak_cov_pct"),
                                high_fidelity=f.get("high_fidelity"))
        scored += len(block)
    return scored


_eval_thread: "threading.Thread | None" = None


def start_eval_thread(db_path: str, tariff, pol, calib) -> bool:
    """Run the daily re-score off the tick loop. Returns True if one was started.

    A re-score is minutes of solver time and the control loop must not wait for it, so it
    gets its own thread and its own SQLite connection (sqlite3 connections are not
    shareable across threads). Only one at a time: if yesterday's is somehow still going,
    skip rather than pile a second solver onto a small machine that is also running the
    logger, the climate loop and the EV loop.

    Failures are logged and dropped. A backtest that cannot score is a gap in the
    evidence; it is never a reason to stop controlling the battery.
    """
    global _eval_thread
    if _eval_thread is not None and _eval_thread.is_alive():
        print("[eval] previous re-score still running; skipping today's", flush=True)
        return False

    def _run():
        try:
            t0 = time.time()
            c = _db.connect(db_path)
            try:
                n = evaluate_days(c, tariff, pol, calib)
            finally:
                c.close()
            print(f"[eval] scored {n} days in {time.time()-t0:.0f}s", flush=True)
        except Exception as e:
            print(f"[eval error] {type(e).__name__}: {e}", flush=True)

    _eval_thread = threading.Thread(target=_run, name="strategy-eval", daemon=True)
    _eval_thread.start()
    return True


def read_telemetry(con, client, max_age_s: int = MAX_SAMPLE_AGE_S):
    """Current telemetry, preferring the logger's most recent row over the unit itself.

    The logger already polls the unit every 60 s and writes SoC/power to `samples`; a
    controller that ticks every 300 s gains nothing from its own read and pays for it
    twice -- once in a redundant round-trip, and once in contention for UDP 11018,
    which both processes must bind to hear a reply (see solar_follower.common.portlock). On
    one installation that contention cost the logger three quarters of its samples
    near a controller poll. Reading the DB removes the second poller entirely; the
    port lock then only has to cover writes and the fallback below.

    Falls back to a direct read when the newest sample is older than max_age_s (the
    logger is down, or every recent poll missed), so a stalled logger degrades the
    controller to its old behaviour rather than blinding it.
    """
    row = _db.latest(con, "samples")
    if row is not None:
        age = time.time() - row["ts"]
        if age <= max_age_s:
            try:
                return from_client.sample_to_telemetry(row), f"db({int(age)}s)"
            except ValueError:
                pass                    # a row without a SoC is not a reading: ask the unit
    return client.read_status(), "unit"


def _same(a, b) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return a == b


def config_delta(target: dict, unit_cfg: dict | None, last_applied: dict | None) -> dict:
    """The fields of `target` that actually need writing -- empty means leave the unit alone.

    WHY: every setDeviceConfig makes the unit drop its output for 10-20 s while the grid
    takes the load (seen on one installation as 3-4.8 kW of peak import right after the
    controller re-sent an UNCHANGED config). So compare
    against the unit's own read-back and write only what differs, which still re-asserts
    a field the unit lost (reboot, app edit). If the read failed, fall back to what this
    process last applied: a changed target still gets written, an unchanged one does not.
    With neither (first tick, read failed) write the whole target.

    A PARTIAL read-back is not evidence that the unit lost a field. When the unit answered
    but fewer than half of the target's fields are in the reply, the reply was truncated,
    and writing every absent field would be a blip bought on no evidence at all. Those
    fields are unknown this tick and are left alone; the fields that ARE present are still
    compared and written as usual. A reply carrying half or more of the target keeps the
    old rule -- an absent field there is one the unit lost, and it is re-asserted.
    """
    ref = unit_cfg if unit_cfg else last_applied
    if not ref:
        return dict(target)
    present = sum(1 for k in target if k in ref)
    partial = bool(unit_cfg) and present * 2 < len(target)
    if partial:
        print(f"   [config] read-back is partial ({present}/{len(target)} target fields) "
              f"-- not writing the {len(target) - present} absent field(s) this tick",
              flush=True)
        return {k: v for k, v in target.items() if k in ref and not _same(ref[k], v)}
    return {k: v for k, v in target.items() if k not in ref or not _same(ref[k], v)}


_last_applied: dict = {}


def log_shadow_modes(now, t, tariff, pol, ext, unit_cfg):
    """SHADOW ONLY: log which operating mode the unit SHOULD be in. Never writes.

    The point is to watch this decision across real days -- the boundary behaviour
    (hysteresis while SoC hovers at 99-100%, the pre-peak switch) is the part no unit
    test can settle, because it depends on how the real SoC and the real peak window
    line up.

    HVAC pre-positioning used to be logged here too, once per 300 s tick and sized from
    a single sample. It now lives in `prepos`, on its own 15 s cadence and as a state
    machine over compressor CYCLES -- because sized from one sample it re-proposed a
    fresh slot every tick, which is a write storm.
    """
    try:
        mtp = modes.minutes_until_peak(tariff, now)
        want, why = modes.desired_mode(t.soc_pct, t.solar_w, mtp, unit_cfg)
        have, want_name = modes.mode_name(unit_cfg), modes.mode_name(want)
        verdict = ("in sync" if have == want_name
                   else f"WOULD SWITCH {have} -> {want_name}")
        print(f"   [SHADOW:MODE] {verdict} -- {why}", flush=True)
    except Exception as e:                  # a shadow log must never break a live tick
        print(f"   [SHADOW:MODE] skipped: {type(e).__name__}: {e}", flush=True)


# The discharge floor the last strategy tick DECIDED, in tenths of a percent whatever the
# device (on a Pomcube unit that is the raw OnGridLoadStopDSGSOC), or None before the
# first tick / when that tick's config did not carry one. A
# timer slot discharges regardless of this floor, so the slot-writing modules have to be
# told about it: once a pre-positioning slot ran the pack from 31% to 25% with
# OnGridLoadStopDSGSOC=300 on the unit, because it only knew the static policy reserve.
# A dict rather than a bare name so tick() can record it in one line.
_live_floor: dict = {"raw": None}


def live_floor_pct(pol) -> float:
    """The floor a slot must stay clear of, in percent: the policy reserve, or the
    discharge floor the last strategy tick decided when that is higher."""
    try:
        wrote = float(_live_floor.get("raw")) / 10
    except (TypeError, ValueError):
        wrote = 0.0
    return max(float(pol.reserve_floor_pct), wrote)


# Where the slot ids each module is responsible for are kept across a restart. Held ids
# used to live in memory only, so a process that died holding a slot left it on the unit
# with nobody to withdraw it, and the next process never looked. main() sets the
# directory (next to the DB); None -- every test, and anything that is not main() -- means
# nothing is read or written.
_slot_state: dict = {"dir": None}


def _slot_state_path(name: str) -> "str | None":
    d = _slot_state.get("dir")
    return None if not d else os.path.join(d, f"slot_ids_{name.lower()}.json")


def persist_slot_ids(actor, name: str) -> None:
    """Write {timer_id: end_ts} for every slot `actor` holds or is still withdrawing.
    Atomic (temp + os.replace) and never fatal: this is bookkeeping around a write that
    has already happened."""
    path = _slot_state_path(name)
    if path is None:
        return
    try:
        ids = actor.held_ids()
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": time.time(), "ids": ids}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as e:
        print(f"   [{name}] could not persist slot ids: {type(e).__name__}: {e}",
              flush=True)


def adopt_persisted_slots(actor, name: str) -> int:
    """Startup: hand `actor` the ids the previous process left on disk, as orphans to be
    withdrawn. Returns how many. A missing file is the normal case; an unreadable one is
    said and ignored."""
    path = _slot_state_path(name)
    if path is None:
        return 0
    try:
        with open(path) as f:
            ids = json.load(f).get("ids") or {}
        if not isinstance(ids, dict):
            raise ValueError("ids is not an object")
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, AttributeError) as e:
        print(f"   [{name}] slot id file unreadable, ignored: {type(e).__name__}: {e}",
              flush=True)
        return 0
    if ids:
        actor.adopt_orphans(ids)
        print(f"   [{name}] the previous process left {len(ids)} slot id(s) behind "
              f"({', '.join(sorted(ids))}) -- withdrawing them", flush=True)
    return len(ids)


def _log_slot_decision(con, tag: str, table: str, ensure, action, live: bool, ok) -> None:
    # Persisted, not just printed: judging a shadow period means COUNTING writes per
    # peak window, and a count that lives only in journald is a count nobody will
    # have when the decision to go live gets made.
    try:
        ensure(con)
        con.execute(f"INSERT OR REPLACE INTO {table} "
                    "(ts, kind, watts, timer_id, live, ok, reason) VALUES (?,?,?,?,?,?,?)",
                    (int(time.time()), action.kind, action.watts, action.timer_id,
                     int(live), None if not live else int(bool(ok)), action.reason))
        con.commit()
    except Exception as e:
        print(f"   [{tag}] could not log decision: {type(e).__name__}: {e}", flush=True)


def withdraw_orphans(con, actor, client, live: bool, name: str, table: str, ensure) -> None:
    """Delete the slots `actor` is responsible for but no longer manages: an unverified
    create, a slot dropped after a failed modify, ids left by a previous process.

    Runs at the top of every sub-tick, before the decision and whether or not there is a
    new logger row -- a stalled logger must not keep a slot on the unit. Retried until
    the delete is verified or the slot's own EndTime has passed (SlotLedger). Not counted
    against the write ceiling, like every other delete.
    """
    if not live:
        return
    pending = getattr(actor, "orphans", None)
    if not isinstance(pending, dict) or not pending:
        return
    from solar_follower.common.errors import WriteNotSent
    for tid in list(pending):
        act = prepos.Action("delete", None, tid, None, None,
                            "withdrawing a slot that was written but is not managed")
        try:
            ok = bool(client.delete_slot(tid))
        except WriteNotSent as e:
            # Nothing was sent, and every delete shares this bucket: stop, ask again on
            # the next sub-tick.
            print(f"   [{name}] delete of unmanaged slot {tid} rate-limited, not sent: {e}",
                  flush=True)
            break
        except Exception as e:
            print(f"   [{name}] delete of unmanaged slot {tid} FAILED: "
                  f"{type(e).__name__}: {e}", flush=True)
            ok = False
        outcome = actor.note_orphan_delete(tid, ok, time.time())
        print(f"   [{name}] unmanaged slot {tid}: "
              + {"deleted": "deleted",
                 "expired": "delete NOT VERIFIED, but it is past its own end time -- "
                            "giving up on it",
                 "pending": "delete NOT VERIFIED -- will ask again"}[outcome], flush=True)
        _log_slot_decision(con, name, table, ensure, act, True, ok)
    persist_slot_ids(actor, name)


def prepos_tick(con, pp, client, live: bool, floor_pct: "float | None" = None,
                hold: "str | None" = None):
    """One pre-positioning sub-tick: look at the newest logger row, decide, maybe write.

    Returns nothing; it logs. In SHADOW the decision is recorded as if it had been
    applied -- `note_write` is called either way -- because the entire question this is
    here to answer is HOW MANY WRITES a real day would produce. A shadow that did not
    advance its own state would re-propose the same create on every sub-tick and report a
    write storm that the live path would never actually make.

    `floor_pct` is the discharge floor the strategy last decided (live_floor_pct) and
    `hold` is the reason the strategy is holding or charging the pack, if it is; both are
    passed straight to the pre-positioner, which applies the hold off-peak only.
    """
    withdraw_orphans(con, pp, client, live, "PREPOS", "prepos_log", _db.ensure_prepos_log)
    row = _db.latest(con, "samples")
    if row is None:
        return
    age = time.time() - row["ts"]
    if age > PREPOS_MAX_AGE_S:
        return                      # stale: say nothing rather than decide on old data
    # ONE DECISION PER LOGGER ROW. The sub-tick and the logger are two clocks, so the
    # same row is routinely still the newest on the next sub-tick; fed in twice it
    # satisfied END_CONFIRM=2 from a single low sample and ended a cycle on a blip.
    if getattr(pp, "last_row_ts", None) == row["ts"]:
        return
    pp.last_row_ts = row["ts"]
    t = from_client.sample_to_telemetry(row)
    now = _dt.datetime.fromtimestamp(row["ts"])
    if not pp.has_history:
        # First sub-tick after a start or restart: take the baseline from the logger
        # rather than spending the next minute or two blind, and rather than mistaking a
        # compressor that is ALREADY running for the house's normal level.
        try:
            hist = con.execute(
                "SELECT ts, load_w FROM samples WHERE ok=1 AND ts >= ? ORDER BY ts",
                (int(row["ts"]) - prepos.BASELINE_WINDOW_S,)).fetchall()
            pp.seed([(r["ts"], r["load_w"]) for r in hist])
        except Exception as e:
            print(f"   [prepos] could not seed baseline: {type(e).__name__}: {e}",
                  flush=True)
    a = pp.observe(now, t.load_w, t.solar_w, t.soc_pct, live_floor_pct=floor_pct,
                   hold=hold)
    apply_slot_action(con, a, pp, client, live, "PREPOS", "prepos_log",
                      _db.ensure_prepos_log)


# A dated, one-day user override for the pre-peak top-up, for an experiment day that needs
# the pack full early. {"date": "YYYY-MM-DD", "target_pct": 99, "ready_by": "12:45",
# "why": "..."}. It applies only on its own date, so it expires by itself; a file that
# does not parse, or asks for something outside 20-100 %, is ignored and said so.
OVERRIDE_PATH = os.path.join(os.path.dirname(_db.DEFAULT_DB), "topup_override.json")
# Written after every completed strategy tick; the watchdog pages when it goes stale.
HEARTBEAT_PATH = os.path.join(os.path.dirname(_db.DEFAULT_DB), "controller_heartbeat.json")


def load_topup_override(now: _dt.datetime, path: "str | None" = None):
    """(target_pct, ready_by datetime or None, why) for today, or None.
    path None = OVERRIDE_PATH as it is NOW, not as it was at import, so the test suite
    can point the module away from the real file (tests/_isolate.py)."""
    path = OVERRIDE_PATH if path is None else path
    try:
        with open(path) as f:
            o = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        print(f"   [topup override] unreadable, ignored: {type(e).__name__}: {e}", flush=True)
        return None
    try:
        if o.get("date") != now.strftime("%Y-%m-%d"):
            return None
        target = float(o["target_pct"])
        if not 20.0 <= target <= 100.0:
            raise ValueError(f"target_pct {target} is outside 20-100")
        ready = None
        if o.get("ready_by"):
            hh, mm = str(o["ready_by"]).split(":")
            ready = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        return target, ready, str(o.get("why", ""))[:120]
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        print(f"   [topup override] invalid, ignored: {type(e).__name__}: {e}", flush=True)
        return None


def write_heartbeat(now: float, mode: str, path: "str | None" = None) -> None:
    path = HEARTBEAT_PATH if path is None else path
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": now, "mode": mode}, f)
        os.replace(tmp, path)
    except OSError as e:
        print(f"   [heartbeat] not written: {type(e).__name__}: {e}", flush=True)


def write_start_heartbeat(now: float, path: "str | None" = None) -> bool:
    """Stamp the liveness clock at startup -- ONCE per run of starts. After a deliberate stop
    the 20 minutes should count from the start, not from the last tick before the stop. But
    a controller that dies before its first tick and is restarted by systemd would stamp
    again every 30 s and never go stale, so a start is NOT stamped over another start: the
    clock then runs from the first one, and a crash loop pages 20 minutes after it began.
    Returns True when a stamp was written."""
    path = HEARTBEAT_PATH if path is None else path
    try:
        with open(path) as f:
            if json.load(f).get("mode") == "start":
                return False
    except (OSError, ValueError, AttributeError):
        pass                            # no heartbeat yet, or unreadable: stamp
    write_heartbeat(now, "start", path)
    return True


# Why the load follower must not spend the pack right now, set by every strategy tick
# (None = it may). Starts as a hold: before the first tick nothing is known.
_follow_hold: "str | None" = "no strategy tick yet"
# Why the follower's EXPORT branch must not run today, set by every strategy tick (None =
# it may). A dated top-up override asks for the pack at a stated level for an experiment;
# an export would take it 100 -> 96 and the top-up would then buy the difference back.
_export_block: "str | None" = "no strategy tick yet"
PEAK_NEED_MAX_AGE_S = 30 * 60


# The one hold that stops house-load slots but not an export slot (see Follower._decide).
HOLD_TOPUP_DONE = "the pre-peak top-up is finished -- holding that charge for the peak"


def follow_hold_reason(d, pol, ext) -> "str | None":
    """The follower may act only under plain OFFPEAK_SOLAR with no hold on the pack."""
    if d.mode == "PEAK":
        return None                     # the follower stands down in the peak by itself
    if d.mode != "OFFPEAK_SOLAR":
        return f"the strategy is in {d.mode} -- not discharging against a grid charge"
    # The car first: of the two holds below only the top-up one lets an export slot
    # through, and a charging car must not be the day that reason is the one returned.
    if pol.ev_hold_battery_offpeak and \
            getattr(ext, "ev_charging_w", 0.0) >= pol.ev_charging_threshold_w:
        return "the EV is charging -- the pack is held, not spent into the car"
    if getattr(d.state, "topup_done_peak", None):
        return HOLD_TOPUP_DONE
    return None


# --- the pack's discharge limiter -------------------------------------------------------
# Policy.pack_max_discharge_w. The limit exists ONLY while the grid is demonstrably there:
# what "there" looks like is known from 113,560 logged samples (grid 220.9-251.1 V, Grid.S
# always 1, LeftTime always 0). What a power cut looks like is NOT known -- none has been
# logged -- so the test is not "the grid reads absent" but "the grid does not read as it
# always has", which errs towards taking the limiter off.
LIMIT_FIELD = "BMSMaxDSGPower"
GRID_OK_V = (200.0, 260.0)
GRID_GONE_SAMPLES = 2           # this many newest samples off the on-grid signature: release
GRID_BACK_S = 300               # the grid must read normal for this long before limiting
GRID_SAMPLE_MAX_AGE_S = 90      # older than this, the newest sample says nothing about now
LIMITER_RELEASE_TRIES = 3       # writes of the release per outage. A write whose ack is lost
                                # may have landed, and every write that lands drops the
                                # unit's output for ~15 s -- off the grid, that is the house.
LIMITER_MAX_ON_PER_DAY = 3      # times a day the limit may be put (back) ON. Each off/on
                                # pair is two dropouts; past this the unit is left at the
                                # shipped value until tomorrow, which is the safe way
                                # to fail. Taking the limit OFF is never capped.
_limiter = {"tries": 0, "day": None, "on": 0}

# The device-side features the strategy tick may use. main() sets them from the driver's
# capabilities (resolve_features); everything else, every test included, gets them all.
_features = {"limiter": True, "clock": True, "field_restore": True}
# The codec of the device main() opened, for the parts that read logged samples rather
# than the device (the limiter's grid test). None means the default codec.
_device = {"codec": None}


def _limit_field(codec=None) -> str:
    """The device field that carries the pack's discharge limit."""
    c = codec or _device["codec"] or engine.DEFAULT_CODEC
    try:
        return c.native_keys(S.PACK_MAX_DISCHARGE_W)[0]
    except Exception:
        return LIMIT_FIELD


def _limiter_field_leased() -> bool:
    """A field-restore file (the leases of an experiment tool) names the limiter
    field: somebody else is responsible for it until that file is gone. Without this the
    file and the limiter took turns rewriting the field on every strategy tick."""
    try:
        with open(modeguard.FIELD_RESTORE_PATH) as f:
            r = json.load(f)
        # The file stops being honoured FIELD_RESTORE_MAX_AGE_S after its `until`
        # (modeguard.field_restore); the lease ends with it, or a file forgotten for
        # days would keep the limit on through a power cut.
        if time.time() > float(r.get("until", 0)) + modeguard.FIELD_RESTORE_MAX_AGE_S:
            return False
        return _limit_field() in (r.get("fields") or {r.get("field"): 1})
    except (OSError, ValueError, AttributeError, TypeError):
        return False


CLOCK_MAX_PER_DAY = 3           # TimeZone corrections SENT per day. A correct write is
                                # needed twice a year; if the unit keeps reporting the old
                                # value, each retry is another 10-20 s dropout, so the
                                # keeper stops for the day after this many.
CLOCK_STATE_PATH = data_path("clock_corrections.json")


def _clock_state(now: float) -> dict:
    """Today's count of sent corrections. Kept on disk so a restart or a deploy does not
    hand out three more."""
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    try:
        with open(CLOCK_STATE_PATH) as f:
            st = json.load(f)
        if st.get("day") == day:
            return {"day": day, "n": int(st.get("n", 0))}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {"day": day, "n": 0}


_clock_said = {"msg": None}


def _clock_say(msg: str) -> None:
    """Print a [CLOCK] notice that asks for no write only when it changes, so a condition
    that lasts all day (no usable Location, a half-hour zone, the cap spent) is one log
    line, not one every tick."""
    if msg != _clock_said["msg"]:
        _clock_said["msg"] = msg
        print(f"   [CLOCK] {msg}", flush=True)


def clock_may_correct(now: "float | None" = None) -> bool:
    """True while today's cap on sent TimeZone corrections is not spent. Spends nothing."""
    return _clock_state(time.time() if now is None else now)["n"] < CLOCK_MAX_PER_DAY


def clock_note_sent(now: "float | None" = None) -> None:
    """Count one sent correction. Called only once a write carrying TimeZone has gone out
    (acked or not); a write the rate limiter skipped never left, and costs nothing."""
    st = _clock_state(time.time() if now is None else now)
    st["n"] += 1
    try:
        os.makedirs(os.path.dirname(CLOCK_STATE_PATH), exist_ok=True)
        tmp = CLOCK_STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, CLOCK_STATE_PATH)
    except OSError as e:
        print(f"   [CLOCK] could not record the correction count: {e}", flush=True)


def limiter_may_limit(now: "float | None" = None) -> bool:
    """Count one more "put the limit on" against today's cap; False once it is spent."""
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() if now is None else now))
    if _limiter["day"] != day:
        _limiter["day"], _limiter["on"] = day, 0
    if _limiter["on"] >= LIMITER_MAX_ON_PER_DAY:
        return False
    _limiter["on"] += 1
    return True


def grid_reads_present(row) -> bool:
    """True only when this logger row carries the whole on-grid signature. The test is the
    device codec's own (for Pomcube: PomcubeCodec.grid_present)."""
    return bool((_device["codec"] or engine.DEFAULT_CODEC).grid_present(row))


def limiter_target(con, pol, now: "float | None" = None):
    """(watts to hold in BMSMaxDSGPower, why) -- or (None, why) to leave it as it is.

    The shipped value as soon as the newest GRID_GONE_SAMPLES samples are both off the
    on-grid signature. The limit only once every sample of the last GRID_BACK_S reads
    on-grid. Anything in between -- too few samples, a stale logger, a mixed window -- is
    "do not know", and nothing is written on a "do not know".
    """
    limit = getattr(pol, "pack_max_discharge_w", None)
    if not limit:
        return None, "no limiter configured"
    shipped = float(getattr(pol, "pack_shipped_max_discharge_w", 12500.0))
    now = time.time() if now is None else now
    try:
        rows = con.execute("SELECT ts, grid_v, raw FROM samples WHERE ok=1 AND ts >= ? "
                           "ORDER BY ts", (now - GRID_BACK_S - 30,)).fetchall()
    except Exception as e:
        return None, f"samples unreadable ({type(e).__name__})"
    if len(rows) < GRID_GONE_SAMPLES or now - rows[-1]["ts"] > GRID_SAMPLE_MAX_AGE_S:
        return None, "no fresh samples"
    seen = [grid_reads_present(r) for r in rows]
    if not any(seen[-GRID_GONE_SAMPLES:]):
        return shipped, (f"the grid has not read normal on the last {GRID_GONE_SAMPLES} "
                         f"samples -- limiter off")
    if all(seen) and len(rows) >= 3 and rows[-1]["ts"] - rows[0]["ts"] >= GRID_BACK_S * 0.8:
        return float(limit), f"grid present for {GRID_BACK_S // 60} min"
    return None, "grid state not settled"


def limiter_tick(con, client, pol, live: bool):
    """The fast half: take the limiter OFF without waiting for the strategy tick. Putting
    it back on is the strategy tick's job (it is in no hurry, and it goes through the same
    write-on-change path as every other field)."""
    from solar_follower.common.errors import WriteNotSent
    if not _features["limiter"]:
        return
    if not getattr(pol, "pack_max_discharge_w", None) or _limiter_field_leased():
        return
    LIMIT_FIELD = _limit_field(_codec(client))      # noqa: N806 -- the device's own name
    want, why = limiter_target(con, pol)
    shipped = float(pol.pack_shipped_max_discharge_w)
    if want != shipped:
        if want is not None:
            # Only a grid that reads normal again ends the episode. A "do not know"
            # between two "release"s is what a bad link in a power cut looks like, and
            # resetting on it made the three tries thirty.
            _limiter["tries"] = 0
        return
    if _same(_last_applied.get(LIMIT_FIELD), int(shipped)):
        return
    if _limiter["tries"] >= LIMITER_RELEASE_TRIES:
        return                              # said once, when the last try was spent
    if not live:
        _last_applied[LIMIT_FIELD] = int(shipped)
        print(f"   [SHADOW:LIMITER] WOULD SET {LIMIT_FIELD}={int(shipped)} -- {why}", flush=True)
        return
    # Read before writing: a read costs nothing, a write drops the unit's output. After a
    # restart in the middle of a power cut the unit may hold the shipped value already.
    try:
        cur = (client.get_config() or {}).get(LIMIT_FIELD)
    except Exception:
        cur = None
    if cur is not None and _same(cur, int(shipped)):
        _last_applied[LIMIT_FIELD] = int(shipped)
        print(f"   [LIMITER] {LIMIT_FIELD} already reads {int(shipped)} -- {why}", flush=True)
        return
    _limiter["tries"] += 1
    last = _limiter["tries"] >= LIMITER_RELEASE_TRIES
    try:
        client.apply_config({LIMIT_FIELD: int(shipped)})
        _last_applied[LIMIT_FIELD] = int(shipped)
        print(f"   [LIVE:LIMITER] {LIMIT_FIELD}={int(shipped)} -- {why}", flush=True)
    except WriteNotSent as e:
        _limiter["tries"] -= 1              # no packet left: not a try
        print(f"   [LIMITER] release not sent yet: {e}", flush=True)
    except Exception as e:
        print(f"   [LIMITER] release try {_limiter['tries']} of {LIMITER_RELEASE_TRIES} was "
              f"not confirmed ({type(e).__name__}: {e})"
              + (" -- not trying again in this outage; the next read decides" if last else ""),
              flush=True)


class ReserveState:
    """The follower's energy-gate reserve and when it was computed.

    Held in one object so that the slow 300 s refresh and the refresh at the end of a peak
    window (`refresh_reserve_at_peak_end`) are the same computation and write the same
    fields. `peak_need` is the figure the pre-peak top-up sizes itself to; it is only
    replaced when the forecast contains a peak window, as before.
    """

    def __init__(self):
        self.kwh, self.why = follow.NO_FORECAST_RESERVE_KWH, "not computed yet"
        self.ts = 0.0                   # when kwh was last computed (never, yet)
        self.peak_need, self.peak_need_ts = None, 0.0
        self.was_peak = None            # is_peak at the previous check; None before the first


def refresh_reserve(con, tariff, rs: ReserveState, now_ts: "float | None" = None) -> bool:
    """Recompute the reserve from the day-ahead forecast. Returns True when it succeeded.
    `now_ts` is the clock in epoch seconds; None means the wall clock (tests pass one).

    On any failure the previous values stay in force and the error is printed, because a
    forecast that fails once has not changed what the pack owes the evening.
    """
    try:
        # With no `now_ts` the clock is read at each use, exactly as the loop always did:
        # in particular the stamp is taken AFTER the forecast has run, so a slow forecast
        # cannot make a reserve look older than it is.
        def clock():
            return time.time() if now_ts is None else now_ts
        steps = _forecast.forecast_steps(
            con, _dt.datetime.fromtimestamp(clock()), horizon_days=1.25,
            uplift_z=follow.RESERVE_UPLIFT_Z)
        rs.kwh, rs.why = follow.peak_reserve_kwh(
            steps, tariff, _dt.datetime.fromtimestamp(clock()))
        rs.ts = clock()
        need = follow.peak_need_kwh(steps, tariff)
        if need is not None:
            rs.peak_need, rs.peak_need_ts = need, clock()
        return True
    except Exception as e:
        # Keep the last good reserve rather than falling to the fallback.
        print(f"[follow reserve] {type(e).__name__}: {e} -- holding "
              f"{rs.kwh:.1f} kWh", flush=True)
        return False


def refresh_reserve_at_peak_end(con, tariff, rs: ReserveState,
                                now: "_dt.datetime | None" = None) -> bool:
    """Recompute the reserve on the first call after a peak window has ended.

    Without this, a reserve computed inside the peak stays in use until the next 300 s
    refresh, and follow.POST_PEAK_GUARD_S keeps the follower stood down until then. The
    A study on one installation measured 0 to 0.1 kWh a night of import lost to that wait.
    Returns True when this call attempted the refresh. The guard
    itself is not changed: a fresh reserve is what its own condition asks for. If the
    forecast fails the old values stay, and the 300 s refresh tries again.
    """
    now = now or _dt.datetime.now()
    peak = bool(tariff is not None and tariff.is_peak(now))
    ended = rs.was_peak is True and not peak
    rs.was_peak = peak
    if not ended:
        return False
    print("[follow reserve] the peak window has ended -- refreshing the reserve now",
          flush=True)
    refresh_reserve(con, tariff, rs, now.timestamp())
    return True


def seconds_until_peak_ends(tariff, now: _dt.datetime, limit_s: int) -> "int | None":
    """Seconds from `now` until the current peak window ends, when that is within
    `limit_s` seconds; None when `now` is not in a peak window or it lasts longer.
    Scans in 5 s steps. Used so that the loop wakes just after a window ends instead of
    sleeping through the end of it (the refresh at peak end needs a pass right after)."""
    try:
        if tariff is None or not tariff.is_peak(now):
            return None
        for k in range(5, min(int(limit_s), 3600) + 1, 5):     # at most 720 steps
            if not tariff.is_peak(now + _dt.timedelta(seconds=k)):
                return k
    except Exception:
        return None                 # a tariff that raises must not shorten or stop the loop
    return None


def _follow_seed_rows(con, row):
    """The logger rows just before `row`, to fill a follower's smoothing window after a
    start. Strictly BEFORE this row: observe() records the row itself, and seeding it as
    well put the newest sample into the window twice. None when the query fails."""
    try:
        hist = con.execute(
            "SELECT ts, load_w, solar_w FROM samples WHERE ok=1 AND ts >= ? AND ts < ? "
            "ORDER BY ts",
            (int(row["ts"]) - follow.SMOOTH_WINDOW_S, row["ts"])).fetchall()
        return [(r["ts"], r["load_w"], r["solar_w"]) for r in hist]
    except Exception as e:
        print(f"   [follow] could not seed window: {type(e).__name__}: {e}",
              flush=True)
        return None


def follow_tick(con, fw, pp, client, live: bool, reserve_kwh: float,
                reserve_ts: "float | None" = None, floor_pct: "float | None" = None,
                shadow=None):
    """One load-following sub-tick. Same shape as prepos_tick, same DB-reader rule.

    `pp` is passed only so the follower can see whether pre-positioning is mid-cycle --
    prepos has priority on the slot, and two modules writing slots at once would
    double-count straight into an export. It may be None when --prepos off.

    `reserve_ts` is when `reserve_kwh` was computed and `floor_pct` is the discharge
    floor the strategy last decided (live_floor_pct); both go straight to the follower.

    `shadow` is a follow_shadow.FollowShadow or None. It is fed the same row and the same
    inputs right after the live follower has decided and applied, and it has no client.
    """
    withdraw_orphans(con, fw, client, live, "FOLLOW", "follow_log", _db.ensure_follow_log)
    row = _db.latest(con, "samples")
    if row is None:
        return
    if time.time() - row["ts"] > PREPOS_MAX_AGE_S:
        return                      # stale: say nothing rather than decide on old data
    # One decision per logger row, as in prepos_tick: the same row read by several
    # sub-ticks went into the smoothing window several times, so the "quantile of six
    # samples" was a quantile of one or two.
    if getattr(fw, "last_row_ts", None) == row["ts"]:
        return
    fw.last_row_ts = row["ts"]
    t = from_client.sample_to_telemetry(row)
    now = _dt.datetime.fromtimestamp(row["ts"])
    if not fw.ticks_seen:
        # First sub-tick after a start or restart: fill the smoothing window from the
        # logger rather than sizing the first slot off a single sample, which is exactly
        # the noise the estimator exists to reject.
        # Strictly BEFORE this row: observe() records the row itself, and seeding it as
        # well put the newest sample into the window twice.
        seed = _follow_seed_rows(con, row)
        if seed is not None:
            fw.seed(seed)
    # The sun, for the follower's export branch: the newest ok weather row's shortwave
    # irradiance, only if that row is at most 45 minutes old. Anything else is None, and
    # with None the follower does not export.
    try:
        wx = _db.latest(con, "weather", max_age_s=2700)
        sun_wm2 = None if wx is None or wx["shortwave_wm2"] is None \
            else float(wx["shortwave_wm2"])
    except Exception:
        sun_wm2 = None
    # The pack's measured power, for the same branch. Straight from the row, not from the
    # Telemetry above, which reads a missing value as 0 W -- and 0 W would pass for "the
    # pack is supplying nothing".
    batt = row["batt_w"] if "batt_w" in row.keys() else None
    battery_w = float(batt) if isinstance(batt, (int, float)) else None
    a = fw.observe(now, t.load_w, t.solar_w, t.soc_pct, reserve_kwh,
                   prepos_busy=bool(pp is not None and pp.busy), hold=_follow_hold,
                   live_floor_pct=floor_pct, reserve_ts=reserve_ts, sun_wm2=sun_wm2,
                   battery_w=battery_w,
                   hold_allows_export=(_follow_hold == HOLD_TOPUP_DONE),
                   export_block=_export_block)
    apply_slot_action(con, a, fw, client, live, "FOLLOW", "follow_log",
                      _db.ensure_follow_log)
    if shadow is not None:
        # AFTER the live decision and write, with the same inputs. The shadow call catches
        # its own errors; this try only covers the lines that prepare its arguments.
        try:
            grid = row["grid_w"] if "grid_w" in row.keys() else None
            shadow.step(con, fw, now, t.load_w, t.solar_w, t.soc_pct, grid, reserve_kwh,
                        reserve_ts=reserve_ts, floor_pct=floor_pct,
                        prepos_busy=bool(pp is not None and pp.busy), hold=_follow_hold,
                        sun_wm2=sun_wm2, battery_w=battery_w,
                        hold_allows_export=(_follow_hold == HOLD_TOPUP_DONE),
                        export_block=_export_block,
                        seed_rows=(None if shadow.fw.ticks_seen
                                   else _follow_seed_rows(con, row)))
        except Exception as e:
            print(f"   [SHADOW:FOLLOW-BURST] could not prepare its inputs: "
                  f"{type(e).__name__}: {e}", flush=True)


def apply_slot_action(con, a, actor, client, live: bool, name: str, table: str, ensure):
    """Write path shared by both slot-writing modules (`prepos` and `follow`).

    One copy on purpose. Both modules emit the same Action and both need the same four
    properties of the path underneath it -- a shadow that advances its own state, a
    persisted decision, a failure that is logged rather than raised, and a budget that
    counts packets rather than successes. Two copies of that would drift, and the half
    that drifted would be the half nobody was watching.
    """
    if not a.is_write:
        return                      # quiet by design: a log line every 15 s is noise
    tag = name if live else f"SHADOW:{name}"

    def record(action, ok):
        _log_slot_decision(con, tag, table, ensure, action, live, ok)

    if not live:
        print(f"   [{tag}] WOULD {a.kind.upper()}"
              + (f" {a.watts} W" if a.watts is not None else "")
              + f" -- {a.reason} [{actor.writes_used + 1}/{actor.max_writes} writes today]",
              flush=True)
        # A shadow create needs an id for the state machine to track the cycle by; the
        # device would have assigned one. The timestamp is what the live path uses too.
        if a.kind == "create":
            a = a._replace(timer_id=str(a.start_ts))
        record(a, True)
        actor.note_write(a, ok=True)
        return
    from solar_follower.common.errors import WriteNotSent
    from solar_follower.common.ratelimit import RateLimitExceeded
    # Keep the slot inside the gate's hold ceiling, so the gate's refusal is a backstop and
    # not a refusal that comes back every 15 s.
    ceiling = getattr(client, "hold_ceiling_w", None)
    if a.kind in ("create", "modify") and a.watts is not None and callable(ceiling):
        try:
            cap = int(ceiling())
        except (TypeError, ValueError):
            cap = None
        if cap is not None and a.watts > cap:
            print(f"   [{tag}] {a.kind} {a.watts} W is above the device's hold limit; "
                  f"sending {cap} W", flush=True)
            a = a._replace(watts=cap)
    try:
        if a.kind == "create":
            ok, tid = client.create_slot(a.start_ts, a.end_ts, a.watts)
            a = a._replace(timer_id=tid)
        elif a.kind == "modify":
            ok = client.modify_slot(a.timer_id, a.start_ts, a.end_ts, a.watts)
        else:
            ok = client.delete_slot(a.timer_id)
    except WriteNotSent as e:
        # NOT a failed write: the limiter refuses before any packet is sent. Logging it
        # as FAILED, recording ok=0 and charging the daily write budget for it described
        # a link problem that did not happen. The module is told nothing was sent and
        # proposes the action again on the next sample.
        if isinstance(e, RateLimitExceeded):
            print(f"   [{tag}] {a.kind} rate-limited, not sent: {e}", flush=True)
        else:
            print(f"   [{tag}] {a.kind} refused by the safety gate "
                  f"({type(e).__name__}), not sent: {e}", flush=True)
        actor.note_unsent(a)
        return
    except Exception as e:
        # A failed slot write is not an emergency: the unit's own dispatch still covers
        # the cycle, just with the ramp-in lag this module exists to remove.
        print(f"   [{tag}] {a.kind} FAILED: {type(e).__name__}: {e}", flush=True)
        record(a, False)
        actor.note_write(a, ok=False)
        persist_slot_ids(actor, name)
        return
    print(f"   [{tag}] {a.kind}"
          + (f" {a.watts} W" if a.watts is not None else "")
          + (" ok" if ok else " NOT VERIFIED")
          + f" -- {a.reason} [{actor.writes_used + 1}/{actor.max_writes} writes today]",
          flush=True)
    record(a, ok)
    # An unverified create that came back with an id, and any failed modify, leave a slot
    # that may be live on the unit: note_write hands it to the actor's ledger, and
    # withdraw_orphans deletes it from the next sub-tick on.
    actor.note_write(a, ok=bool(ok))
    persist_slot_ids(actor, name)


def tick(con, tariff, pol, state, client, live: bool, strategy: str = "rule",
         mode_guard: str = "off", peak_need_kwh: "float | None" = None):
    global _follow_hold, _export_block
    now = _dt.datetime.now()
    t, src = read_telemetry(con, client)
    try:
        ext = _signals.build_signals(con, now)
    except Exception as e:              # signals refine the decision; they must not stop it
        print(f"   [signals failed] {type(e).__name__}: {e} -- deciding without them", flush=True)
        ext = engine.ExternalSignals()
    ext.peak_need_kwh = peak_need_kwh
    plan = tariff.to_rateplan(now)
    ov = load_topup_override(now)
    # The override is for TODAY'S peak only. After that peak the "next peak" is tomorrow's,
    # and the still-valid file used to be read as "be full by 12:45, which has passed":
    # a 16 kWh grid charge late in the evening (found in review, by simulation).
    ps_next = plan.next_peak_start(now)
    if ov and (ps_next is None or ps_next.date() != now.date()):
        ov = None
    if ov:
        ext.topup_override_pct, ext.topup_ready_by = ov[0], ov[1]
        # the override may ask for more than the everyday grid-charge ceiling; the
        # guardrail below has to know, or it would clamp the write back to that ceiling
        if not engine.override_late(ext, now):     # a spent override raises no ceiling
            pol = _replace(pol, full_target_pct=max(pol.full_target_pct, ov[0]))
        print(f"   [topup override] today: to {ov[0]:.0f}%"
              + (f" by {ov[1]:%H:%M}" if ov[1] else "") + (f" -- {ov[2]}" if ov[2] else ""),
              flush=True)
    codec = _codec(client)
    d = engine.decide(now, t, plan, pol, ext, state, codec=codec)
    _follow_hold = follow_hold_reason(d, pol, ext)
    ov_pct = getattr(ext, "topup_override_pct", None)
    _export_block = (None if ov_pct is None else
                     f"a dated top-up override asks for {ov_pct:.0f}% today")
    # For the slot modules: the floor as the device will hold it, in tenths of a percent.
    floor_held = codec.decode(d.config).get(S.DISCHARGE_FLOOR_PCT)
    _live_floor["raw"] = None if floor_held is None else int(round(floor_held * 10))
    print(f"{now:%m-%d %H:%M} SoC={t.soc_pct:.0f}% [{src}] [RULE:{d.mode}] {d.reason} "
          f"| solar_fc={ext.solar_forecast_kwh_today} hvac={ext.hvac_running} "
          f"tmax={getattr(ext, 'tmax_f_today', None)} "
          f"peak_need={'--' if peak_need_kwh is None else format(peak_need_kwh, '.1f')}kWh",
          flush=True)

    # Always compute AND log the LP's decision too, whether or not it's the one being
    # applied -- this is what lets the digest/journal show "what the other strategy
    # would have done" tick by tick, not just in the once-a-day dollar backtest.
    try:
        lp_cfg, lp_reason, lp_intent = lp_live.lp_decide(con, tariff, pol, now, t.soc_pct,
                                                         codec=codec)
    except Exception as e:              # the shadow LP must never block the live rule write
        lp_cfg, lp_reason, lp_intent = None, f"LP failed: {type(e).__name__}: {e}", None
    print(f"           [LP:{lp_intent or '--'}] {lp_reason}", flush=True)

    # WHAT "RULE" ACTUALLY IS HERE. engine.decide() with prepeak_topup_enabled=True
    # grid-charges toward full_target_pct ahead of the peak, which is precisely what the
    # backtest calls `planner`, NOT what it calls `rule` (that one is PV-only and is the
    # strategy to avoid when the array is small against the load). So the live fallback
    # chain is already LP -> planner, which is the right order: the LP and the planner
    # finish close together in backtests, and the LP's case is robustness
    # (tariff-agnostic, right-sized, no hand-tuned window) rather than dollars.
    #
    # FILL is an explicit manual override (armed via engine.py's --fill); it must win
    # over an automated strategy choice regardless of --strategy.
    fill_active = d.mode.startswith("FILL")
    if strategy == "lp" and lp_cfg is not None and not fill_active:
        chosen_cfg, label = lp_cfg, f"LP:{lp_intent}"
    else:
        chosen_cfg, label = d.config, f"RULE:{d.mode}"

    if live and d.mode not in ("FILL_OFFPEAK",):   # FILL_OFFPEAK handled by the FILL loop
        cfg, notes = clamp_cfg(chosen_cfg, pol, codec)
        if notes:
            print("   [guardrail]", "; ".join(notes), flush=True)
        from solar_follower.common.errors import WriteNotSent
        try:
            unit_cfg = client.get_config()
        except Exception as e:                  # a missed read must not block a needed write
            print(f"   [config read failed] {type(e).__name__}: {e}", flush=True)
            unit_cfg = None
        log_shadow_modes(now, t, tariff, pol, ext, unit_cfg)
        modeguard.note_read(con, unit_cfg, codec=codec)  # keeps the watchdog's mode alarm fresh
        pause = modeguard.paused() if mode_guard == "live" else None
        if pause:                           # a scheduled mode test: log, don't write
            mode_guard = "shadow"
            print(f"   [MODE-GUARD] paused until {_dt.datetime.fromtimestamp(float(pause['until'])):%H:%M}"
                  f" -- {pause.get('why', '')}", flush=True)
        guard, guard_why, guard_from = (modeguard.plan(con, unit_cfg, codec=codec)
                                        if mode_guard != "off" else ({}, None, ""))
        if guard_why:
            print(f"   [{'MODE-GUARD' if mode_guard == 'live' else 'SHADOW:MODE-GUARD'}] "
                  f"{guard_why}", flush=True)
        if guard and mode_guard == "live":
            cfg = {**cfg, **guard}          # same write as the tick's own: one blip, not two
        elif guard:
            modeguard.record(con, guard_from, False, None, guard_why)
        LIMIT_FIELD = _limit_field(codec)           # noqa: N806 -- the device's own name
        lim, lim_why = (limiter_target(con, pol) if _features["limiter"]
                        else (None, "the device has no pack discharge limit"))
        if lim is not None and _limiter_field_leased():
            print(f"   [LIMITER] a field-restore file names {LIMIT_FIELD} -- leaving it to "
                  f"that", flush=True)
        elif lim is not None:               # the pack's discharge limiter, or its release
            # Against what config_delta itself will compare with: the unit's read, or,
            # when that failed, what this process last applied. (A failed read used to
            # count as "differs" on every tick and spend the day's cap on no write.)
            ref = unit_cfg if unit_cfg else _last_applied
            differs = not ref or not _same(ref.get(LIMIT_FIELD), int(lim))
            turning_on = differs and int(lim) != int(pol.pack_shipped_max_discharge_w)
            if turning_on and not limiter_may_limit():
                print(f"   [LIMITER] the limit has been put on {LIMITER_MAX_ON_PER_DAY} times "
                      f"today -- leaving {LIMIT_FIELD} as it is until tomorrow", flush=True)
            else:
                cfg = {**cfg, LIMIT_FIELD: int(lim)}
                if differs:
                    print(f"   [LIMITER] {LIMIT_FIELD} -> {int(lim)}: {lim_why}", flush=True)
        # The unit's clock: its TimeZone must follow daylight saving, which the firmware
        # does not do by itself (see solar_follower/drivers/pomcube/unitclock.py). Never in the peak: a
        # tick that would not otherwise write pays a 10-20 s dropout for this one, and in
        # the peak the grid carries that at the peak price. A failed read asks for none.
        clk, clk_why = (codec.clock_correction(unit_cfg) if _features["clock"]
                        else ({}, None))
        if clk and plan.is_peak(now):
            _clock_say(f"{clk_why} -- waiting for the peak to end")
            clk = {}
        elif clk and not clock_may_correct():
            _clock_say(f"{clk_why} -- but {CLOCK_MAX_PER_DAY} corrections were already "
                       f"sent today; leaving it until tomorrow")
            clk = {}
        elif clk:
            print(f"   [CLOCK] {clk_why}", flush=True)
        elif clk_why:                       # nothing to write, and nothing new to say
            _clock_say(clk_why)
        if clk:
            cfg = {**cfg, **clk}
        frest, frest_why = (modeguard.field_restore(unit_cfg) if _features["field_restore"]
                            else ({}, None))
        if frest:                           # an expired field experiment: put the field back
            frest, frest_notes = safety_guard(frest, pol, codec)
            if frest_notes:
                print("   [guardrail]", "; ".join(frest_notes), flush=True)
            cfg = {**cfg, **frest}
            print(f"   [FIELD-TEST] {frest_why}", flush=True)
        delta = config_delta(cfg, unit_cfg, _last_applied)
        guarded = bool(guard) and mode_guard == "live" and any(k in delta for k in guard)
        if not delta:
            # The unit is KNOWN to hold cfg here, so record it. Without this line the
            # in-sync path leaves _last_applied empty, and the next tick whose config read
            # drops -- routine on a lossy link -- has no reference at all and re-sends every field. That
            # is the write storm this whole patch exists to stop, coming back on precisely
            # the ticks where the radio is worst and a write is least likely to be acked.
            _last_applied.update(cfg)
            print(f"   [LIVE:{label}] in sync, no write", flush=True)
            return d.state
        # A client behind the write gate returns without sending: nothing went out, so
        # nothing is counted against the day's cap.
        clock_field = (codec.native_keys(S.DEVICE_UTC_OFFSET_H)[0]
                       if S.DEVICE_UTC_OFFSET_H in getattr(codec, "SUPPORTED", ()) else None)
        clock_sent = (clock_field is not None and clock_field in delta
                      and getattr(client, "allow_writes", True) is not False)
        try:
            client.apply_config(delta)
            if clock_sent:
                clock_note_sent()
            _last_applied.update(cfg)
            print(f"   [LIVE:{label}] applied:", json.dumps(delta),
                  "(vs unit read-back)" if unit_cfg else "(vs last applied)", flush=True)
            if guarded:
                modeguard.record(con, guard_from, True, True, guard_why)
        except WriteNotSent as e:
            from solar_follower.common.ratelimit import RateLimitExceeded
            tag = "rate-limit" if isinstance(e, RateLimitExceeded) else "write gate"
            print(f"   [{tag}] skipped write: {e}", flush=True)
        except Exception as e:
            if clock_sent:                  # it went out; a lost ack may still have landed
                clock_note_sent()
            # A lost ack still counts against the guard's daily cap: the patch may have
            # landed, and the cap bounds PACKETS, not successes.
            if guarded:
                modeguard.record(con, guard_from, True, False,
                                 f"{guard_why} -- {type(e).__name__}: {e}")
            raise
    else:
        print(f"   [SHADOW:{label}] would apply:", json.dumps(chosen_cfg), flush=True)
        log_shadow_modes(now, t, tariff, pol, ext, None)
    return d.state


# What each controller feature needs from the device. A feature the driver cannot do is
# switched off at start-up with a line saying so, rather than failing on every tick.
FEATURE_NEEDS = {
    "live": Capability.SOC_THRESHOLDS,
    "prepos": Capability.AC_OUTPUT_HOLD,
    "follow": Capability.AC_OUTPUT_HOLD,
    "follow_burst": Capability.AC_OUTPUT_HOLD,
    "mode_guard": Capability.WORK_MODE,
    "limiter": Capability.PACK_DISCHARGE_LIMIT,
    "clock": Capability.DEVICE_CLOCK,
    "field_restore": Capability.NATIVE_FIELD_RESTORE,
}


def resolve_features(capabilities, args) -> tuple[dict, list]:
    """(the features to run, notes). `args` carries live, prepos, follow, follow_burst and
    mode_guard as the command line gave them. A feature the driver lacks the capability for
    is turned off ("off" or False), and a note names it and the capability it needs. The
    shadow and live settings of a supported feature are passed through unchanged."""
    caps = set(capabilities)
    want = {"live": bool(args.live), "prepos": args.prepos, "follow": args.follow,
            "follow_burst": args.follow_burst, "mode_guard": args.mode_guard,
            "limiter": True, "clock": True, "field_restore": True}
    out, notes = dict(want), []
    for name, need in FEATURE_NEEDS.items():
        if need in caps:
            continue
        on = want[name] not in (False, "off")
        out[name] = False if isinstance(want[name], bool) else "off"
        if on and name not in ("limiter", "clock", "field_restore"):
            notes.append(f"--{name.replace('_', '-')} is off: this device driver has no "
                         f"{need.value} capability")
        elif on:
            notes.append(f"the {name.replace('_', ' ')} feature is off: this device driver "
                         f"has no {need.value} capability")
    return out, notes


def main():
    ap = argparse.ArgumentParser(description="solar-follower adaptive controller (shadow/live)")
    ap.add_argument("--driver", default=None,
                    help="the device driver (default: SOLAR_FOLLOWER_DRIVER, else pomcube). "
                         "See docs/DRIVERS.md.")
    ap.add_argument("--allow-simulated", action="store_true",
                    help="allow a simulated driver such as 'fake' (for trying things out)")
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--policy", default=os.path.join(repo_root(), "config", "policy.json"))
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--live", action="store_true",
                    help="apply the selected --strategy's decisions to the battery "
                         "within guardrails (default: shadow, no writes)")
    ap.add_argument("--strategy", choices=["rule", "lp"], default="rule",
                    help="which strategy's decision --live applies (default: rule). "
                         "Both are always computed and logged every tick regardless. "
                         "NOTE: with prepeak_topup_enabled the rule engine IS the "
                         "backtest's `planner` -- see tick() -- so `rule` here is the "
                         "second-best strategy in the tournament, not the worst.")
    ap.add_argument("--rescore", action="store_true",
                    help="wipe strategy_eval and rebuild it from all logged history with "
                         "the current scoring, then exit. Use after a scoring fix so the "
                         "stored evidence matches the code that produced the ranking.")
    ap.add_argument("--prepos", choices=["off", "shadow", "live"], default="shadow",
                    help="HVAC pre-positioning: cover a compressor start with a timer "
                         "slot. 'shadow' (default) decides and logs but never writes, "
                         "and is independent of --live -- a live strategy does NOT imply "
                         "live pre-positioning. 'live' sends real writes to the unit.")
    ap.add_argument("--prepos-interval", type=int, default=PREPOS_INTERVAL_S,
                    help="seconds between pre-positioning sub-ticks inside the peak "
                         "window (default matches the unit's ~15 s scheduler tick)")
    ap.add_argument("--follow", choices=["off", "shadow", "live"], default="shadow",
                    help="off-peak load following: hold one continuous timer slot "
                         "covering the house baseline off the pack instead of the grid, "
                         "above the energy the next peak window is forecast to need. "
                         "'shadow' (default) decides and logs but never writes, and is "
                         "independent of --live. 'live' sends real writes to the unit, and "
                         "hands prepos's off-peak branch over to this module.")
    ap.add_argument("--follow-burst", choices=["off", "shadow", "live"], default="off",
                    help="the burst options of the off-peak load follower: a 45 s smoothing "
                         "window, a 100 W resize deadband, and an upward resize after 32 s "
                         "instead of 60 s when the load steps up and stays up. 'off' "
                         "(default) is today's behaviour. 'shadow' runs a second follower "
                         "with the options on beside the live one; it never writes to the "
                         "unit and logs what it would have written to follow_shadow_log. "
                         "'live' gives the options to the live follower.")
    ap.add_argument("--mode-guard", choices=["off", "shadow", "live"], default="shadow",
                    help="re-assert Self Sufficiency when the unit reads back another mode "
                         "(live path only; see modeguard.py). off for a mode experiment")
    ap.add_argument("--follow-max-writes", type=int, default=follow.MAX_WRITES_PER_DAY,
                    help="hard ceiling on slot writes per DAY for the load follower. A "
                         "runaway guard, not a budget: a slot renewed every ~13 min "
                         "across a 10-hour night is ~46 writes before a single resize.")
    ap.add_argument("--prepos-max-writes", type=int, default=prepos.MAX_WRITES_PER_DAY,
                    help="hard ceiling on slot writes per DAY; past it the "
                         "pre-positioner refuses and logs why (deletes are always let "
                         "through). A runaway guard, not a budget: real demand is "
                         "10-49 writes a day.")
    args = ap.parse_args()

    tariff = load_tariff(args.rate)
    pol = load_policy(args.policy)
    con = _db.connect(args.db)
    calib = cost.load_calib()
    if args.rescore:
        # Back-fix: rows written by an older scorer are not comparable with rows written
        # by this one, and a table holding both is worse than either. Rebuild it whole.
        # Deliberately BEFORE the client is opened -- re-scoring reads logged history and
        # touches no hardware, so it must not need a transport, must not contend for
        # UDP 11018 with the logger, and must run on any box holding a copy of the db.
        con.execute("DROP TABLE IF EXISTS strategy_eval")
        con.commit()
        _db.ensure_strategy_eval(con)
        n = evaluate_days(con, tariff, pol, calib, max_days=None)
        print(f"[rescore] rebuilt strategy_eval over {n} days", flush=True)
        return

    from solar_follower.safety import open_device
    # Either live path needs the transport unlocked. Tying this to --live alone made
    # `--prepos live` without `--live` a trap: every slot write would come back gated,
    # the pre-positioner would record it as a failed write, and the log would read like a
    # link problem rather than a flag the operator never set.
    from solar_follower import drivers as _drivers
    from solar_follower.common.env import load_env as _load_env
    name = _drivers.selected_name(_load_env(), args.driver)
    _drivers.check_simulated(name, args.allow_simulated, "the controller")
    feats, notes = resolve_features(_drivers.driver_class(name).CAPABILITIES, args)
    for n in notes:
        print(f"driver {name}: {n}", flush=True)
    args.live, args.prepos, args.follow = feats["live"], feats["prepos"], feats["follow"]
    args.follow_burst, args.mode_guard = feats["follow_burst"], feats["mode_guard"]
    _features.update(limiter=feats["limiter"], clock=feats["clock"],
                     field_restore=feats["field_restore"])
    client = open_device(name,
                         allow_writes=(args.live or args.prepos == "live"
                                       or args.follow == "live"),
                         policy=pol)
    _device["codec"] = client.codec
    mode = f"LIVE ({args.strategy}, guardrailed writes)" if args.live else "SHADOW (no writes)"
    print(f"adaptive controller up: {mode} tariff={tariff.name} floor={pol.reserve_floor_pct}% "
          f"max={pol.full_target_pct}%", flush=True)

    # A LIVE follower subsumes prepos's off-peak branch: it already covers the compressor
    # that branch was placed for, plus the baseline underneath it. In SHADOW it does not,
    # deliberately -- switching prepos's live off-peak coverage off to make room for a
    # module that is not writing yet would be a regression dressed up as an experiment.
    pp = (None if args.prepos == "off"
          else prepos.Prepositioner(tariff, pol.reserve_floor_pct,
                                    max_writes=args.prepos_max_writes,
                                    offpeak=(args.follow != "live")))
    if pp is not None:
        print(f"pre-positioning: {args.prepos.upper()} every {args.prepos_interval}s in "
              f"the peak window"
              + (" (and off-peak while the pack is full and the sun is up)"
                 if pp.offpeak else " ONLY (off-peak handed to the load follower)")
              + f", ceiling {args.prepos_max_writes} writes/day",
              flush=True)

    fw = (None if args.follow == "off"
          else follow.Follower(tariff, pol.reserve_floor_pct, pol.battery_capacity_kwh,
                               max_writes=args.follow_max_writes,
                               export_when_full=pol.export_when_full,
                               export_ride_array=pol.export_ride_array,
                               burst=(args.follow_burst == "live")))
    shadow = None
    if fw is None and args.follow_burst != "off":
        print(f"WARNING: --follow-burst {args.follow_burst} has no effect because --follow "
              f"is off; there is no load follower to give the burst options to.",
              flush=True)
    if fw is not None and args.follow_burst == "shadow":
        from solar_follower.adaptive.follow_shadow import FollowShadow
        shadow = FollowShadow(tariff, pol.reserve_floor_pct, pol.battery_capacity_kwh,
                              max_writes=args.follow_max_writes)
        print("load following burst options: SHADOW (a second follower, never writes; "
              "see follow_shadow_log)", flush=True)
    elif fw is not None and args.follow_burst == "live":
        print("load following burst options: LIVE", flush=True)
    if fw is not None:
        print(f"load following: {args.follow.upper()} every {args.prepos_interval}s "
              f"outside the peak window, floor = {pol.reserve_floor_pct:.0f}% reserve + "
              f"{follow.SOC_MARGIN_PCT:.0f}% margin + the next peak window's forecast "
              f"need, ceiling {args.follow_max_writes} writes/day", flush=True)
    # The reserve is refreshed on the SLOW tick and held for the fast ones. Fitting a
    # ForecastModel is minutes of profile work on a small single-board computer; doing it every 15 s would
    # turn a 15 s control loop into a 15 s load generator. A day-ahead forecast does not
    # move on a 15 s timescale anyway.
    rs = ReserveState()

    # Slot ids survive a restart from here on. Anything the previous process was holding
    # is withdrawn now, before the first decision: this process has no state for it, so
    # the only safe thing to do with it is delete it. Live modules only -- a shadow run
    # holds no real ids and may not write.
    _slot_state["dir"] = os.path.dirname(os.path.abspath(args.db))
    for actor_, live_, name_, table_, ensure_ in (
            (pp, args.prepos == "live", "PREPOS", "prepos_log", _db.ensure_prepos_log),
            (fw, args.follow == "live", "FOLLOW", "follow_log", _db.ensure_follow_log)):
        if actor_ is None or not live_:
            continue
        try:
            if adopt_persisted_slots(actor_, name_):
                withdraw_orphans(con, actor_, client, True, name_, table_, ensure_)
        except Exception as e:
            print(f"[{name_}] startup slot clean-up failed: {type(e).__name__}: {e}",
                  flush=True)
    # What the top-up sizes itself to. None until a real forecast exists, and again if the
    # last one is more than PEAK_NEED_MAX_AGE_S old: no forecast, no grid charge.
    # (kept in `rs`: rs.peak_need, rs.peak_need_ts)

    state = load_state(args.state)
    write_start_heartbeat(time.time())
    fails = 0
    last_eval_day = None
    last_full = 0.0
    # The 60 s floor that used to sit on the sleep now sits on the STRATEGY cadence,
    # which is where it was always aimed: it exists so a misconfigured (or crash-looping)
    # controller cannot poll the unit every few seconds and out-bind UDP 11018 from under
    # the logger, as a crash-looping controller once did hundreds of times. The fast sub-tick underneath
    # is a DB reader and adds no device traffic, so it is not subject to it.
    full_every = max(60, args.interval)
    while True:
        # A tick must never take the process down. A missed UDP reply is routine on a
        # wireless link, and `Restart=always` turns each exit into a fresh start that polls
        # immediately -- so on one installation a crashing controller restarted hundreds
        # of times and effectively polled every ~32 s instead of every 300 s, out-binding UDP
        # 11018 from under the logger and destroying the very samples this controller
        # exists to learn from. Survive, log, and carry on (same shape as the ecobee
        # collector's poll loop and solar_follower.logger.battery.log_once).
        try:
            # Backtest completed days -> strategy_eval, ONCE per calendar day, on a
            # BACKGROUND thread. Re-scoring every 300 s tick was already wasteful; with
            # the LP run as a receding-horizon controller (a solve per 15-min bucket, and
            # a second set for the forecast-driven variant) a 21-day block is tens of
            # minutes of CPU on a small single-board computer -- and run inline that is tens of minutes in
            # which nothing polls the battery or decides anything. Scoring is evidence
            # gathering; control is the job. Never let the former stall the latter.
            today = _dt.date.today()
            if today != last_eval_day:
                start_eval_thread(args.db, tariff, pol, calib)
                last_eval_day = today
            # The strategy decision keeps its own (slow) cadence; the loop underneath it
            # now runs faster so pre-positioning can see a compressor start promptly. A
            # sub-tick reads the DB only, so the extra speed costs no device traffic.
            if time.time() - last_full >= full_every or args.once:
                if time.time() - rs.peak_need_ts > PEAK_NEED_MAX_AGE_S:
                    rs.peak_need = None
                state = tick(con, tariff, pol, state, client, args.live, args.strategy,
                             args.mode_guard, peak_need_kwh=rs.peak_need)
                save_state(args.state, state)
                last_full = time.time()
                write_heartbeat(last_full, "tick")
                if pp is not None:
                    # Heartbeat, once per strategy tick. The sub-tick is silent unless it
                    # writes, which makes "no compressor ran" and "the fast loop has
                    # stalled" identical in the log -- and on a quiet evening the second
                    # could hide for days. The sub-tick COUNT is the part that matters:
                    # it should be ~interval/prepos-interval while fast, 1 while slow.
                    print(f"   [{'PREPOS' if args.prepos == 'live' else 'SHADOW:PREPOS'}"
                          f":hb] {pp.status(_dt.datetime.now())}", flush=True)
                if fw is not None:
                    # Refresh the energy gate, then heartbeat. Same reason as prepos's:
                    # this path is silent unless it writes, and overnight -- which is
                    # exactly when it works -- is when nobody is watching the log.
                    refresh_reserve(con, tariff, rs)
                    print(f"   [{'FOLLOW' if args.follow == 'live' else 'SHADOW:FOLLOW'}"
                          f":hb] {fw.status(_dt.datetime.now())} | {rs.why}",
                          flush=True)
            fails = 0
        except Exception as e:
            fails += 1
            print(f"[tick error #{fails}] {type(e).__name__}: {e}", flush=True)
            # Retry in 60 s, not on the next 15 s sub-tick: a failing tick otherwise
            # polls the unit every sub-tick, the storm the 60 s floor above exists to stop.
            last_full = time.time() - full_every + 60
            if args.once:
                raise
        try:                    # every sub-tick: a power cut must not wait for a slow tick
            limiter_tick(con, client, pol, args.live)
        except Exception as e:
            print(f"[limiter error] {type(e).__name__}: {e}", flush=True)
        if pp is not None:
            try:
                prepos_tick(con, pp, client, args.prepos == "live",
                            floor_pct=live_floor_pct(pol), hold=_follow_hold)
            except Exception as e:
                # Never let the fast path take down the slow one: the strategy decision
                # is the load-bearing job, pre-positioning is the refinement.
                print(f"[prepos error] {type(e).__name__}: {e}", flush=True)
        if fw is not None:
            # AFTER prepos, never before: prepos has priority on the slot, and running it
            # first means `pp.busy` reflects this sub-tick's decision rather than the
            # last one's -- so a compressor start and a follower resize in the same
            # sub-tick cannot both write.
            try:
                # The first pass after a peak window ends recomputes the reserve now
                # rather than at the next 300 s refresh (see refresh_reserve_at_peak_end).
                refresh_reserve_at_peak_end(con, tariff, rs)
            except Exception as e:
                print(f"[follow reserve] {type(e).__name__}: {e}", flush=True)
            try:
                follow_tick(con, fw, pp, client, args.follow == "live", rs.kwh,
                            reserve_ts=rs.ts, floor_pct=live_floor_pct(pol),
                            shadow=shadow)
            except Exception as e:
                print(f"[follow error] {type(e).__name__}: {e}", flush=True)
        if args.once:
            return
        # Run fast whenever the pre-positioner could actually act -- the peak window, or
        # daylight with a pack above the off-peak floor. Gating this on the clock alone
        # left the off-peak rule looking at one sample of a 3-13 minute cycle.
        nap = full_every
        if pp is not None or fw is not None:
            try:
                row = _db.latest(con, "samples")
                soc = float(row["soc_pct"]) if row is not None else 0.0
                now_ = _dt.datetime.now()
                fast = (pp is not None and pp.wants_fast_cadence(now_, soc)) or \
                       (fw is not None and fw.wants_fast_cadence(now_))
                if fast:
                    nap = min(nap, max(5, args.prepos_interval))
                if fw is not None:
                    # Do not sleep through the end of a peak window: the first pass after
                    # it refreshes the reserve (refresh_reserve_at_peak_end).
                    left = seconds_until_peak_ends(tariff, now_, int(nap))
                    if left is not None:
                        nap = min(nap, left + 1)
            except Exception as e:
                print(f"[prepos cadence] {type(e).__name__}: {e}", flush=True)
        time.sleep(max(5, nap))


if __name__ == "__main__":
    main()
