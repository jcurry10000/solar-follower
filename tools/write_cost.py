#!/usr/bin/env python3
"""CLI over solar_follower.adaptive.slotcost -- see that module for the method.

    python3 tools/write_cost.py --days 3
    python3 tools/write_cost.py --days 1 --verbose
"""
from __future__ import annotations
import argparse, datetime as _dt, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from solar_follower.common import db as _db
from solar_follower.adaptive import slotcost


def main() -> int:
    ap = argparse.ArgumentParser(description=slotcost.__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    con = _db.connect(args.db)
    judged, drops, renewals, rdrops, skipped, rows = slotcost.summarise(con, args.days)
    if not rows and not skipped:
        print("no slot writes logged in that window")
        return 0
    if args.verbose:
        for w, s in rows:
            when = _dt.datetime.fromtimestamp(w["ts"])
            print(f"  {when:%m-%d %H:%M:%S} {w['table'][:6]:<6} {w['kind']:<6} "
                  f"{str(w['old_w']):>5} -> {str(w['new_w']):>5} W | batt "
                  f"{s['b_batt']:>6.0f} -> {s['a_batt']:>6.0f} (floor {s['floor']:>6.0f}) "
                  f"| grid {s['d_grid']:+6.0f} | "
                  f"{'DROPOUT' if s['dropout'] else 'held'}"
                  + ("  [renewal]" if s["renewal"] else ""))
    print(f"\nlive slot writes in the last {args.days} day(s): {judged} judgeable, "
          f"{skipped} skipped (shadow, deletes, or too small / too little telemetry)")
    print(f"  dropouts:          {drops}/{judged}")
    print(f"  of which RENEWALS: {rdrops}/{renewals}   <- the cleanest test: the setpoint "
          f"did not change, so any dip is the write's own cost")
    if judged:
        per_write, per_month = slotcost.cost_bound(rows)
        print(f"\n  per-write output dip (unexplained by the new setpoint): "
              f"{per_write * 3600 * 1000 / 15:.0f} W mean, seen in at most one 15 s "
              f"sample")
        print(f"  UPPER BOUND on the cost: {per_write:.6f} kWh/write -> "
              f"${per_month:.2f}/month at {slotcost.WRITES_PER_NIGHT} writes/night")
        material, why = slotcost.alarm(judged, drops, rows)
        print(f"\nVERDICT: " + (
            f"ALARM ({why}) -- pull --follow back to shadow and re-measure"
            if material else
            f"not free, but negligible: ${per_month:.2f}/mo") + f" (n={judged}).")
    if judged < 20:
        print("n is still small. The follower makes ~45 writes a night; run this again "
              "after a full night before treating it as settled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
