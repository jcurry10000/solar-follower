#!/usr/bin/env python3
"""
The tournament scoreboard, printed: every strategy against the METER, not against
another hypothesis.

    python3 tools/scoreboard.py                       # longest contiguous logged block
    python3 tools/scoreboard.py --from 2026-01-05 --to 2026-01-18
    python3 tools/scoreboard.py --high-fidelity-only  # drop days the logger half-missed

WHAT THE ROWS MEAN, because it is easy to compare the wrong pair of numbers:

  ACTUAL            what the meter recorded with the stock unit running the pack. The only
                    row that is a measurement; every other row is a simulation of what a
                    different policy would have done with the SAME logged load and PV.
  self_consumption  cover any deficit from the battery, soak any surplus. A candidate
                    policy, never the baseline.
  rule              store PV, hold off-peak, discharge at peak. PV-only: it never buys
                    cheap grid energy for the evening. Nothing runs this.
  planner           rule + grid-charge to full before the peak. THIS IS WHAT THE LIVE RULE
                    ENGINE DOES (engine.decide with prepeak_topup_enabled).
  lp_fc             the LP receding-horizon controller on a real forecast -- what would
                    actually ship if --strategy lp went live.
  lp                the same LP replaying the real future. An UPPER BOUND, not an offer.

Everything is ENERGY only and continuous: the pack carries charge across midnight, and
charge left in it at the end is credited at what it will displace. The fixed daily charge
and the flat monthly credit are identical under every row and are printed separately.
"""
from __future__ import annotations
import argparse, datetime as _dt, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from solar_follower.common.rateplan import load_tariff
from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.adaptive import cost, planner
from solar_follower.adaptive.policy import load_policy

ORDER = ("self_consumption", "rule", "planner", "lp_fc", "lp")
NOTE = {"rule": "PV-only; nothing runs this",
        "planner": "= the LIVE rule engine",
        "lp_fc": "LP on a real forecast",
        "lp": "LP with perfect foresight (upper bound)"}


def longest_block(con, min_samples: int) -> list:
    days = [d for d in planner.distinct_days(con)
            if len(_db.samples(con, *planner._day_bounds(d))) >= min_samples]
    best, cur = [], []
    for d in days:
        if cur and (_dt.datetime.strptime(d, "%Y-%m-%d")
                    - _dt.datetime.strptime(cur[-1], "%Y-%m-%d")).days == 1:
            cur.append(d)
        else:
            cur = [d]
        if len(cur) > len(best):
            best = list(cur)
    return best


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--policy", default=os.path.join(repo_root(), "config", "policy.json"))
    ap.add_argument("--from", dest="day_from")
    ap.add_argument("--to", dest="day_to")
    ap.add_argument("--min-samples", type=int, default=600,
                    help="a day below this many logged samples is not a day (default 600)")
    ap.add_argument("--high-fidelity-only", action="store_true",
                    help=f"also print the totals over days with at least "
                         f"{planner.MIN_PEAK_COV_PCT:.0f} percent of the peak window "
                         f"logged, the only subset the ranking can really be read from")
    ap.add_argument("--no-forecast-lp", action="store_true",
                    help="skip lp_fc (roughly halves the runtime)")
    args = ap.parse_args()

    con = _db.connect(args.db)
    tariff = load_tariff(args.rate)
    pol = load_policy(args.policy)
    calib = cost.load_calib()

    if args.day_from and args.day_to:
        d0, d1 = args.day_from, args.day_to
    else:
        block = longest_block(con, args.min_samples)
        if len(block) < 2:
            print("no contiguous multi-day block logged yet", file=sys.stderr)
            return 1
        d0, d1 = block[0], block[-1]

    r = planner.compare_span(con, tariff, pol, d0, d1, calib=calib,
                             with_forecast_lp=not args.no_forecast_lp)
    if not r.get("strategies"):
        print("no scoreable samples in that range", file=sys.stderr)
        return 1

    by_day = r["strategies"]["rule"]["by_day"]
    nd = len(by_day)
    print(f"\n{d0} .. {d1}   {nd} continuous days, {r['n_samples']} samples")
    print(f"start SoC {r['start_soc_pct']}% (measured), residual charge credited at "
          f"${r['residual_value_per_kwh']}/kWh")
    print(f"energy only -- the fixed daily charge less the monthly credit adds "
          f"${r.get('fixed_charges', 0):.2f} over this span under EVERY row below\n")

    a = r.get("actual")
    if a:
        print(f"  {'ACTUAL (stock unit)':<22} ${a['cost']:>7.2f}  ${a['cost']/nd:>5.2f}/day"
              f"   {a['import_kwh']:>5.0f} kWh in, {a['export_kwh']:.0f} out")
    for n in ORDER:
        v = r["strategies"].get(n)
        if not v:
            continue
        saves = (f"  saves ${r['saves_vs_actual'][n]:>6.2f} ({r['saves_pct'][n]:>5.1f}%)"
                 f"  ~${r['saves_vs_actual'][n]/nd*30:>6.2f}/mo" if a else "")
        print(f"  {n:<22} ${v['adjusted_cost']:>7.2f}  ${v['adjusted_cost']/nd:>5.2f}/day"
              f"{saves}   {NOTE.get(n,'')}")

    ranked = sorted((v["adjusted_cost"], n) for n, v in r["strategies"].items())
    if len(ranked) > 1 and ranked[1][0] - ranked[0][0] < 0.02 * nd:
        print(f"\n  winner: {r['winner']} -- by ${ranked[1][0]-ranked[0][0]:.2f} over {nd} "
              f"days, i.e. a tie with {ranked[1][1]}")
    else:
        print(f"\n  winner: {r['winner']}")

    fid = r.get("fidelity", {})
    hi = sorted(d for d, f in fid.items() if f["high_fidelity"])
    print(f"  fidelity: {len(hi)} of {nd} days logged >={planner.MIN_PEAK_COV_PCT:.0f}% of "
          f"the peak window" + (f" ({', '.join(hi)})" if hi else ""))

    strat = [n for n in ORDER if n in r["strategies"]]
    print(f"\n  {'day':11s}{'dow':4s}" + "".join(f"{n[:9]:>10s}" for n in strat) + f"{'pk cov':>9s}")
    for d in sorted(by_day):
        row = {n: r["strategies"][n]["by_day_adjusted"][d] for n in strat}
        f = fid.get(d, {})
        print(f"  {d:11s}{_dt.datetime.strptime(d,'%Y-%m-%d').strftime('%a'):4s}"
              + "".join(f"{row[n]:10.2f}" for n in strat)
              + f"{f.get('peak_cov_pct',0):8.0f}%"
              + ("" if f.get("high_fidelity") else "  low-fi"))

    if args.high_fidelity_only and hi:
        print(f"\n  totals over the {len(hi)} high-fidelity days only:")
        for n in strat:
            t = sum(r["strategies"][n]["by_day_adjusted"][d] for d in hi)
            print(f"    {n:<22} ${t:>7.2f}  ${t/len(hi):>5.2f}/day")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
