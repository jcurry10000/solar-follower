#!/usr/bin/env python3
"""What would off-peak load following have done to a day that already happened?

    python3 tools/follow_replay.py                       # last 7 logged days
    python3 tools/follow_replay.py --days 14 --verbose

WHY REPLAY RATHER THAN WAIT. A shadow period answers "how many writes" honestly, but it
takes a week to answer "how many dollars" and it cannot answer "what would the grid meter
have done" at all -- a shadow slot moves no energy. Feeding the logged samples back
through the real `follow.Follower` reproduces a whole day of decisions in seconds, and
because every sample carries the measured grid flow, the counterfactual is arithmetic
rather than simulation:

    new_grid = grid_w - slot_w        (the setpoint is delivered AC-side to ~1%,
                                       measured on one installation across 500-3500 W)

    avoided import = max(0, grid) - max(0, grid - slot)      priced at the import rate
    caused export  = max(0, slot - grid) - max(0, -grid)     valued at the import rate
                                                             LESS the export credit,
                                                             because an exported kWh is
                                                             sold at the export credit instead of
                                                             being kept and used at the
                                                             import price

That second line is the number to watch. It is the whole risk of this module and the
reason it sizes on a low quantile: a fixed setpoint above the house load sells cheap what
it could have kept.

WHAT THIS DOES NOT MODEL, AND WHICH WAY IT IS WRONG. The pack's state of charge is
carried as a DEFICIT against the logged SoC -- every simulated watt-hour discharged makes
the replayed pack that much emptier than the real one, which is what feeds the energy
gate. What happens next depends on whether the array could have refilled it, and that is
exactly the question `tools/curtailment.py` exists for, so both answers are printed:

  * `held`   -- the deficit is never forgiven. The replayed pack ends each night lower
                than the real one and the gate shuts the follower down sooner. This
                UNDERSTATES the saving, because on every clear logged day the array was
                being throttled at a full pack with 3.8-5.8 kWh going nowhere.
  * `refill` -- the deficit is cancelled whenever the REAL pack reached 100%, capped at
                that day's measured curtailment. The claim is only that energy which was
                demonstrably destroyed would instead have landed in the room this module
                made. Not a forecast; a measurement.

Neither number is a promise. `held` is the floor.
"""
from __future__ import annotations
import argparse, datetime as _dt, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from solar_follower.common import db as _db
from solar_follower.common.rateplan import load_tariff
from solar_follower.adaptive import follow
from solar_follower.adaptive.follow import Follower
from solar_follower.adaptive.policy import load_policy
from solar_follower.adaptive import forecast as _forecast

MAX_GAP_S = 180          # a gap longer than this is a logger outage, not an interval


def _repo(*parts):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", *parts)


def day_rows(con, day: _dt.date):
    a = int(_dt.datetime.combine(day, _dt.time(0, 0)).timestamp())
    b = a + 86400
    return con.execute(
        "SELECT ts, soc_pct, grid_w, solar_w, load_w FROM samples "
        "WHERE ok=1 AND ts>=? AND ts<? AND grid_w IS NOT NULL AND load_w IS NOT NULL "
        "ORDER BY ts", (a, b)).fetchall()


def curtailed_kwh(con, day: _dt.date) -> float:
    """That day's destroyed PV, from the same ratio test tools/curtailment.py uses.

    Imported rather than reimplemented so the two can never disagree about what a
    curtailed hour is.
    """
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import curtailment
        for row in curtailment.analyse(con, days=45):
            if str(row.get("day")) == day.isoformat():
                return float(row.get("lost_kwh") or 0.0)
    except Exception:
        pass
    return 0.0


def forecast_reserve(con, tariff, pol, day: _dt.date) -> float | None:
    """The reserve the LIVE controller would have held that morning.

    Built from the day-ahead forecast as it stood at 10:00, capped to what was on disk
    at that instant -- otherwise this scores a controller that saw the very evening it
    is about to be graded on. Returns None when there is not enough history to fit.
    """
    asof = _dt.datetime.combine(day, _dt.time(10, 0))
    steps = _forecast.forecast_steps(con, asof, horizon_days=1.0,
                                     as_of_ts=int(asof.timestamp()),
                                     uplift_z=follow.RESERVE_UPLIFT_Z)
    if not steps:
        return None
    kwh, _why = follow.peak_reserve_kwh(steps, tariff, asof)
    return kwh


def replay_day(con, tariff, pol, day: _dt.date, refill_kwh: float, verbose=False,
               reserve_override: float | None = None):
    rows = day_rows(con, day)
    if len(rows) < 100:
        return None
    fw = Follower(tariff, pol.reserve_floor_pct, pol.battery_capacity_kwh)
    cap = pol.battery_capacity_kwh
    deficit_kwh = 0.0          # how much emptier the replayed pack is than the real one
    forgiven = 0.0
    avoided = caused = 0.0     # kWh
    saved = lost = 0.0         # $
    writes = 0
    held_w = 0
    min_soc = 100.0

    # The reserve the live controller would have been holding. Recomputed from the SAME
    # day's actual peak window rather than from a forecast: this is a replay, and asking
    # what the forecast said that morning would mix two questions -- does the follower
    # work, and is the forecast any good.
    peak_net = 0.0
    for r, nxt in zip(rows, rows[1:]):
        dt_h = min(nxt["ts"] - r["ts"], MAX_GAP_S) / 3600.0
        when = _dt.datetime.fromtimestamp(r["ts"])
        if tariff.is_peak(when):
            peak_net += max(0.0, r["load_w"] - (r["solar_w"] or 0.0)) * dt_h / 1000.0
    reserve = (reserve_override if reserve_override is not None
               else peak_net * (1.0 + follow.RESERVE_MARGIN_FRAC))

    for r, nxt in zip(rows, rows[1:]):
        when = _dt.datetime.fromtimestamp(r["ts"])
        dt_h = min(nxt["ts"] - r["ts"], MAX_GAP_S) / 3600.0
        soc = (r["soc_pct"] or 0.0) - 100.0 * deficit_kwh / cap
        # Forgive the deficit when the REAL pack hit full: the room this module made
        # would have been filled by PV the array was throttling away. Capped at what
        # curtailment.py measured as destroyed that day -- never more.
        if (r["soc_pct"] or 0) >= 100 and deficit_kwh > 0 and forgiven < refill_kwh:
            take = min(deficit_kwh, refill_kwh - forgiven)
            deficit_kwh -= take
            forgiven += take
            soc = r["soc_pct"]

        min_soc = min(min_soc, soc)
        a = fw.observe(when, r["load_w"], r["solar_w"] or 0.0, soc, reserve)
        if a.is_write:
            writes += 1
            if a.kind == "create":
                a = a._replace(timer_id=str(a.start_ts))
            fw.note_write(a, ok=True)
            if verbose:
                print(f"  {when:%H:%M:%S} {a.kind:<6} "
                      f"{'' if a.watts is None else str(a.watts) + ' W':>7}  {a.reason}")
        slot = fw.slot
        held_w = slot["watts"] if slot else 0

        grid = r["grid_w"]
        imp_b, imp_a = max(0.0, grid), max(0.0, grid - held_w)
        exp_b, exp_a = max(0.0, -grid), max(0.0, held_w - grid)
        avoided += (imp_b - imp_a) * dt_h / 1000.0
        caused += (exp_a - exp_b) * dt_h / 1000.0
        price = tariff.import_price(when) * (1 + tariff.tax_frac)
        saved += (imp_b - imp_a) * dt_h / 1000.0 * price
        lost += (exp_a - exp_b) * dt_h / 1000.0 * max(0.0, price - tariff.export_price(when))
        deficit_kwh += held_w * dt_h / 1000.0

    return {"day": day, "writes": writes, "avoided": avoided, "caused": caused,
            "saved": saved, "lost": lost, "net": saved - lost,
            "deficit": deficit_kwh, "forgiven": forgiven, "min_soc": min_soc}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=_repo("config", "rateplan.json"))
    ap.add_argument("--policy", default=_repo("config", "policy.json"))
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--verbose", action="store_true", help="print every decision")
    ap.add_argument("--no-refill", action="store_true",
                    help="only the pessimistic `held` run (no curtailment credit)")
    ap.add_argument("--forecast-reserve", action="store_true",
                    help="gate on the day-ahead forecast as of 10:00 that morning, the "
                         "way the live controller does, instead of on the peak window "
                         "that actually happened. This is the honest projection: the "
                         "forecast runs ~4.4 kWh against a ~3.0 kWh actual, so the live "
                         "gate is tighter than a hindsight one.")
    args = ap.parse_args()

    con = _db.connect(args.db)
    tariff = load_tariff(args.rate)
    pol = load_policy(args.policy)
    last = con.execute("SELECT MAX(ts) FROM samples").fetchone()[0]
    if not last:
        print("no samples")
        return
    end = _dt.date.fromtimestamp(last)
    days = [end - _dt.timedelta(days=i) for i in range(args.days - 1, -1, -1)]

    print(f"{'day':<12}{'writes':>7}{'avoided':>9}{'exported':>10}{'saved':>8}"
          f"{'sold off':>10}{'NET':>8}{'min SoC':>9}   mode")
    tot = {}
    for day in days:
        for mode in ("held",) if args.no_refill else ("held", "refill"):
            refill = 0.0 if mode == "held" else curtailed_kwh(con, day)
            if args.verbose and mode == "held":
                print(f"-- {day} --")
            override = (forecast_reserve(con, tariff, pol, day)
                        if args.forecast_reserve else None)
            r = replay_day(con, tariff, pol, day, refill,
                           args.verbose and mode == "held", override)
            if r is None:
                if mode == "held":
                    print(f"{day.isoformat():<12}   (not enough logged samples)")
                continue
            print(f"{day.isoformat():<12}{r['writes']:>7}{r['avoided']:>8.2f}k"
                  f"{r['caused']:>9.2f}k{r['saved']:>8.2f}{r['lost']:>10.2f}"
                  f"{r['net']:>8.2f}{r['min_soc']:>8.0f}%   {mode}")
            t = tot.setdefault(mode, {"writes": 0, "avoided": 0.0, "caused": 0.0,
                                      "saved": 0.0, "lost": 0.0, "net": 0.0, "n": 0})
            for k in ("writes", "avoided", "caused", "saved", "lost", "net"):
                t[k] += r[k]
            t["n"] += 1
    print()
    for mode, t in tot.items():
        if not t["n"]:
            continue
        print(f"{mode:>6}: {t['n']} days, {t['writes'] / t['n']:.0f} writes/day, "
              f"{t['avoided'] / t['n']:.2f} kWh/day off the grid, "
              f"{t['caused'] / t['n']:.2f} kWh/day exported, "
              f"NET ${t['net'] / t['n']:.2f}/day -> ${t['net'] / t['n'] * 30:.2f}/mo")
    print("\n`held` is the floor: it never credits the follower with PV the array was "
          "throttling away.\nExport is valued at the import price less the export "
          "credit -- what selling it instead of keeping it costs.")


if __name__ == "__main__":
    main()
