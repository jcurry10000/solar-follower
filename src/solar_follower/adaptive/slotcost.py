#!/usr/bin/env python3
"""Does a timer-slot write cost output? Scored from every write we have actually made.


    python3 tools/write_cost.py --days 3
    python3 tools/write_cost.py --days 1 --verbose

WHY THIS EXISTS. `setDeviceConfig` (Cmd 0x82) costs 10-20 s of output every time -- that
is measured, and `config_delta()` exists to stop the controller paying it on every tick.
The whole case for using timer slots as a CONTROL lever rests on Cmd 0x87/0x88 not
behaving that way, and the evidence for that was one session: a Modify that changed
EndTime but not Power, followed by 35 consecutive samples with the battery flat at
+252 W and the grid at 21-53 W.

That is one sample for a lever that may be asked to carry about 45 writes a night. This tool turns every write
the controller has logged into another sample of the same experiment, so the answer comes
from production rather than from another special session.

HOW A DROPOUT IS TOLD FROM A RETARGET. A modify is SUPPOSED to change the output, so
"battery_w moved" proves nothing. What a setDeviceConfig-style dropout looks like is the
battery going to roughly ZERO and the grid stepping up to carry the house for a few
samples, then coming back. So a write is scored as a dropout only when, in the window
after it, the battery falls below DROPOUT_FRAC of the SMALLER of its old and new targets
-- a level neither the old slot nor the new one can explain -- and it is scored against
`grid_w` rising by a comparable amount, so a compressor stopping is not read as a dropout.

THE CLEANEST SAMPLES ARE THE RENEWALS. A renewal is a Modify that moves EndTime and
leaves Power alone -- exactly that experiment, and the follower makes dozens a
night. They are reported separately, and they are the line to read first.

Lives in src/ rather than in the tool that prints it, because the daily digest asks the
same question every morning and a second copy of this scoring would be the one that
drifted. `tools/write_cost.py` is a CLI over it.
"""
from __future__ import annotations
import datetime as _dt

from solar_follower.common import db as _db

BEFORE_S = 60            # baseline window ending just before the write
GUARD_S = 5              # ignore the samples either side of the write itself
AFTER_S = 60             # a setDeviceConfig dropout is 10-20 s; the window is wider
                         # than that on purpose, because the verdict is taken from the
                         # MINIMUM inside it rather than from its mean -- at 15 s
                         # sampling a 25 s window held one or two rows and half of the
                         # real writes came back unjudgeable.
DROPOUT_FRAC = 0.35      # below this share of the expected setpoint = not a retarget
MIN_EXPECT_W = 150.0     # too small to tell a dropout from noise. Was 300, which threw
                         # away most of a real night: on the installation this was tuned on the overnight
                         # baseline runs 80-250 W, so nearly every follower modify sat under it and n
                         # stayed at single digits. The dropout test needs BOTH a battery
                         # under 0.35x the setpoint AND a grid rise over 0.5x it, so at
                         # 200 W that is "battery below 70 W while the grid climbs 100 W"
                         # -- well clear of the ~40 W noise on these readings.
TABLES = ("prepos_log", "follow_log")


def _rows(con, t0, t1, with_solar=False):
    """Samples in [t0, t1]. With `with_solar`, the `batt_w` column carries the unit's whole
    output, battery plus array, which is what an export slot's setpoint is met from."""
    # A sample with no array reading cannot say what the unit put out, so it is left out
    # rather than read as an array at 0 W (which would score a false dropout).
    out, need = (("batt_w + solar_w", " AND solar_w IS NOT NULL") if with_solar
                 else ("batt_w", ""))
    return con.execute(
        f"SELECT ts, {out} AS batt_w, grid_w, load_w FROM samples WHERE ok=1 AND ts>=? "
        f"AND ts<=? AND batt_w IS NOT NULL{need} ORDER BY ts", (t0, t1)).fetchall()


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def writes(con, since_ts: int):
    """Every logged slot write, newest last, with the target it left in place."""
    out = []
    for table in TABLES:
        if not _db.has_table(con, table):
            continue
        held = {}
        for r in con.execute(f"SELECT ts, kind, watts, timer_id, live, ok, reason "
                             f"FROM {table} ORDER BY ts"):
            prev = held.get(r["timer_id"])
            if r["kind"] == "delete":
                held.pop(r["timer_id"], None)
            else:
                held[r["timer_id"]] = r["watts"]
            if r["ts"] >= since_ts:
                out.append({"table": table, "ts": r["ts"], "kind": r["kind"],
                            "old_w": prev, "new_w": r["watts"], "live": r["live"],
                            "ok": r["ok"], "reason": r["reason"]})
    return sorted(out, key=lambda d: d["ts"])


def _is_renewal(w) -> bool:
    """A write the EXPIRY asked for, not the target moving -- the clean write-cost test.

    Taken from the reason the module recorded rather than from old_w == new_w. Both slot
    writers recompute the setpoint on every write, so a renewal almost never carries a
    byte-identical wattage and that comparison matched nothing at all on the first live
    night (0 renewals out of 35 writes).
    """
    return str(w.get("reason") or "").startswith("renewing")


def _is_export(w) -> bool:
    """A write to an export slot, which has to be judged on the unit's whole output.

    An export slot runs with the pack full and the array producing, so the array supplies
    much of the slot's output and the battery supplies the rest. When the controller
    shrinks the 5000 W probe to the array's size, the battery is meant to go to about zero
    and the export is meant to fall, so the grid reading rises by the amount of export that
    stopped. Judged on the battery alone, that is exactly the shape score() calls a
    dropout: on one installation four such shrinks were scored as dropouts, and the daily
    report told the user to take the follower out of service. Judged on battery
    plus array, a real dropout (the unit's output collapsing while the grid picks up the
    house) is still caught. The follower records "export slot" in the reason of every
    write it makes to an export slot, including its renewals and its riding writes.
    """
    return "export slot" in str(w.get("reason") or "")


def score(con, w):
    """None when the write cannot be judged; else a dict with the verdict.

    A CREATE CAN NEVER BE JUDGED, and neither can a modify to a slot the unit was not
    already honouring. This is not fussiness -- it is the false positive that nearly took
    a working feature offline. On one installation the follower once created a
    1,901 W slot with the pack at 100% SoC and the array producing; the unit accepted it
    (Ret:0) and then delivered 11 W, and a second write 79 s later was ignored just the
    same. Scored naively that reads as "output collapsed right after a write", which is
    the exact signature being hunted -- but the output was never there to lose, and the
    cause was the unit declining the slot, not the write costing anything.

    So: the before-window must show the OLD setpoint actually being honoured. Then, and
    only then, does output disappearing after the write implicate the write.
    """
    if not w["live"] or w["kind"] == "delete":
        return None
    if w["kind"] == "create" or not w["old_w"]:
        return None                     # no established output, so nothing to lose
    # What the battery should be doing AFTER the write, whichever target is smaller --
    # a dropout has to undercut both to count.
    expect = min([x for x in (w["old_w"], w["new_w"]) if x] or [0])
    if expect < MIN_EXPECT_W:
        return None
    rows = _rows(con, w["ts"] - BEFORE_S, w["ts"] + AFTER_S, with_solar=_is_export(w))
    before = [r for r in rows if r["ts"] <= w["ts"] - GUARD_S]
    after = [r for r in rows if r["ts"] >= w["ts"] + GUARD_S]
    if len(before) < 2 or len(after) < 2:
        return None
    if _mean([r["batt_w"] for r in before]) < DROPOUT_FRAC * w["old_w"]:
        return None                     # the slot was being ignored before the write too
    b_batt, a_batt = _mean([r["batt_w"] for r in before]), _mean([r["batt_w"] for r in after])
    b_grid = _mean([r["grid_w"] for r in before])
    # The verdict is taken at the single worst sample, not at the window mean: a dropout
    # is 10-20 s inside a 60 s window, so a mean would dilute exactly the thing being
    # looked for. The grid is read AT THAT SAME SAMPLE, so a compressor stopping (battery
    # low, grid also low) cannot be mistaken for the unit dropping its output.
    worst = min(after, key=lambda r: r["batt_w"])
    floor_w = worst["batt_w"]
    d_grid = (worst["grid_w"] or 0.0) - (b_grid or 0.0)
    dropped = floor_w < DROPOUT_FRAC * expect and d_grid > 0.5 * expect
    return {"expect": expect, "b_batt": b_batt, "a_batt": a_batt, "floor": floor_w,
            "d_grid": d_grid, "dropout": dropped,
            "renewal": w["kind"] == "modify" and _is_renewal(w),
            "unexplained_w": max(0.0, ((b_batt or 0) - floor_w)
                                 - max(0.0, (w["old_w"] or 0) - (w["new_w"] or 0)))}



# What the write cost has to beat to matter. The follower's measured benefit on one
# installation was about 2 kWh per night; a lever costing more than about a tenth of that
# is one to stop using continuously. Below it, "not free" and
# "not worth doing anything about" are the same sentence.
MATERIAL_COST_PER_MONTH = 2.00
WRITES_PER_NIGHT = 45            # for projecting a per-write dip to a monthly figure
OFFPEAK_PRICE = 0.25             # $/kWh off-peak import price, all-in (adjust for your plan)
PEAK_PRICE = 0.60                # $/kWh in the peak window, where the prepos writes land
DROPOUT_RATE_ALARM = 0.10        # a share of writes dropping output that is an alarm by
                                 # itself, whatever the cost bound says. The cost bound
                                 # charges one 15 s sample per dip, so a dip on 30% of
                                 # writes still priced under the $2 limit; a lever that misbehaves that often
                                 # needs a human whatever it costs today.
DROPOUT_RATE_MIN_N = 20          # below this many judged writes a rate means little


def _price(w) -> float:
    return PEAK_PRICE if w.get("table") == "prepos_log" else OFFPEAK_PRICE


def cost_bound(rows, sample_s: float = 15.0):
    """Upper bound on what the writes cost: (kWh per write, $ per month).

    Deliberately an UPPER bound. The dip is visible in at most one sample and is gone by
    the next, so its true duration is somewhere between zero and one sample interval;
    charging it the full interval is the pessimistic reading. `unexplained_w` already has
    the part of the drop the new setpoint asked for subtracted, so what is left is the
    write's own doing. A pre-positioning write lands in the peak and is priced at the peak
    rate; every other write at the off-peak rate.
    """
    if not rows:
        return 0.0, 0.0
    kwh = [s["unexplained_w"] * sample_s / 3600.0 / 1000.0 for _w, s in rows]
    usd = [k * _price(w) for k, (w, _s) in zip(kwh, rows)]
    per_write_kwh = sum(kwh) / len(rows)
    return per_write_kwh, sum(usd) / len(rows) * WRITES_PER_NIGHT * 30


def is_material(rows) -> bool:
    """True when the upper bound on the writes' cost is over MATERIAL_COST_PER_MONTH."""
    return cost_bound(rows)[1] > MATERIAL_COST_PER_MONTH


def alarm(judged: int, drops: int, rows):
    """(raise_alarm, why). The verdict both the daily report and tools/write_cost.py print.

    It lives here so the two cannot disagree. They once disagreed: the tool judged
    three days negligible at a few cents a month, while the report raised an alarm because
    the dropout count was above zero. The alarm is raised when the cost bound is material, or
    when the share of judged writes that dropped output passes DROPOUT_RATE_ALARM.
    """
    _per_write, per_month = cost_bound(rows)
    if is_material(rows):
        return True, (f"up to ${per_month:.2f}/month, over the "
                      f"${MATERIAL_COST_PER_MONTH:.2f} limit")
    if judged >= DROPOUT_RATE_MIN_N and drops / judged > DROPOUT_RATE_ALARM:
        return True, (f"{drops} of {judged} writes ({drops / judged:.0%}) dropped output, "
                      f"over the {DROPOUT_RATE_ALARM:.0%} limit, although they cost at most "
                      f"${per_month:.2f}/month")
    return False, f"at most ${per_month:.2f}/month"


def summarise(con, days: int = 3):
    """(judged, dropouts, renewals, renewal_dropouts, skipped, rows) over `days`."""
    since = int((_dt.datetime.now() - _dt.timedelta(days=days)).timestamp())
    judged = drops = renewals = renewal_drops = skipped = 0
    out = []
    for w in writes(con, since):
        s = score(con, w)
        if s is None:
            skipped += 1
            continue
        judged += 1
        drops += bool(s["dropout"])
        if s["renewal"]:
            renewals += 1
            renewal_drops += bool(s["dropout"])
        out.append((w, s))
    return judged, drops, renewals, renewal_drops, skipped, out
