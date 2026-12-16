#!/usr/bin/env python3
"""Judge one day of the shadow load follower (`--follow-burst shadow`) against the live one.

    python3 tools/follow_shadow_judge.py                  # yesterday, local time
    python3 tools/follow_shadow_judge.py --date 2026-01-15

WHAT IT DOES. The controller, when started with `--follow-burst shadow`, runs a second load
follower with the burst options on beside the live follower. That copy never sends anything
to the unit. It writes what it would have sent to the table `follow_shadow_log`, and the
live follower's real writes are in `follow_log`. For every logged sample inside the judged
windows this tool forms the grid reading the house would have had if the shadow's slot had
been in force in place of the live follower's slot:

    shadow grid = logged grid + live slot - shadow slot

The logged grid already contains the live follower's slot, so that slot is added back and
the shadow's slot is taken off. Both slots are looked up 15 s before the sample, because
the unit re-reads its schedule about every 15 s (the same lag the design replay used).

The windows looked at are the off-peak night session that starts at 20:00 on the date and
ends at 08:00 the next morning, and the daytime window from 08:00 to 17:00 on the date.

ONLY SAMPLES WITH NO SUN ARE JUDGED. With the array producing, part of a slot is solar
energy and not a reduction of the grid reading, so "logged grid + live slot - shadow slot"
is wrong. Every dollar figure and the overshoot check therefore use only samples whose
solar_w is below follow.DAYLIGHT_PV_W (50 W). A sample with no solar reading is left out
too and counted. The daytime writes of both followers and the number of samples left out
are printed separately as "not judged (daylight)". Samples that fall inside a live EXPORT
slot are also left out, because the shadow has no export branch.

The value model is the one in tools/follow_replay.py. Avoided import is priced at the
import price including tax. Export caused by a slot is charged at that price less the
export credit, because an exported kilowatt-hour is sold instead of being kept and used.
Prices come from config/rateplan.json through the existing loader.

THE CRITERIA (design section 7, points 1 to 4; point 5, agreement with a replay of the same
day, is not implemented here). A day passes when all of these hold.
  1. The shadow's net dollars are at least the live follower's, less a tolerance of $0.02.
  2. The kilowatt-hours exported because of the shadow's slot are at most the live
     follower's plus 0.10 kWh.
  3. The shadow made at most 120 writes in the night session and at most 200 in the
     calendar day, and no two creates or modifies were closer than 30 s. (A delete is
     allowed soon after a modify; the unit rate-limits deletes separately.)
  4. The shadow's slot is zero at every heartbeat where the live gate was standing down,
     and is never above the house load by more than 25% at any judged sample.

Heartbeat rows (kind 'hb') carry the first 80 characters of the live follower's reason, and
the gate check reads that text, so a live stand-down for some other reason is not a gate
stand-down. This tool opens the database read-only and changes nothing.
"""
from __future__ import annotations
import argparse, bisect, datetime as _dt, os, sqlite3, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from solar_follower.common import db as _db
from solar_follower.common.rateplan import load_tariff
from solar_follower.adaptive import follow

SLOT_LAG_S = 15                 # a write shows in the grid about one logger sample later
MAX_GAP_S = 180                 # a gap longer than this is a logger outage, not an interval
TOLERANCE_USD = 0.02            # design section 7 point 1
EXPORT_TOLERANCE_KWH = 0.10     # design section 7 point 2
NIGHT_WRITE_LIMIT = 120         # design section 7 point 3, night session
DAY_WRITE_LIMIT = 200           # design section 7 point 3, whole day
DEVICE_GAP_S = 30               # design section 7 point 3
OVERSHOOT_FRAC = 0.25           # design section 7 point 4


def _repo(*parts):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", *parts)


def connect_readonly(path: str) -> sqlite3.Connection:
    """The file is opened with mode=ro, and the path is percent-encoded so that a '?' or
    '#' in it cannot change the URI's options."""
    from urllib.parse import quote
    con = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def windows_for(day: _dt.date):
    """[(label, start_ts, end_ts)] for the judged windows of `day`."""
    def ts(d, h):
        return int(_dt.datetime.combine(d, _dt.time(h, 0)).timestamp())
    nxt = day + _dt.timedelta(days=1)
    return [("day 08:00-17:00", ts(day, 8), ts(day, 17)),
            ("night 20:00-08:00", ts(day, 20), ts(nxt, 8))]


def timeline(rows, slot_max_s=follow.SLOT_MAX_S):
    """Step function of slot watts from write rows [(ts, kind, watts, export)], oldest
    first. Returns [(start, end, watts, export)]. A slot that is not rewritten ends at its
    own last write plus its run length (900 s for a house slot, the export lengths for an
    export write), the way the follower itself writes `end`."""
    segs, cur = [], None            # cur = [start, watts, last_write, export, run_s]

    def run_for(export, reason_probe):
        if not export:
            return slot_max_s
        return follow.EXPORT_PROBE_SLOT_S if reason_probe else follow.EXPORT_SLOT_S

    for r in rows:
        t, kind, w, export, probe = r
        if cur is not None and t > cur[2] + cur[4]:
            segs.append((cur[0], cur[2] + cur[4], cur[1], cur[3]))
            cur = None
        if kind in ("create", "modify"):
            if cur is not None:
                segs.append((cur[0], t, cur[1], cur[3]))
            cur = [t, w or 0, t, export, run_for(export, probe)]
        elif kind == "delete":
            if cur is not None:
                segs.append((cur[0], t, cur[1], cur[3]))
                cur = None
    if cur is not None:
        segs.append((cur[0], cur[2] + cur[4], cur[1], cur[3]))
    return segs


def slot_at(segs, starts, t):
    """(watts, export) of the slot in force at t, (0, False) when none."""
    i = bisect.bisect_right(starts, t) - 1
    if i >= 0 and segs[i][0] <= t < segs[i][1]:
        return segs[i][2], segs[i][3]
    return 0, False


def load_timelines(con, lo, hi):
    live_rows = con.execute(
        "SELECT ts, kind, watts, reason FROM follow_log WHERE live=1 AND ok=1 "
        "AND ts>=? AND ts<? ORDER BY ts", (lo - 3600, hi)).fetchall()
    live = timeline([(r["ts"], r["kind"], r["watts"],
                      str(r["reason"] or "").startswith("export slot"),
                      "probe" in str(r["reason"] or "")) for r in live_rows])
    sh_rows = con.execute(
        "SELECT ts, kind, watts FROM follow_shadow_log WHERE kind IN ('create','modify','delete') "
        "AND ts>=? AND ts<? ORDER BY ts, id", (lo - 3600, hi)).fetchall()
    shadow = timeline([(r["ts"], r["kind"], r["watts"], False, False) for r in sh_rows])
    return live, shadow


def judge(con, day: _dt.date, tariff):
    """Returns (report_lines, results) where results maps criterion -> (passed, text)."""
    wins = windows_for(day)
    lo, hi = min(w[1] for w in wins), max(w[2] for w in wins)
    live, shadow = load_timelines(con, lo, hi)
    lstarts, sstarts = [s[0] for s in live], [s[0] for s in shadow]
    tot = {k: {"avoided": 0.0, "caused": 0.0, "saved": 0.0, "lost": 0.0}
           for k in ("live", "shadow")}
    overshoot, max_ratio, n_samples, n_export_skipped = [], 0.0, 0, 0
    n_daylight = n_no_solar = 0
    for label, a, b in wins:
        rows = con.execute(
            "SELECT ts, grid_w, load_w, solar_w FROM samples WHERE ok=1 AND ts>=? AND ts<? "
            "AND grid_w IS NOT NULL AND load_w IS NOT NULL ORDER BY ts", (a, b)).fetchall()
        for i, r in enumerate(rows):
            ts = r["ts"]
            nxt = rows[i + 1]["ts"] if i + 1 < len(rows) else ts + 15
            dt_h = min(nxt - ts, MAX_GAP_S) / 3600.0 / 1000.0
            lw, lexp = slot_at(live, lstarts, ts - SLOT_LAG_S)
            sw, _ = slot_at(shadow, sstarts, ts - SLOT_LAG_S)
            if lexp:
                n_export_skipped += 1
                continue
            if r["solar_w"] is None:
                n_no_solar += 1
                continue
            if r["solar_w"] >= follow.DAYLIGHT_PV_W:
                n_daylight += 1
                continue
            n_samples += 1
            g_live = r["grid_w"]
            g0 = g_live + lw
            g_sh = g_live + lw - sw
            when = _dt.datetime.fromtimestamp(ts)
            price = tariff.import_price(when) * (1 + tariff.tax_frac)
            credit = tariff.export_price(when)
            for name, g in (("live", g_live), ("shadow", g_sh)):
                av = (max(0.0, g0) - max(0.0, g)) * dt_h
                ca = (max(0.0, -g) - max(0.0, -g0)) * dt_h
                t = tot[name]
                t["avoided"] += av
                t["caused"] += ca
                t["saved"] += av * price
                t["lost"] += ca * max(0.0, price - credit)
            if sw > 0 and sw > r["load_w"] * (1.0 + OVERSHOOT_FRAC):
                overshoot.append((ts, sw, r["load_w"]))
                max_ratio = max(max_ratio, sw / max(1.0, r["load_w"]))
    net = {k: v["saved"] - v["lost"] for k, v in tot.items()}

    # Writes, from the shadow's own table.
    d0 = int(_dt.datetime.combine(day, _dt.time(0, 0)).timestamp())
    d1 = int(_dt.datetime.combine(day + _dt.timedelta(days=1), _dt.time(0, 0)).timestamp())
    night = windows_for(day)[1]
    wr = con.execute("SELECT ts, kind FROM follow_shadow_log WHERE kind IN "
                     "('create','modify','delete') AND ts>=? AND ts<? ORDER BY ts, id",
                     (d0, max(d1, night[2]))).fetchall()
    day_writes = sum(1 for r in wr if r["ts"] < d1)
    night_writes = sum(1 for r in wr if night[1] <= r["ts"] < night[2])
    live_wr = con.execute("SELECT COUNT(*) FROM follow_log WHERE live=1 AND ts>=? AND ts<?",
                          (d0, d1)).fetchone()[0]
    cm = [r["ts"] for r in wr if r["kind"] in ("create", "modify")]
    gaps = [b - a for a, b in zip(cm, cm[1:])]
    allw = [r["ts"] for r in wr]
    all_gaps = [b - a for a, b in zip(allw, allw[1:])]
    min_gap = min(gaps) if gaps else None
    min_gap_all = min(all_gaps) if all_gaps else None

    # The gate check, on the heartbeat rows.
    hbs = con.execute("SELECT ts, reason, live_slot_w, shadow_slot_w_after FROM "
                      "follow_shadow_log WHERE kind='hb' AND ts>=? AND ts<? ORDER BY ts",
                      (lo, hi)).fetchall()
    gate_hbs, gate_bad = 0, []
    for h in hbs:
        text = str(h["reason"] or "")
        live_part = text[len("live: "):] if text.startswith("live: ") else text
        gate = (live_part.startswith("SoC ") and " at or below the " in live_part[:80]) \
            or live_part.startswith("a peak window ended")
        if gate:
            gate_hbs += 1
            if (h["shadow_slot_w_after"] or 0) > 0:
                gate_bad.append(h["ts"])

    res = {}
    res[1] = (net["shadow"] >= net["live"] - TOLERANCE_USD,
              f"net dollars: shadow ${net['shadow']:+.3f}, live ${net['live']:+.3f} "
              f"(difference ${net['shadow'] - net['live']:+.3f}, tolerance ${TOLERANCE_USD:.2f})")
    res[2] = (tot["shadow"]["caused"] <= tot["live"]["caused"] + EXPORT_TOLERANCE_KWH,
              f"caused export: shadow {tot['shadow']['caused']:.3f} kWh, live "
              f"{tot['live']['caused']:.3f} kWh (allowed +{EXPORT_TOLERANCE_KWH:.2f} kWh)")
    ok3 = (night_writes <= NIGHT_WRITE_LIMIT and day_writes <= DAY_WRITE_LIMIT
           and (min_gap is None or min_gap >= DEVICE_GAP_S))
    res[3] = (ok3,
              f"shadow writes: {night_writes} in the night session (limit {NIGHT_WRITE_LIMIT}), "
              f"{day_writes} in the day (limit {DAY_WRITE_LIMIT}); live wrote {live_wr}; "
              f"smallest gap between creates or modifies "
              f"{'none' if min_gap is None else f'{min_gap} s'} (limit {DEVICE_GAP_S} s), "
              f"smallest gap between any two writes "
              f"{'none' if min_gap_all is None else f'{min_gap_all} s'}")
    res[4] = (not gate_bad and not overshoot and bool(hbs),
              f"gate and overshoot: {len(hbs)} heartbeats, {gate_hbs} with the live gate "
              f"standing down, {len(gate_bad)} of those with a shadow slot above 0 W; "
              f"{len(overshoot)} of {n_samples} judged samples with the shadow slot more than "
              f"{OVERSHOOT_FRAC:.0%} above the load (largest ratio {max_ratio:.2f})"
              + ("" if hbs else " -- NO HEARTBEAT ROWS, the shadow did not run"))
    day_lo, day_hi = wins[0][1], wins[0][2]
    live_day = con.execute("SELECT ts, kind, watts FROM follow_log WHERE live=1 AND ok=1 "
                           "AND ts>=? AND ts<? ORDER BY ts", (day_lo, day_hi)).fetchall()
    sh_day = con.execute("SELECT ts, kind, watts FROM follow_shadow_log WHERE kind != 'hb' "
                         "AND ts>=? AND ts<? ORDER BY ts, id", (day_lo, day_hi)).fetchall()
    lines = [f"Shadow judge for {day} ({n_samples} judged samples; left out: "
             f"{n_daylight} with sun, {n_no_solar} with no solar reading, "
             f"{n_export_skipped} inside live export slots)",
             f"  not judged (daylight 08:00-17:00): live wrote {len(live_day)}, shadow "
             f"would have written {len(sh_day)}"]
    for who, rows_ in (("live", live_day), ("shadow", sh_day)):
        for r in rows_[:60]:
            lines.append(f"    not judged (daylight) {who} "
                         f"{_dt.datetime.fromtimestamp(r['ts']):%H:%M:%S} {r['kind']} "
                         f"{'' if r['watts'] is None else str(r['watts']) + ' W'}")
    lines += [
             f"  live:   avoided {tot['live']['avoided']:.3f} kWh, caused export "
             f"{tot['live']['caused']:.3f} kWh, saved ${tot['live']['saved']:.3f}, "
             f"export loss ${tot['live']['lost']:.3f}, net ${net['live']:+.3f}",
             f"  shadow: avoided {tot['shadow']['avoided']:.3f} kWh, caused export "
             f"{tot['shadow']['caused']:.3f} kWh, saved ${tot['shadow']['saved']:.3f}, "
             f"export loss ${tot['shadow']['lost']:.3f}, net ${net['shadow']:+.3f}"]
    return lines, res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=_repo("config", "rateplan.json"))
    ap.add_argument("--date", help="YYYY-MM-DD in local time; default is yesterday")
    args = ap.parse_args(argv)
    try:
        day = (_dt.date.fromisoformat(args.date) if args.date
               else _dt.date.today() - _dt.timedelta(days=1))
    except ValueError:
        ap.error(f"--date must be a calendar date written YYYY-MM-DD, not {args.date!r}")
    if not os.path.isfile(args.db):
        ap.error(f"--db {args.db!r} is not an existing file")
    try:
        con = connect_readonly(args.db)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.Error as e:
        ap.error(f"--db {args.db!r} cannot be opened as a database: {e}")
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "follow_shadow_log" not in have or "follow_log" not in have:
        print("no follow_shadow_log or follow_log table in this database: the shadow has "
              "not run here")
        return 2
    tariff = load_tariff(args.rate)
    lines, res = judge(con, day, tariff)
    print("\n".join(lines))
    names = {1: "net dollars at least the live follower's",
             2: "caused export within the live follower's plus 0.10 kWh",
             3: "write counts and the 30 s gap",
             4: "gate stand-down and overshoot"}
    failed = 0
    for k in (1, 2, 3, 4):
        ok, text = res[k]
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  {k}. {names[k]}\n      {text}")
    print("DAY " + ("PASSES" if not failed else f"FAILS ({failed} criterion/criteria)"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
