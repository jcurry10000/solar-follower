#!/usr/bin/env python3
"""
Is the array being throttled, and is the surplus being sold or destroyed?

    python3 tools/curtailment.py                  # last 14 days
    python3 tools/curtailment.py --days 30

WHY THIS EXISTS. `solar_w` is not an input to this system, it is an OUTPUT of it: the
array is DC-coupled through the unit's own MPPT, so when the pack is full and the house
is quiet the MPPT backs off and the energy is never generated at all. That loss is
invisible in every kWh total we log -- a curtailed day and a cloudy day look identical
in `solar_day`. The only way to separate them is to divide measured PV by measured
irradiance: that ratio is roughly flat on a clear day while the array runs free, and
collapses when it is being throttled.

Measured on one installation on a clear day with a nearly empty house: the ratio ran 3.78 at 10:00 while the pack
was charging and fell to 0.23 at 13:00 -- the sunniest hour of the day -- with SoC pinned
at 100%. At 15:00 a 2.1 kW load appeared and PV tripled at the same 100% SoC. PV tracks
LOAD, not sun, once the pack is full.

READ THE TWO COLUMNS TOGETHER. `full ratio` is what the array did while the pack was
full; `export` is what escaped to the meter. Low ratio + low export = energy destroyed.
Low ratio + high export means the array is fine and something else is limiting. Export
is never worse than curtailment (it pays >= 0 against exactly 0), so a low-ratio,
low-export day is the one to act on.

The reference ratio is taken from THIS site's own unconstrained hours (pack below 99%,
clear sky) at the same hour of day, so panel orientation, shading and season cancel out
rather than needing a model of the array.
"""
from __future__ import annotations
import argparse, datetime as _dt, os, statistics, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from solar_follower.common import db as _db

FULL_SOC_PCT = 99.0      # "pack is full" -- Bms.Soc reports whole percent only
CLEAR_CLOUD_PCT = 20.0   # above this, irradiance and PV decouple too much to compare
MIN_IRRADIANCE = 150.0   # W/m2; below this the ratio is dominated by noise
MIN_REF_HOURS = 3        # hours needed before an hour-of-day reference is trusted


def _hourly(con, since_ts: int) -> list:
    """(day, hour, mean PV W, max SoC, mean load W, export Wh, irradiance, cloud) per hour."""
    rows = con.execute("""
        SELECT strftime('%Y-%m-%d', s.ts, 'unixepoch', 'localtime') d,
               cast(strftime('%H', s.ts, 'unixepoch', 'localtime') AS int) h,
               avg(s.solar_w) pv, max(s.soc_pct) smax, avg(s.load_w) load,
               avg(CASE WHEN s.grid_w < 0 THEN -s.grid_w ELSE 0 END) exp_w,
               count(*) n
        FROM samples s WHERE s.ok = 1 AND s.ts >= ?
        GROUP BY d, h HAVING n >= 40""", (since_ts,)).fetchall()
    wx = {(r["d"], r["h"]): (r["sw"], r["cl"]) for r in con.execute("""
        SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') d,
               cast(strftime('%H', ts, 'unixepoch', 'localtime') AS int) h,
               avg(shortwave_wm2) sw, avg(cloud_pct) cl
        FROM weather WHERE ok = 1 AND ts >= ? GROUP BY d, h""", (since_ts,))}
    out = []
    for r in rows:
        sw, cl = wx.get((r["d"], r["h"]), (None, None))
        out.append((r["d"], r["h"], r["pv"], r["smax"], r["load"], r["exp_w"], sw, cl))
    return out


def _reference(hours: list) -> dict:
    """Median PV-per-W/m2 by hour of day, from hours the pack was NOT full under clear sky.

    Median, not mean: one passing cloud in an otherwise clear hour drags a mean down and
    would then understate every constrained hour measured against it.
    """
    buckets: dict = {}
    for d, h, pv, smax, load, exp_w, sw, cl in hours:
        if sw is None or sw < MIN_IRRADIANCE or cl is None or cl > CLEAR_CLOUD_PCT:
            continue
        if smax is None or smax >= FULL_SOC_PCT:      # constrained -> not a reference
            continue
        buckets.setdefault(h, []).append(pv / sw)
    return {h: statistics.median(v) for h, v in buckets.items() if len(v) >= MIN_REF_HOURS}


def analyse(con, days: int = 14) -> list[dict]:
    """Per-day curtailment, as data. Returns [] when no reference can be built.

    Split out of main() so other tools can ask "how much PV did this day destroy?"
    without shelling out and re-parsing a table -- tools/follow_replay.py needs exactly
    that number to decide how much of a simulated overnight discharge the array could
    have refilled for free. One implementation, so the two can never disagree about what
    a curtailed hour is.
    """
    since = int((_dt.datetime.now() - _dt.timedelta(days=days)).timestamp())
    hours = _hourly(con, since)
    if not hours:
        return []
    ref = _reference(hours)
    if not ref:
        return []
    by_day: dict = {}
    for rec in hours:
        by_day.setdefault(rec[0], []).append(rec)
    out = []
    for d in sorted(by_day):
        full, free, lost, full_h = [], [], 0.0, 0.0
        for _, h, pv, smax, load, exp_w, sw, cl in by_day[d]:
            if sw is None or sw < MIN_IRRADIANCE or cl is None or cl > CLEAR_CLOUD_PCT:
                continue
            if smax is not None and smax >= FULL_SOC_PCT:
                full_h += 1
                if h in ref:
                    full.append(pv / sw)
                    lost += max(0.0, ref[h] * sw - pv) / 1000.0
            else:
                free.append(pv / sw)
        out.append({
            "day": d,
            "pv_kwh": sum(r[2] for r in by_day[d]) / 1000.0,
            "export_kwh": sum(r[5] for r in by_day[d]) / 1000.0,
            "full_h": full_h,
            "full_ratio": statistics.mean(full) if full else None,
            "free_ratio": statistics.mean(free) if free else None,
            "lost_kwh": lost,
            "reference": ref,
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--days", type=int, default=14)
    args = ap.parse_args()

    con = _db.connect(args.db)
    rows = analyse(con, args.days)
    if not rows:
        print("no unconstrained clear-sky hours yet -- cannot build a reference",
              file=sys.stderr)
        return 1
    ref = rows[0]["reference"]
    print("reference PV per W/m2, by hour (this site, pack not full, clear sky):")
    print("  " + "  ".join(f"{h:02d}h {v:.2f}" for h, v in sorted(ref.items())))

    print(f"\n{'day':11} {'PV kWh':>7} {'full h':>7} {'full ratio':>11} {'free ratio':>11} "
          f"{'lost kWh':>9} {'export kWh':>11}")
    for r in rows:
        f = f"{r['full_ratio']:.2f}" if r["full_ratio"] is not None else "-"
        g = f"{r['free_ratio']:.2f}" if r["free_ratio"] is not None else "-"
        print(f"{r['day']:11} {r['pv_kwh']:7.1f} {r['full_h']:6.0f}h {f:>11} {g:>11} "
              f"{r['lost_kwh']:9.1f} {r['export_kwh']:11.2f}")
    print("\n'lost' is PV the reference says the array could have made while the pack was "
          "full\nand the sky was clear. It is an estimate; 'export' is measured.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
