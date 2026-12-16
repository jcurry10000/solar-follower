#!/usr/bin/env python3
"""
Empirical HVAC cost estimator -- "how much does it cost to run the AC/heat", answered
directly from logged data instead of a thermal model.

The idea: `hvac` already logs heat_on/cool_on/fan_on (from ecobee's equipmentStatus)
and `samples` already logs real house load_w (from the battery logger), both on the
shared DB. The INCREMENTAL house load while equipment is on, versus while it's fully
off, is a direct measurement of what the equipment draws -- no need to predict how
runtime would change under a different setpoint (that needs a real thermal model we
don't have); this instead prices what ACTUALLY ran, using the real tariff at the time
it ran. That's a fundamentally different, much more tractable question, and it's the
one "how much does HVAC cost" is really asking.

Method:
  1. Join each `hvac` row to the nearest-in-time `samples.load_w` reading (the two
     collectors poll on different cycles/offsets, so this is a nearest-neighbor match,
     not an exact one).
  2. Bucket rows into off / fan_only / heat / cool by equipment state, average load_w
     in each bucket. The "on" buckets' average MINUS the "off" bucket's average is the
     incremental draw for that equipment mode.
  3. Separately, walk the hvac rows in time order: each row's incremental load (its
     own bucket's delta, not the aggregate average -- avoids overweighting outliers)
     times its interval to the next row = an incremental kWh slice, priced at the real
     tariff rate/label active at that moment. Summed by TOU label, this gives $ spent
     on HVAC broken down by on-peak/mid-peak/off-peak, not just a single total.

CAVEAT (be upfront about this if asked "how accurate is this"): this is an AVERAGE-
DELTA estimate over many samples, not a controlled experiment -- unrelated house loads
(cooking, laundry, EV charging...) add noise to both the "off" baseline and the "on"
buckets. It gets more reliable with more samples (the noise averages out), and n_* counts
are always reported so low-confidence periods are visible, not hidden behind a single
number.
"""
from __future__ import annotations
import argparse, bisect, os
from solar_follower.common import db as _db
from solar_follower.common.env import repo_root
from solar_follower.common.rateplan import load_tariff


def _joined_rows(con, start_ts: int, end_ts: int) -> list:
    """hvac rows in [start_ts, end_ts], each with the nearest samples.load_w attached.

    Done in Python (fetch both series, bisect for nearest ts) rather than a single
    correlated SQL subquery -- SQLite does not support referencing the outer row's
    column inside a subquery's ORDER BY (only WHERE), confirmed by testing."""
    hvac_rows = con.execute("SELECT ts, heat_on, cool_on, fan_on FROM hvac "
                            "WHERE ok = 1 AND ts BETWEEN ? AND ? ORDER BY ts",
                            (start_ts, end_ts)).fetchall()
    sample_rows = con.execute("SELECT ts, load_w FROM samples "
                              "WHERE ok = 1 AND load_w IS NOT NULL ORDER BY ts").fetchall()
    sample_ts = [r["ts"] for r in sample_rows]
    out = []
    for h in hvac_rows:
        load_w = None
        if sample_ts:
            i = bisect.bisect_left(sample_ts, h["ts"])
            candidates = [j for j in (i - 1, i) if 0 <= j < len(sample_ts)]
            best = min(candidates, key=lambda j: abs(sample_ts[j] - h["ts"]))
            load_w = sample_rows[best]["load_w"]
        out.append({"ts": h["ts"], "heat_on": h["heat_on"], "cool_on": h["cool_on"],
                   "fan_on": h["fan_on"], "load_w": load_w})
    return out


def _bucket(row) -> str:
    if row["cool_on"]:
        return "cool"
    if row["heat_on"]:
        return "heat"
    if row["fan_on"]:
        return "fan_only"
    return "off"


def load_deltas(con, start_ts: int = 0, end_ts: int = 2 ** 31) -> dict:
    """{'off': {'avg_w', 'n'}, 'cool': {...}, 'heat': {...}, 'fan_only': {...},
        'delta_w': {'cool':..., 'heat':..., 'fan_only':...}}
    delta_w is None for a bucket with zero samples (not zero cost -- unknown)."""
    sums = {k: 0.0 for k in ("off", "cool", "heat", "fan_only")}
    counts = {k: 0 for k in sums}
    for r in _joined_rows(con, start_ts, end_ts):
        if r["load_w"] is None:
            continue
        b = _bucket(r)
        sums[b] += r["load_w"]
        counts[b] += 1
    avg = {k: (sums[k] / counts[k] if counts[k] else None) for k in sums}
    off = avg["off"]
    delta = {k: (avg[k] - off if avg[k] is not None and off is not None else None)
            for k in ("cool", "heat", "fan_only")}
    return {**{k: {"avg_w": avg[k], "n": counts[k]} for k in sums}, "delta_w": delta}


def estimate_cost(con, tariff, start_ts: int = 0, end_ts: int = 2 ** 31,
                  cap_gap_s: int = 900) -> dict:
    """$/kWh cost attributable to HVAC, by TOU label, over [start_ts, end_ts].
    Uses each bucket's OWN average delta (from load_deltas) for every interval in that
    bucket -- not a per-row instantaneous delta, which would be dominated by noise.
    cap_gap_s bounds a single interval's duration so a logger outage/gap isn't
    misattributed as hours of continuous HVAC runtime."""
    import datetime as _dt
    deltas = load_deltas(con, start_ts, end_ts)["delta_w"]
    rows = _joined_rows(con, start_ts, end_ts)
    kwh_by_label: dict = {}
    kwh_by_mode = {"cool": 0.0, "heat": 0.0, "fan_only": 0.0}
    for i, r in enumerate(rows[:-1]):
        b = _bucket(r)
        if b == "off" or deltas.get(b) is None:
            continue
        dt_h = min(rows[i + 1]["ts"] - r["ts"], cap_gap_s) / 3600.0
        kwh = deltas[b] * dt_h / 1000.0
        if kwh <= 0:
            continue
        when = _dt.datetime.fromtimestamp(r["ts"])
        w = tariff.window_at(when) if tariff else None
        label = w.label if w else "unknown"
        price = tariff.import_price(when) if tariff else 0.0
        kwh_by_label[label] = kwh_by_label.get(label, 0.0) + kwh
        kwh_by_mode[b] += kwh
        kwh_by_label.setdefault("_cost_" + label, 0.0)
        kwh_by_label["_cost_" + label] += kwh * price
    cost_by_label = {k[len("_cost_"):]: round(v, 2) for k, v in kwh_by_label.items()
                     if k.startswith("_cost_")}
    kwh_only = {k: round(v, 2) for k, v in kwh_by_label.items() if not k.startswith("_cost_")}
    return {
        "kwh_by_label": kwh_only,
        "cost_by_label": cost_by_label,
        "total_kwh": round(sum(kwh_only.values()), 2),
        "total_cost": round(sum(cost_by_label.values()), 2),
        "kwh_by_mode": {k: round(v, 2) for k, v in kwh_by_mode.items()},
        "deltas_used_w": deltas,
    }


def format_report(deltas: dict, cost: dict, days: float) -> str:
    lines = [f"HVAC cost estimate ({days:.1f} day(s) of logged data)", ""]
    lines.append("Incremental load vs equipment fully OFF (n = sample count):")
    off = deltas["off"]
    lines.append(f"  off baseline: {off['avg_w']:.0f}W (n={off['n']})" if off["avg_w"] is not None
                else "  off baseline: no samples")
    for mode in ("cool", "heat", "fan_only"):
        b = deltas[mode]
        d = deltas["delta_w"][mode]
        if b["n"] == 0:
            lines.append(f"  {mode}: no samples")
        elif d is None:
            lines.append(f"  {mode}: {b['avg_w']:.0f}W avg (n={b['n']}) -- no off baseline to compare")
        else:
            lines.append(f"  {mode}: +{d:.0f}W incremental (n={b['n']})")
    lines.append("")
    lines.append(f"Total HVAC energy: {cost['total_kwh']} kWh  ->  ${cost['total_cost']}")
    for label, kwh in cost["kwh_by_label"].items():
        lines.append(f"  {label}: {kwh} kWh -> ${cost['cost_by_label'].get(label, 0.0)}")
    lines.append("")
    lines.append("By mode: " + ", ".join(f"{m}={kwh}kWh" for m, kwh in cost["kwh_by_mode"].items()))
    if off.get("n", 0) < 20 or sum(deltas[m]["n"] for m in ("cool", "heat")) < 20:
        lines.append("")
        lines.append("NOTE: sample counts are still low -- treat this as a rough first "
                     "read, not a final number. Accuracy improves as more days log.")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Empirical HVAC cost estimate from logged data")
    ap.add_argument("--db", default=_db.DEFAULT_DB)
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--days", type=float, default=None, help="only the last N days (default: all logged)")
    args = ap.parse_args()

    con = _db.connect(args.db)
    tariff = load_tariff(args.rate) if os.path.exists(args.rate) else None
    end_ts = 2 ** 31
    if args.days:
        import time
        start_ts = int(time.time() - args.days * 86400)
    else:
        row = con.execute("SELECT min(ts) AS mn FROM hvac WHERE ok=1").fetchone()
        start_ts = row["mn"] or 0
    row = con.execute("SELECT min(ts) mn, max(ts) mx FROM hvac WHERE ok=1 AND ts >= ?",
                      (start_ts,)).fetchone()
    days = ((row["mx"] - row["mn"]) / 86400.0) if row["mn"] and row["mx"] else 0.0

    deltas = load_deltas(con, start_ts, end_ts)
    cost = estimate_cost(con, tariff, start_ts, end_ts)
    print(format_report(deltas, cost, days))


if __name__ == "__main__":
    main()
