#!/usr/bin/env python3
"""What would the pre-positioner have done to peak windows that already happened?

    python3 tools/prepos_replay.py --days 2026-01-05,2026-01-12 [--db FILE]
        [--peak-price 0.50] [--export-credit 0.05]

WHY. On one installation, on hot days, the grid carried a noticeable share of every load
above 3 kW in the peak, and most of that import came while one of this module's slots was
live but sized several hundred watts under the house load. A slot is the TOTAL of battery
plus solar and the grid carries the house load above it, so an undershoot is bought at
the peak price. This replays the logged samples through the real `prepos.Prepositioner` with its
sizing constants changed, to pick values from evidence instead of argument.

THE COUNTERFACTUAL IS ARITHMETIC, NOT A SIMULATION. The house load is the same whatever
slot is held, and under a slot the grid reads (house - slot):
  * the real log had a slot R and the replay holds N:  grid = logged grid + R - N
  * the replay holds N and the real log had none:       grid = house - N
  * neither held one:                                   grid = logged grid
  * the real log had one and the replay holds none:     grid = SS_LEAK x house (the unit's
    own dispatch; the default is an example value, generous to "no slot")
  * the replayed pack is at the reserve floor and the logged one was not: grid = house - solar
A slot takes effect about 15 s after it is written (prepos module docstring), so both
the logged and the replayed slots count from the first sample at least 15 s after the
write. Negative grid is export.

"change $" = import change x the peak price (--peak-price) - export change x the export
credit (--export-credit) + extra pack
energy x REFILL_PRICE, so the energy a bigger slot takes out of the pack is not free.

KNOWN LIMITS. The reserve is fixed at RESERVE_PCT (the live code uses the higher of that
and the floor the strategy last wrote, so the replay can let a slot run
a few points lower). `older_constants` sets earlier constants but keeps today's "worth having"
test on the bare shortfall. The replay of the old code was checked against the log on one
installation and reproduced the logged peak import within 0.05 kWh a day.

The replayed pack is the logged SoC less what the replay discharged beyond the real run,
over CAPACITY_KWH, so a bigger slot runs into the reserve + 5 % guard sooner if it would have.

Read-only: it opens the database read-only and writes nothing anywhere.
"""
from __future__ import annotations
import argparse, datetime as _dt, os, sqlite3, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
from solar_follower.adaptive import prepos  # noqa: E402
from solar_follower.common.env import default_db_path  # noqa: E402

DB = default_db_path()
EFFECT_S = 15
SS_LEAK = 0.09
CAPACITY_KWH = 20.0          # usable pack energy; set it to match your pack
RESERVE_PCT = 30.0
PEAK_PRICE = 0.50            # $/kWh, peak import price; override with --peak-price
EXPORT_CREDIT = 0.05         # $/kWh, export credit; override with --export-credit
REFILL_PRICE = 0.25          # $/kWh: every extra kWh out of the pack is charged as if the
                             # off-peak grid had to put it back (an UPPER bound -- on most
                             # days the curtailed array refills it for nothing)


PEAK_START_H, PEAK_END_H = 17, 20     # the peak window; set it to match your tariff


class PeakTariff:
    def is_peak(self, now):
        return PEAK_START_H <= now.hour < PEAK_END_H


def real_slots(con, a, b):
    """[(effective_ts, end_ts, watts)] for the logged live slots between a and b."""
    rows = con.execute("SELECT ts, kind, watts FROM prepos_log WHERE live=1 AND ok=1 "
                       "AND ts>=? AND ts<? ORDER BY ts", (a - 1800, b)).fetchall()
    # A slot ends at its own EndTime (SLOT_MAX_S after the write) if nothing deletes it.
    life = prepos.SLOT_MAX_S
    out, cur = [], None
    for ts, kind, w in rows:
        if kind in ("create", "modify"):
            if cur:
                out.append((cur[0], min(ts + EFFECT_S, cur[2]), cur[1]))
            cur = (ts + EFFECT_S, w, ts + life)
        elif kind == "delete" and cur:
            out.append((cur[0], min(ts + EFFECT_S, cur[2]), cur[1]))
            cur = None
    if cur:
        out.append((cur[0], min(b, cur[2]), cur[1]))
    return out


def slot_at(slots, t):
    for s, e, w in slots:
        if s <= t < e:
            return w
    return None


def replay_day(con, day: _dt.date, consts: dict) -> dict:
    saved = {k: getattr(prepos, k) for k in consts}
    for k, v in consts.items():
        setattr(prepos, k, v)
    try:
        start = _dt.datetime.combine(day, _dt.time(PEAK_START_H - 2, 0))
        a, b = int(start.timestamp()), int(_dt.datetime.combine(day, _dt.time(PEAK_END_H + 1, 0)).timestamp())
        rows = con.execute("SELECT ts, grid_w, load_w, solar_w, soc_pct FROM samples WHERE ok=1 "
                           "AND ts>=? AND ts<? ORDER BY ts", (a, b)).fetchall()
        logged = real_slots(con, a, b)
        pp = prepos.Prepositioner(PeakTariff(), RESERVE_PCT, offpeak=False)
        mine, cur, writes, n_id = [], None, 0, 0
        imp = exp = imp_real = exp_real = 0.0
        deficit_kwh, min_soc, fallback = 0.0, 101.0, 0
        for (t, g, load, solar, soc), (t1, *_ ) in zip(rows, rows[1:]):
            h = min(t1 - t, 120) / 3600.0
            g, load, solar = g or 0.0, load or 0.0, solar or 0.0
            soc_sim = (soc if soc is not None else 50.0) - 100.0 * deficit_kwh / CAPACITY_KWH
            now = _dt.datetime.fromtimestamp(t)
            act = pp.observe(now, load, solar, soc_sim, RESERVE_PCT)
            if act.is_write:
                writes += 1
                if act.kind == "create":
                    n_id += 1
                    act = act._replace(timer_id=f"r{n_id}")
                pp.note_write(act, ok=True)
                if cur:
                    mine.append((cur[0], min(t + EFFECT_S, cur[2]), cur[1]))
                cur = (t + EFFECT_S, act.watts, t + prepos.SLOT_MAX_S) \
                    if act.kind != "delete" else None
            if cur and t >= cur[2]:              # it ran out on the unit: nobody renewed it
                mine.append((cur[0], cur[2], cur[1]))
                cur = None
            if not PEAK_START_H <= now.hour < PEAK_END_H:
                continue
            n_w = cur[1] if cur and t >= cur[0] else slot_at(mine, t)
            r_w = slot_at(logged, t)
            if soc_sim <= RESERVE_PCT and (soc or 0) > RESERVE_PCT:
                # The replayed pack is at the floor but the real one was not: the unit
                # stops discharging at OnGridLoadStopDSGSOC, so the grid takes the house.
                g_new = load - solar
            elif n_w and r_w:
                g_new = g + r_w - n_w
            elif n_w:
                g_new = load - n_w
            elif r_w:
                g_new = SS_LEAK * load
                fallback += 1
            else:
                g_new = g
            imp += max(g_new, 0) * h
            exp += max(-g_new, 0) * h
            imp_real += max(g, 0) * h
            exp_real += max(-g, 0) * h
            deficit_kwh += (g - g_new) * h / 1000.0     # more pack out = less from the grid
            min_soc = min(min_soc, soc_sim)
        cost = ((imp - imp_real) / 1000 * PEAK_PRICE - (exp - exp_real) / 1000 * EXPORT_CREDIT
                + deficit_kwh * REFILL_PRICE)
        return dict(imp=imp / 1000, exp=exp / 1000, imp_real=imp_real / 1000,
                    exp_real=exp_real / 1000, writes=writes, min_soc=min_soc,
                    extra_pack=deficit_kwh, fallback=fallback, dcost=cost)
    finally:
        for k, v in saved.items():
            setattr(prepos, k, v)


VARIANTS = {
    "older_constants": {"SIZE_MARGIN": 0.95, "SIZE_QUANTILE": 0.25, "RESIZE_UP_DEADBAND_W": 700.0,
                    "RESIZE_DEADBAND_W": 700.0, "SHRINK_HOLD_S": 0},
    "code":        {},              # whatever prepos.py holds now
    "median_size":  {"SIZE_QUANTILE": 0.5},
    "shrink700":    {"RESIZE_DEADBAND_W": 700.0},
    "margin100":    {"SIZE_MARGIN": 1.0},
    "margin105":    {"SIZE_MARGIN": 1.05},
    "up100":        {"RESIZE_UP_DEADBAND_W": 100.0},
}


def main():
    global PEAK_PRICE, EXPORT_CREDIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--days", required=True, help="first,last (inclusive), YYYY-MM-DD")
    ap.add_argument("--peak-price", type=float, default=PEAK_PRICE,
                    help="peak import price in $/kWh (default %(default)s)")
    ap.add_argument("--export-credit", type=float, default=EXPORT_CREDIT,
                    help="export credit in $/kWh (default %(default)s)")
    args = ap.parse_args()
    PEAK_PRICE, EXPORT_CREDIT = args.peak_price, args.export_credit
    first, last = (_dt.date.fromisoformat(x) for x in args.days.split(","))
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    days = [first + _dt.timedelta(days=i) for i in range((last - first).days + 1)]
    print("variant                 peak import kWh  export kWh  writes  min SoC  extra pack kWh  "
          "change $  (logged: import / export)")
    for name, consts in VARIANTS.items():
        tot = dict(imp=0, exp=0, imp_real=0, exp_real=0, writes=0, extra_pack=0, dcost=0,
                   fallback=0)
        mins, most = [], 0
        for day in days:
            r = replay_day(con, day, consts)
            for k in tot:
                tot[k] += r[k]
            mins.append(r["min_soc"])
            most = max(most, r["writes"])
            if os.environ.get("VERBOSE"):
                print(f"   {day} {name:22s} imp {r['imp']:5.2f} (logged {r['imp_real']:5.2f}) "
                      f"exp {r['exp']:4.2f} writes {r['writes']:3d} minsoc {r['min_soc']:5.1f} "
                      f"fallback {r['fallback']}")
        print(f"{name:22s} {tot['imp']:9.2f} {tot['exp']:12.2f} {tot['writes']:7d} "
              f"{min(mins):8.1f} {tot['extra_pack']:12.2f} {tot['dcost']:10.2f}   "
              f"({tot['imp_real']:.2f} / {tot['exp_real']:.2f})  fallback samples {tot['fallback']}"
              f"  most writes in a day {most}")


if __name__ == "__main__":
    main()
