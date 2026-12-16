#!/usr/bin/env python3
"""
Read-only watchdog for two silent failures that raise a bill. Never writes to the unit.

WHY. On one installation the unit was left in Excess Solar To Grid mode without anyone
choosing it, and the electricity bill rose for two months before anyone noticed. In that
mode a FULL pack idles the array: PV ran at 0-170 W under 800-870 W/m2 of sun while the
grid carried 1.5-4.9 kW of house load. Nothing noticed because the controller only
shadow-logged the mode it would want.

Checks, each deduplicated so a persisting fault pages once per ALERT_REPEAT_S:

  mode   the newest config snapshot is not SELF_SUFFICIENCY. Nothing on our side sets
         any other mode (the guard only ever writes that one), so any other value means
         something else changed it: the app, the vendor cloud, a firmware update.
         The logger snapshots hourly; the controller adds a row whenever its 5-minute
         read shows a different mode (modeguard.note_read), so this is at most one tick
         stale. Quiet when an acked guard write followed the snapshot (mode_reassert
         covers it) or a scheduled mode test has paused the guard.
  mode_reassert / mode_fight   the controller's mode guard (modeguard.py) found the
         unit out of Self Sufficiency and switched it back / hit its daily cap.
  idle   the array is idle at full charge under strong sun while the grid carries the
         house, sustained. This is the harm itself, so it fires whatever caused it,
         including a mode this code has never seen.

Run every 10 minutes by pomcube-watchdog.timer. `--scan-days N` replays the detector
over history and prints episodes per day, sending nothing.
"""
from __future__ import annotations
import argparse, bisect, datetime as _dt, json, os, sys, time

from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.common.notify import load_notify_config, send_ntfy
from solar_follower.adaptive import modes, modeguard

# Idle-array signature. An example case: PV a few watts, load over 1 kW, grid carrying nearly all of it, SoC 100%. Self Sufficiency at full charge curtails PV DOWN TO the load
# (grid ~0), so the grid-carries-the-house test is what separates the two.
IDLE_SOC_PCT = 95.0           # NOT modes.FULL_SOC_PCT: once idle the array STAYS idle while
                              # the grid carries the house and the pack drains (measured:
                              # PV 5 W for hours while SoC fell from 100% to 97%)
IDLE_MIN_SUN_WM2 = 400.0      # clearly sunny; the measured idle middays ran 800-870
IDLE_MAX_PV_W = 150.0
IDLE_MIN_LOAD_W = 200.0       # the house idles at 350-470 W between compressor cycles;
                              # at 500 those minutes split one idle stretch into many
IDLE_GRID_SHARE = 0.7         # grid carries at least this share of the load
IDLE_MIN_MINUTES = 20.0       # sustained, not a compressor start or a write blip
SAMPLE_GAP_S = 300            # a longer gap in the samples ends an episode
WEATHER_MAX_AGE_S = 1800      # weather polls every 15 min

ALERT_REPEAT_S = 6 * 3600
IDLE_RECENT_S = 1800          # page only for an episode still live in the last 30 min
DEFAULT_STATE = os.path.join(os.path.dirname(_db.DEFAULT_DB), "watchdog_alerts.json")


# The mode alarm and the force-charge alarm read Pomcube fields. main() turns both off when
# another driver is selected, because that device's settings carry no such fields.
MODE_CHECK = {"on": True}


def latest_mode(con) -> tuple[str, dict | None, float | None]:
    """(mode name, config dict, snapshot ts) from the newest config snapshot."""
    if not _db.has_table(con, "config_snap"):
        return "UNKNOWN", None, None
    row = con.execute("SELECT ts, json FROM config_snap WHERE kind='config' "
                      "ORDER BY ts DESC LIMIT 1").fetchone()
    if row is None:
        return "UNKNOWN", None, None
    try:
        cfg = json.loads(row[1])
    except (TypeError, ValueError):
        return "UNKNOWN", None, row[0]
    return modes.mode_name(cfg), cfg, row[0]


def mode_since(con, name: str) -> float | None:
    """ts of the first snapshot of the current unbroken run in mode `name`."""
    since = None
    for ts, js in con.execute("SELECT ts, json FROM config_snap WHERE kind='config' "
                              "ORDER BY ts DESC"):
        try:
            if modes.mode_name(json.loads(js)) != name:
                break
        except (TypeError, ValueError):
            break
        since = ts
    return since


def _undone_since(con, ts: float) -> bool:
    """An acked guard write followed this snapshot: mode_reassert already says so."""
    if not _db.has_table(con, "mode_guard_log"):
        return False
    return con.execute("SELECT 1 FROM mode_guard_log WHERE live=1 AND ok=1 AND ts>=? LIMIT 1",
                       (int(ts),)).fetchone() is not None


def _weather(con, start: float, end: float) -> tuple[list, list]:
    if not _db.has_table(con, "weather"):
        return [], []
    rows = con.execute("SELECT ts, shortwave_wm2 FROM weather WHERE ok=1 AND ts>=? AND ts<? "
                       "AND shortwave_wm2 IS NOT NULL ORDER BY ts",
                       (start - WEATHER_MAX_AGE_S, end)).fetchall()
    return [r[0] for r in rows], [r[1] for r in rows]


def _sun_at(wts: list, wval: list, ts: float) -> float | None:
    i = bisect.bisect_right(wts, ts) - 1
    if i < 0 or ts - wts[i] > WEATHER_MAX_AGE_S:
        return None
    return wval[i]


def _is_idle(soc, pv, load, grid, sun) -> bool:
    if None in (soc, pv, load, grid, sun):
        return False
    return (soc >= IDLE_SOC_PCT and sun >= IDLE_MIN_SUN_WM2 and pv < IDLE_MAX_PV_W
            and load >= IDLE_MIN_LOAD_W and grid >= IDLE_GRID_SHARE * load)


def idle_episodes(con, start: float, end: float) -> list[dict]:
    """Sustained idle-array-at-full episodes in [start, end), oldest first.

    Each: {start, end, minutes, grid_kwh, mean_pv_w, mean_load_w, mean_sun_wm2}."""
    wts, wval = _weather(con, start, end)
    rows = con.execute("SELECT ts, soc_pct, solar_w, load_w, grid_w FROM samples "
                       "WHERE ok=1 AND ts>=? AND ts<? ORDER BY ts", (start, end)).fetchall()
    out, cur, prev_ts = [], None, None

    def close():
        if cur and cur["minutes"] >= IDLE_MIN_MINUTES:
            n = cur.pop("n")
            for k in ("mean_pv_w", "mean_load_w", "mean_sun_wm2"):
                cur[k] = cur[k] / n
            out.append(cur)

    for ts, soc, pv, load, grid in rows:
        sun = _sun_at(wts, wval, ts)
        hit = _is_idle(soc, pv, load, grid, sun)
        if cur and (not hit or ts - prev_ts > SAMPLE_GAP_S):
            close(); cur = None
        if hit:
            if cur is None:
                cur = {"start": ts, "end": ts, "minutes": 0.0, "grid_kwh": 0.0, "n": 0,
                       "mean_pv_w": 0.0, "mean_load_w": 0.0, "mean_sun_wm2": 0.0}
            else:
                dt_h = (ts - cur["end"]) / 3600
                cur["grid_kwh"] += grid * dt_h / 1000
                cur["end"] = ts
                cur["minutes"] = (ts - cur["start"]) / 60
            cur["n"] += 1
            cur["mean_pv_w"] += pv; cur["mean_load_w"] += load; cur["mean_sun_wm2"] += sun
        prev_ts = ts
    close()
    return out


def _hm(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


# A pack charging FROM THE GRID inside the peak window is never intended: the pre-peak
# top-up ends before the window and the peak config turns force-charge off. If the
# controller died mid top-up the unit keeps charging on its own, and nothing else here
# would say so. Watts are deliberately coarse -- the charge runs at ~6 kW.
PEAK_HOURS = (17, 20)            # the default peak window; set it to match your plan
PEAK_CHARGE_WINDOW_S = 10 * 60
PEAK_CHARGE_MIN_ROWS = 4
PEAK_CHARGE_W = 1000.0
STALE_SAMPLES_S = 15 * 60        # the logger polls every 15-60 s
# The controller stamps this file after every strategy tick (300 s). Nothing else would
# say that it has hung or cannot start -- and a controller that dies during a pre-peak
# top-up leaves the unit grid-charging with nobody to stop it. (Measured on one installation: the
# unit charges whenever SoC is under ForceGridCHG_SOC, whatever ACDCForceCHGEN says.)
HEARTBEAT_PATH = os.path.join(os.path.dirname(_db.DEFAULT_DB), "controller_heartbeat.json")
STALE_CONTROLLER_S = 20 * 60
FORCE_CHG_REST_MAX = 300         # 0.1 % units: any ForceGridCHG_SOC above 30 % is a charge target


def controller_age_s(now: float, path: str | None = None) -> float | None:
    """Seconds since the controller's last completed tick; None when there is no
    heartbeat file (a deployment from before it existed) or it cannot be read."""
    path = HEARTBEAT_PATH if path is None else path
    try:
        with open(path) as f:
            ts = float(json.load(f)["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return now - ts


def stamp_heartbeat(mode: str, now: float | None = None, path: str | None = None) -> bool:
    """Reset the controller-liveness clock. For whoever has just (re)started the controller
    on purpose: the 20 minutes then count from the start, not from the last tick before a
    deliberate stop. Without it every experiment run that stops the controller on purpose ended in a false
    `controller_stale` page, because the watchdog ran seconds after a long hold and before
    the first tick."""
    path = HEARTBEAT_PATH if path is None else path
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": time.time() if now is None else now, "mode": mode}, f)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def force_charge_in_peak(con, now: float) -> dict | None:
    """The newest config snapshot, if it was taken inside the peak window and shows a
    force-charge target still set. The logger snapshots hourly, so this can lag an hour."""
    if not (PEAK_HOURS[0] <= _dt.datetime.fromtimestamp(now).hour < PEAK_HOURS[1]):
        return None
    row = con.execute("SELECT ts, json FROM config_snap WHERE kind='config' AND ts<=? "
                      "ORDER BY ts DESC LIMIT 1", (now,)).fetchone()
    if not row:
        return None
    if not (PEAK_HOURS[0] <= _dt.datetime.fromtimestamp(row[0]).hour < PEAK_HOURS[1]) \
            or now - row[0] > 2 * 3600:
        return None
    try:
        cfg = json.loads(row[1])
        thr = float(cfg.get("ForceGridCHG_SOC"))
    except (ValueError, TypeError, AttributeError):
        return None
    if thr > FORCE_CHG_REST_MAX:
        return {"ts": row[0], "threshold_pct": thr / 10.0, "en": cfg.get("ACDCForceCHGEN")}
    return None


def peak_grid_charge(con, now: float) -> dict | None:
    """{batt_w, grid_w, soc, n} if the pack has been grid-charging through the last
    PEAK_CHARGE_WINDOW_S of a peak window, else None. batt_w is + discharge."""
    lo = now - PEAK_CHARGE_WINDOW_S
    if not all(PEAK_HOURS[0] <= _dt.datetime.fromtimestamp(t).hour < PEAK_HOURS[1]
               for t in (lo, now)):
        return None
    rows = con.execute("SELECT batt_w, grid_w, soc_pct FROM samples WHERE ok=1 AND ts>=? "
                       "AND ts<=? AND batt_w IS NOT NULL AND grid_w IS NOT NULL ORDER BY ts",
                       (lo, now)).fetchall()
    if len(rows) < PEAK_CHARGE_MIN_ROWS:
        return None
    batt = sorted(r[0] for r in rows)[len(rows) // 2]
    grid = sorted(r[1] for r in rows)[len(rows) // 2]
    if batt <= -PEAK_CHARGE_W and grid >= PEAK_CHARGE_W:
        return {"batt_w": batt, "grid_w": grid, "soc": rows[-1][2], "n": len(rows)}
    return None


def check(con, now: float | None = None,
          heartbeat_path: str | None = None) -> list[tuple[str, str]]:
    """Faults present right now, as (alert name, message). Pure: no sending, no state.
    heartbeat_path None = HEARTBEAT_PATH as it is NOW (so a test can point the module
    somewhere else; a default bound at import made the suite read the real file)."""
    now = time.time() if now is None else now
    heartbeat_path = HEARTBEAT_PATH if heartbeat_path is None else heartbeat_path
    alerts = []
    age = controller_age_s(now, heartbeat_path)
    if age is not None and age > STALE_CONTROLLER_S:
        alerts.append(("controller_stale", (
            f"solar-follower-adaptive has not completed a tick in the {age / 60:.0f} min since its "
            f"last tick or (re)start. Nothing is "
            f"managing the battery: peak config, mode guard and the end of any grid top-up "
            f"all depend on it. Check `systemctl status solar-follower-adaptive`.")))
    fc = force_charge_in_peak(con, now) if MODE_CHECK["on"] else None
    if fc:
        alerts.append(("force_charge_in_peak", (
            f"At {_hm(fc['ts'])}, inside the peak window, the unit's config still had a "
            f"force-charge target of {fc['threshold_pct']:.0f}% (ACDCForceCHGEN="
            f"{fc['en']}). It will buy peak-price energy whenever the pack is below that. "
            f"A manual FILL does this on purpose; otherwise the controller failed to end a "
            f"top-up.")))
    newest = con.execute("SELECT MAX(ts) FROM samples WHERE ok=1 AND ts<=?", (now,)).fetchone()[0]
    if newest is not None and now - newest > STALE_SAMPLES_S:
        alerts.append(("logger_stale", (
            f"No good battery sample since {_hm(newest)} ({(now - newest) / 60:.0f} min). The "
            f"logger is down or the unit is not answering; every other check here is "
            f"reading old data until that is fixed.")))
    pc = peak_grid_charge(con, now)
    if pc:
        alerts.append(("peak_grid_charge", (
            f"The pack is charging FROM THE GRID inside the peak window: battery "
            f"{-pc['batt_w']:.0f} W in, grid {pc['grid_w']:.0f} W, SoC {pc['soc']:.0f}% "
            f"(median of {pc['n']} samples over {PEAK_CHARGE_WINDOW_S // 60} min). Unless "
            f"this is a manual FILL or the unit's own low-charge rescue (below "
            f"~10%), check that solar-follower-adaptive is running: the unit may still hold a "
            f"top-up's force-charge settings.")))
    name, cfg, ts = latest_mode(con)
    if (MODE_CHECK["on"] and cfg is not None and name != "SELF_SUFFICIENCY"
            and not modeguard.paused(now)
            and not _undone_since(con, ts)):
        since = mode_since(con, name)
        fields = ", ".join(f"{k}={cfg.get(k)}" for k in modes.SELF_SUFFICIENCY)
        alerts.append(("mode", (
            f"Pomcube is in {name} ({fields}), since at least {_hm(since or ts)}. The mode guard "
            f"never sets that mode, so unless this is a deliberate test, the app, the vendor "
            f"cloud or a firmware update changed it. In Excess Solar To Grid a full pack idles the array and the grid "
            f"carries the house -- an expensive pattern. Set Self "
            f"Sufficiency in the app.")))
    if _db.has_table(con, "mode_guard_log"):
        for gts, frm, ok in con.execute("SELECT ts, from_mode, ok FROM mode_guard_log "
                                        "WHERE live=1 AND ts>=? ORDER BY ts",
                                        (int(now - IDLE_RECENT_S),)):
            alerts.append(("mode_reassert", (
                f"At {_hm(gts)} the unit read back {frm} and the controller switched it back "
                f"to Self Sufficiency ({'acked' if ok else 'NOT acked -- next tick retries'}). "
                f"Nothing on our side sets {frm}: the app, the vendor cloud or a firmware "
                f"update changed it.")))
        n = modeguard.attempts_last_24h(con, now)
        if n >= modeguard.MAX_PER_DAY:
            alerts.append(("mode_fight", (
                f"The mode guard has re-asserted Self Sufficiency {n} times in 24 h and has "
                f"STOPPED: something keeps changing the mode back. Check the app / vendor "
                f"cloud; the unit is left as it is until the count ages out.")))
    for ep in idle_episodes(con, now - 6 * 3600, now + 1):
        if now - ep["end"] <= IDLE_RECENT_S:
            alerts.append(("idle", (
                f"Array idle at full charge: {_hm(ep['start'])}-{_hm(ep['end'])[6:]} "
                f"({ep['minutes']:.0f} min), PV {ep['mean_pv_w']:.0f} W under "
                f"{ep['mean_sun_wm2']:.0f} W/m2 of sun while the grid carried "
                f"{ep['grid_kwh']:.1f} kWh of a {ep['mean_load_w']:.0f} W house. Mode now: {name}.")))
    return alerts


def digest_section(con, now: float | None = None) -> list[str]:
    """Daily-digest lines: current mode, and idle-array episodes over the last 24 h."""
    now = time.time() if now is None else now
    lines = ["", "== Operating mode + idle-array watch =="]
    try:
        name, cfg, ts = latest_mode(con)
        if ts is None:
            lines.append("  mode: no config snapshot yet")
        else:
            age_h = (now - ts) / 3600
            flag = "" if name == "SELF_SUFFICIENCY" else "  -> NOT SELF SUFFICIENCY: check the app"
            lines.append(f"  mode: {name} (snapshot {age_h:.1f} h old){flag}")
        n = modeguard.attempts_last_24h(con, now)
        lines.append(f"  mode guard re-asserts, last 24 h: {n}"
                     + (f"  -> CAP HIT ({modeguard.MAX_PER_DAY}), guard stopped"
                        if n >= modeguard.MAX_PER_DAY
                        else "  -> something changed the mode" if n else ""))
        eps = idle_episodes(con, now - 86400, now + 1)
        if not eps:
            lines.append("  idle array at full charge, last 24 h: none")
        else:
            kwh = sum(e["grid_kwh"] for e in eps)
            lines.append(f"  -> IDLE ARRAY AT FULL CHARGE, last 24 h: {len(eps)} episode(s), "
                         f"{sum(e['minutes'] for e in eps):.0f} min, {kwh:.1f} kWh from the grid")
            for e in eps:
                lines.append(f"     {_hm(e['start'])}-{_hm(e['end'])[6:]} PV {e['mean_pv_w']:.0f} W, "
                             f"load {e['mean_load_w']:.0f} W, sun {e['mean_sun_wm2']:.0f} W/m2")
    except Exception as e:                  # a digest section must never sink the digest
        lines.append(f"  could not check: {type(e).__name__}: {e}")
    return lines


# ---- alert dedupe --------------------------------------------------------------------
# State is {alert key: time last paged}. A key lives exactly as long as its alert does.

# Alerts that are one-off EVENTS rather than a condition that persists: each event gets
# its own key (its message names the event's time), so a second re-assert an hour after
# the first is paged instead of being swallowed as "mode_reassert, already paged".
EVENT_ALERTS = ("mode_reassert",)


def _key(name: str, msg: str) -> str:
    """Dedupe key for an alert: its name, plus the message for a one-off event."""
    return f"{name}|{msg}" if name in EVENT_ALERTS else name


def _load_state(state_path: str) -> dict:
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(state: dict, state_path: str) -> None:
    tmp = state_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, state_path)


def _due(name: str, state_path: str, now: float | None = None) -> bool:
    """Page for this key? Yes if it has never paged, if its repeat interval has passed,
    or if its stamp is in the FUTURE. A Raspberry Pi has no real-time clock: a stamp written while the clock
    ran ahead (before NTP corrected it) otherwise suppressed the alert until real time
    caught up with it, however long that took."""
    now = time.time() if now is None else now
    last = _load_state(state_path).get(name)
    if not isinstance(last, (int, float)):
        return True
    return last > now or now - last >= ALERT_REPEAT_S


def _record(name: str, state_path: str, now: float | None = None) -> None:
    state = _load_state(state_path)
    state[name] = time.time() if now is None else now
    _save_state(state, state_path)


def _clear_absent(active: set, state_path: str) -> None:
    """Forget every key whose alert is not present this run.

    A stamp used to outlive its alert, so a fault that cleared and came back within
    ALERT_REPEAT_S -- a new episode -- was silently treated as the old one still being
    repeated. Now a fault that goes away takes its stamp with it."""
    state = _load_state(state_path)
    kept = {k: v for k, v in state.items() if k in active}
    if kept != state:
        _save_state(kept, state_path)


def scan(con, days: int) -> None:
    today = _dt.date.today()
    for i in range(days, -1, -1):
        d = today - _dt.timedelta(days=i)
        t0 = time.mktime(d.timetuple()); t1 = t0 + 86400
        eps = idle_episodes(con, t0, t1)
        if eps:
            print(f"{d}  {len(eps)} episode(s)  {sum(e['minutes'] for e in eps):4.0f} min  "
                  f"{sum(e['grid_kwh'] for e in eps):5.1f} kWh grid   "
                  + "  ".join(f"{_hm(e['start'])[6:]}-{_hm(e['end'])[6:]}" for e in eps))
        else:
            print(f"{d}  -")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--notify-config", default=os.path.join(repo_root(), "config", "notify.json"))
    ap.add_argument("--state", default=DEFAULT_STATE, help="alert dedup state (JSON)")
    ap.add_argument("--print-only", action="store_true", help="report faults, send nothing")
    ap.add_argument("--scan-days", type=int, help="replay the idle detector over history")
    ap.add_argument("--driver", default=None,
                    help="the device driver (default: SOLAR_FOLLOWER_DRIVER, else pomcube); "
                         "the mode and force-charge alarms run only for pomcube")
    ap.add_argument("--allow-simulated", action="store_true",
                    help="allow a simulated driver such as 'fake' (for trying things out)")
    args = ap.parse_args()
    from solar_follower import drivers as _drivers
    from solar_follower.common.env import load_env
    _name = _drivers.selected_name(load_env(), args.driver)
    _drivers.check_simulated(_name, args.allow_simulated, "the watchdog")
    MODE_CHECK["on"] = _name == "pomcube"

    con = _db.connect(args.db)
    if args.scan_days is not None:
        scan(con, args.scan_days)
        return
    alerts = check(con)
    if not args.print_only:
        # before the early return: a run with no faults is what ends every episode
        _clear_absent({_key(name, msg) for name, msg in alerts}, args.state)
    if not alerts:
        print("[watchdog] ok")
        return
    cfg = None if args.print_only else load_notify_config(args.notify_config)
    for name, msg in alerts:
        print(f"[watchdog] {name}: {msg}")
        if args.print_only:
            continue
        key = _key(name, msg)
        if not _due(key, args.state):
            print(f"[watchdog] {name}: already paged within {ALERT_REPEAT_S // 3600} h")
            continue
        if not cfg or not cfg.get("ntfy_topic"):
            print("[watchdog] no ntfy_topic configured -- not sending")
            continue
        if send_ntfy(cfg["ntfy_topic"], msg, title=f"Pomcube ALERT: {name}", priority=4,
                     server=cfg.get("ntfy_server", "https://ntfy.sh")):
            _record(key, args.state)
            print(f"[watchdog] {name}: paged")
        else:
            print(f"[watchdog] {name}: ntfy send FAILED (will retry next run)")


if __name__ == "__main__":
    main()
