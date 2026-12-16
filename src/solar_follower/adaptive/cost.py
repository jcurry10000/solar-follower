#!/usr/bin/env python3
"""
Billing estimator + post-fact reconciliation.

Estimate an electricity bill from time-series import/export (either logged samples or
a simulated strategy path), score it against a Tariff, then compare to a REAL bill
total and refine a calibration so future estimates get more accurate as bills arrive.

Bill model (a time-of-use bill with net-billing export credit):
    import energy = sum over windows of import_kWh * (window import price + nbc)
    fixed         = days * fixed_daily
    export credit = sum over windows of export_kWh * window export price   (net billing)
    subtotal      = import energy + fixed - export credit - monthly_credit
    total         = subtotal * (1 + tax_frac)
"""
from __future__ import annotations
import datetime as _dt, json, os, sqlite3, tempfile
from dataclasses import dataclass, field, asdict

from solar_follower.common.rateplan import Tariff, load_tariff
from solar_follower.common.env import repo_root
from solar_follower.common.env import default_db_path


@dataclass
class Buckets:
    """Import/export kWh accumulated per rate-window label.

    `import_kwh` / `export_kwh` are keyed by LABEL, for display. A label is not a price:
    "off-peak" can cost one price in summer and a different price in winter, and its export
    credit can differ between seasons too. So `add` also files every kWh under the price actually in force
    at its timestamp (`import_priced` / `export_priced`), and the bill is computed from
    those. Pricing by label alone took the first window carrying that label in ANY
    season, which billed every winter kWh at the summer rate.
    """
    import_kwh: dict = field(default_factory=dict)   # label -> kWh
    export_kwh: dict = field(default_factory=dict)
    days: float = 0.0
    import_priced: dict = field(default_factory=dict)   # (label, window $/kWh) -> kWh
    export_priced: dict = field(default_factory=dict)   # (label, credit $/kWh) -> kWh

    def add(self, tariff: Tariff, when: _dt.datetime, imp_kwh: float, exp_kwh: float):
        w = tariff.window_at(when)
        label = w.label if w else "off-peak"
        if imp_kwh:
            self.import_kwh[label] = self.import_kwh.get(label, 0.0) + imp_kwh
            k = (label, w.price if w else 0.0)
            self.import_priced[k] = self.import_priced.get(k, 0.0) + imp_kwh
        if exp_kwh:
            self.export_kwh[label] = self.export_kwh.get(label, 0.0) + exp_kwh
            k = (label, tariff.export_price(when))
            self.export_priced[k] = self.export_priced.get(k, 0.0) + exp_kwh

    def merge(self, other: "Buckets") -> None:
        """Fold another Buckets' energy into this one (`days` is left to the caller)."""
        for mine, theirs in ((self.import_kwh, other.import_kwh),
                             (self.export_kwh, other.export_kwh),
                             (self.import_priced, other.import_priced),
                             (self.export_priced, other.export_priced)):
            for k, kwh in theirs.items():
                mine[k] = mine.get(k, 0.0) + kwh


def _win_price(tariff: Tariff, label: str, kind: str) -> float:
    """A window price for a bare label: the first matching window in any season.

    Only for kWh that carry no timestamp -- a Buckets filled in by hand from a paper
    bill's label totals. Everything that came through Buckets.add is priced by
    _priced_lines from the price in force when it was used."""
    for s in tariff.seasons:
        for w in s.windows:
            if w.label == label:
                if kind == "import":
                    return w.price
                return w.export_price if w.export_price is not None else (tariff.export_credit_blended or 0.0)
    return 0.0


def _priced_lines(tariff: Tariff, b: Buckets, kind: str) -> dict:
    """{label: $} for one side of the bill, before calibration scale and tax.

    Imports carry the window price plus the non-bypassable adder, exports the window
    credit -- the same two numbers Tariff.import_price / export_price return, which is
    what price_trace uses, so ACTUAL and the simulated strategies are priced alike on
    both sides of a season boundary. Any kWh present under a label but not under a price
    (a hand-built Buckets) falls back to _win_price."""
    by_label = b.import_kwh if kind == "import" else b.export_kwh
    priced = b.import_priced if kind == "import" else b.export_priced
    adder = tariff.nbc_per_kwh if kind == "import" else 0.0
    out: dict = {}
    seen: dict = {}
    for (label, price), kwh in priced.items():
        out[label] = out.get(label, 0.0) + kwh * (price + adder)
        seen[label] = seen.get(label, 0.0) + kwh
    for label, kwh in by_label.items():
        rest = kwh - seen.get(label, 0.0)
        if abs(rest) > 1e-9:
            out[label] = out.get(label, 0.0) + rest * (_win_price(tariff, label, kind) + adder)
        else:
            out.setdefault(label, 0.0)
    return out


def estimate_bill(tariff: Tariff, b: Buckets, calib: dict | None = None) -> dict:
    """Return a line-item bill estimate from bucketed import/export kWh.
    `calib` may carry {"export_scale": x, "import_scale": y} learned from reconciliation."""
    calib = calib or {}
    imp_scale = calib.get("import_scale", 1.0)
    exp_scale = calib.get("export_scale", 1.0)
    total_import_kwh = sum(b.import_kwh.values())
    energy = 0.0
    lines = {"import_energy": {}, "export_credit": {}}
    for label, dollars in _priced_lines(tariff, b, "import").items():
        c = dollars * imp_scale
        energy += c
        lines["import_energy"][label] = round(c, 2)
    fixed = b.days * tariff.fixed_daily
    credit = 0.0
    for label, dollars in _priced_lines(tariff, b, "export").items():
        c = dollars * exp_scale
        credit += c
        lines["export_credit"][label] = round(-c, 2)
    monthly = tariff.monthly_credit * (b.days / 30.0)   # prorate flat monthly credit by days
    subtotal = energy + fixed - credit - monthly
    total = subtotal * (1.0 + tariff.tax_frac)
    return {
        "days": round(b.days, 1),
        "import_kwh": round(total_import_kwh, 1),
        "export_kwh": round(sum(b.export_kwh.values()), 1),
        "energy_import": round(energy, 2),
        "fixed": round(fixed, 2),
        "export_credit": round(-credit, 2),
        "monthly_credit": round(-monthly, 2),
        "subtotal": round(subtotal, 2),
        "tax": round(subtotal * tariff.tax_frac, 2),
        "total": round(total, 2),
        "lines": lines,
    }


def energy_only(tariff: Tariff, b: Buckets, calib: dict | None = None) -> float:
    """The ENERGY half of a bill: imports at window price + NBC, less export credits,
    grossed up by tax. No fixed daily charge, no flat monthly credit.

    This is the number a simulated strategy can be compared against, because it is what
    price_trace accumulates interval by interval. The fixed charge and the monthly credit
    are identical whatever the battery does, so folding them into one side of a
    comparison (as estimate_bill does, correctly, for a real bill) inflates the apparent
    saving by exactly that amount. Report them
    separately; never net them against a strategy.
    """
    calib = calib or {}
    imp_scale = calib.get("import_scale", 1.0)
    exp_scale = calib.get("export_scale", 1.0)
    gross = 1.0 + tariff.tax_frac
    total = (sum(_priced_lines(tariff, b, "import").values()) * imp_scale
             - sum(_priced_lines(tariff, b, "export").values()) * exp_scale)
    return total * gross


def price_trace(trace: list, tariff: Tariff, calib: dict | None = None) -> None:
    """Attach each interval's marginal ENERGY cost to a simulate.run() trace, in place.

    Priced exactly as estimate_bill prices energy -- import at the window price plus the
    non-bypassable adder, export at the window credit, grossed up by the utility tax.
    Fixed daily charges and the flat monthly credit are deliberately excluded: they are
    identical under every strategy, so including them would pad each strategy equally
    while adding nothing to the comparison.

    This exists so a CONTINUOUS multi-day run can still be attributed per day. The
    battery carries charge across midnight, so the simulation must not restart there --
    but the bill still wants day-level numbers, and summing per-interval cost is the only
    way to get both.
    """
    calib = calib or {}
    imp_scale = calib.get("import_scale", 1.0)
    exp_scale = calib.get("export_scale", 1.0)
    gross = 1.0 + tariff.tax_frac
    for r in trace:
        when = _dt.datetime.fromtimestamp(r["ts"])
        if r["grid_kwh"] >= 0:
            r["cost"] = round(r["grid_kwh"] * tariff.import_price(when) * imp_scale * gross, 6)
        else:
            r["cost"] = round(r["grid_kwh"] * tariff.export_price(when) * exp_scale * gross, 6)


def buckets_from_samples(db_path: str, tariff: Tariff, start_ts: int, end_ts: int) -> Buckets:
    """Integrate logged `samples` (grid_w) into per-window kWh over [start_ts, end_ts).
    grid_w > 0 = import from grid; grid_w < 0 = export to grid.

    Half-open: a span given as midnight-to-midnight used to take the sample stamped
    exactly on the closing midnight too, which belongs to the next day."""
    b = Buckets()
    con = sqlite3.connect(db_path)
    rows = con.execute(
        "SELECT ts, grid_w FROM samples WHERE ok=1 AND ts>=? AND ts<? ORDER BY ts",
        (start_ts, end_ts)).fetchall()
    con.close()
    prev_ts = None
    for ts, gw in rows:
        if gw is None:
            prev_ts = ts; continue
        dt_h = (ts - prev_ts) / 3600.0 if prev_ts is not None else 1 / 60.0
        dt_h = min(dt_h, 0.5)   # cap gaps so a logger outage doesn't distort energy
        when = _dt.datetime.fromtimestamp(ts)
        kwh = abs(gw) * dt_h / 1000.0
        b.add(tariff, when, kwh if gw > 0 else 0.0, kwh if gw < 0 else 0.0)
        prev_ts = ts
    if rows:
        b.days = (rows[-1][0] - rows[0][0]) / 86400.0
    return b


# ------------------------------------------------------------ reconciliation
def _calib_path() -> str:
    return os.path.join(repo_root(), "config", "rateplan.calib.json")


# The export credit is the least certain input under net billing, so reconciliation moves its
# scale -- but only when the credit is big enough to be what the miss is about, and
# never further than a factor of two either way. Unbounded, a $20 miss on a bill with a
# $1 export credit would set the scale to 0 (or to 20x), and that scale then multiplies
# every later estimate; the miss on such a bill is not about exports at all.
EXPORT_SCALE_MIN, EXPORT_SCALE_MAX = 0.5, 2.0
MIN_EXPORT_SHARE = 0.05         # export credit as a fraction of the bill


def write_json_atomic(path: str, obj) -> None:
    """Replace `path` with `obj` as JSON, all or nothing.

    Written to a temp file in the same directory, fsynced, then renamed over the target.
    `open(path, "w")` truncates first, so a power cut or a crash mid-write leaves an
    empty or half-written policy/calibration file, and that is the file the services
    read when they next start."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:                                    # make the rename itself durable
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def reconcile(estimate: dict, actual_total: float, note: str = "") -> dict:
    """Compare an estimate to a real bill total; return the delta and an updated
    export_scale calibration (export credit is the least-certain input under net billing).
    Persists a rolling calibration to config/rateplan.calib.json.

    The scale is left alone when the export credit is under MIN_EXPORT_SHARE of the bill,
    and is otherwise clamped to [EXPORT_SCALE_MIN, EXPORT_SCALE_MAX]; either way the
    history row says what happened."""
    est = estimate["total"]
    delta = round(actual_total - est, 2)
    # Attribute the miss to the export credit (the hourly-ACC uncertainty): the credit
    # that would have closed the gap. actual = subtotal_wo_credit*(1+tax) - credit*(1+tax)
    path = _calib_path()
    calib = {"export_scale": 1.0, "import_scale": 1.0, "history": []}
    if os.path.exists(path):
        with open(path) as f:
            calib = json.load(f)
    tax = 0.0
    # recover tax fraction from the estimate (tax / subtotal)
    if estimate["subtotal"]:
        tax = estimate["tax"] / estimate["subtotal"]
    credit_now = -estimate["export_credit"]            # positive $ of credit applied
    old_scale = calib.get("export_scale", 1.0)
    new_scale, skipped = old_scale, None
    bill = max(abs(actual_total), abs(est))
    if credit_now <= 0 or not (1 + tax):
        skipped = "no export credit in the estimate"
    elif credit_now < MIN_EXPORT_SHARE * bill:
        skipped = (f"export credit ${credit_now:.2f} is under "
                   f"{MIN_EXPORT_SHARE * 100:.0f}% of the ${bill:.2f} bill")
    else:
        # solve for the credit that closes the gap:
        #   est + (credit_now - credit_new)*(1+tax) = actual
        credit_new = credit_now - delta / (1 + tax)
        raw_scale = credit_new / credit_now * old_scale
        new_scale = round(max(EXPORT_SCALE_MIN, min(EXPORT_SCALE_MAX, raw_scale)), 4)
    entry = {"note": note, "estimate": est, "actual": actual_total,
             "delta": delta, "export_scale": new_scale}
    if skipped:
        entry["skipped"] = skipped
    calib.setdefault("history", []).append(entry)
    calib["export_scale"] = new_scale
    write_json_atomic(path, calib)
    return {"estimate": est, "actual": actual_total, "delta": delta,
            "pct_off": round(100 * delta / actual_total, 1) if actual_total else None,
            "new_export_scale": new_scale, "skipped": skipped, "calib_path": path}


def load_calib() -> dict:
    path = _calib_path()
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Estimate/reconcile the electricity bill from logged data")
    ap.add_argument("--db", default=default_db_path())
    ap.add_argument("--rate", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--start", help="YYYY-MM-DD (billing period start)")
    ap.add_argument("--end", help="YYYY-MM-DD (billing period end)")
    ap.add_argument("--actual", type=float, help="actual bill total $ to reconcile against")
    args = ap.parse_args()
    tariff = load_tariff(args.rate)
    def ts(s, endday=False):
        d = _dt.datetime.strptime(s, "%Y-%m-%d")
        return int((d + (_dt.timedelta(days=1) if endday else _dt.timedelta())).timestamp())
    start = ts(args.start) if args.start else 0
    end = ts(args.end, True) if args.end else 2 ** 31
    b = buckets_from_samples(args.db, tariff, start, end)
    est = estimate_bill(tariff, b, load_calib())
    print(json.dumps(est, indent=2))
    if args.actual is not None:
        print("RECONCILE:", json.dumps(reconcile(est, args.actual), indent=2))


if __name__ == "__main__":
    main()
