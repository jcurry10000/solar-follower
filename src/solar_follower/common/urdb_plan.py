#!/usr/bin/env python3
"""
Acquire TOU TIMING (peak/off-peak windows, seasons, weekday/weekend structure) from
NREL's OpenEI Utility Rate Database (URDB) -- the authoritative, versioned, per-utility
source -- instead of hand-transcribing it from a bill or a plan's marketing page. Hand
transcription is error-prone: for example, a plan whose on-peak period applies seven days
a week is easily encoded with weekends flagged off-peak. URDB covers about 3,700 US
utilities and is updated annually by NREL: https://openei.org/wiki/Utility_Rate_Database

NO SIGNUP, NO API KEY, by default: OpenEI publishes the WHOLE database as a plain,
anonymous file download (no authentication was needed when this was written):
    https://apps.openei.org/USURDB/download/usurdb.json.gz   (~15MB compressed)
This tool downloads/caches that file once and searches/reads it locally -- a new
user never signs up for anything. The per-rate live API (which DOES need a
free key) is kept as an optional `--live` path only for someone who wants the freshest
single record without the ~15MB bulk download; it is NOT the default.

What URDB gives us (authoritative, per-utility, stays current):
  - which hours are which TOU period, per month, weekday vs weekend
  - the utility's own energy rate for each period (its DELIVERY/bundled rate)

What URDB does NOT give us -- stays in config/rateplan.overrides.json, user-supplied:
  - Retail-choice or community-aggregation GENERATION rates -- common wherever a
    jurisdiction lets a municipality or a competitive supplier bill generation
    separately from the utility's delivery charge. Billed alongside the utility's
    delivery TOU periods, but priced on the supplier's OWN schedule, which can
    differ from the utility's own weekday/weekend split even at the same hours. See
    apply_generation_overlay().
  - fixed daily charges, non-bypassable charges, taxes, monthly credits, net-metering or net-billing export
    credits -- vary by rider/program; best taken from an actual bill.

This is meant to be a ONE-TIME setup step per site, done at commissioning and revisited
only in the rare event the rate plan itself changes (most utilities restrict how often
you can switch plans anyway):

  step 1, find your rate id (downloads/caches the bulk DB on first use, no signup):
      python3 -m solar_follower.common.urdb_plan --search "<utility name>"
  step 2, fetch + merge + preview (compare against a real bill before trusting it):
      python3 -m solar_follower.common.urdb_plan --rate-id <ID_FROM_STEP_1> --dry-run
  step 3, once it matches your bill, drop --dry-run to write config/rateplan.json.

Every downstream consumer (solar_follower.common.rateplan.load_tariff, the adaptive engine,
the backtest) is UNCHANGED by this tool -- it only ever emits the same config/
rateplan.json shape that was previously hand-written.

Note: the bulk file is ~15MB compressed / ~180MB parsed as JSON -- fine on a normal
dev machine, but this is a manual, occasional tool, never meant to run on a
memory-constrained device like a Raspberry Pi.
"""
from __future__ import annotations
import argparse, calendar, gzip, json, os, urllib.parse, urllib.request
from solar_follower.common.env import repo_root

BULK_JSON_URL = "https://apps.openei.org/USURDB/download/usurdb.json.gz"
DEFAULT_BULK_CACHE = os.path.join(repo_root(), "config", ".urdb_bulk_cache.json.gz")
URDB_API = "https://api.openei.org/utility_rates"   # optional --live path only
_REF_YEAR = 2001  # non-leap reference year, only used for month-length lookups


# ---------------------------------------------------------------- bulk (no key) path
def download_bulk_db(dest: str | None = None, force: bool = False) -> str:
    """Download+cache the whole URDB export (no API key). Returns the local .gz path.
    Skips the download if `dest` already exists, unless force=True."""
    dest = dest or DEFAULT_BULK_CACHE
    if os.path.exists(dest) and not force:
        return dest
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    print(f"[urdb] downloading {BULK_JSON_URL} -> {dest} (one-time, ~15MB)...")
    tmp = dest + ".part"
    with urllib.request.urlopen(BULK_JSON_URL, timeout=60) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    os.replace(tmp, dest)
    print(f"[urdb] cached -> {dest} ({os.path.getsize(dest) / 1e6:.1f} MB)")
    return dest


def _bulk_record_to_urdb_shape(rec: dict) -> dict:
    """Normalize one record from the bulk usurdb.json(.gz) export into the same shape
    fetch_urdb_rate() returns from the live single-rate API -- lowercase keys, tiers
    unwrapped from their "energyRateTiers" wrapper, plain string id (the bulk file
    nests it as Mongo-style {"$oid": "..."}) -- so parse_urdb_timing() works unchanged
    on either source."""
    oid = rec.get("_id")
    rate_id = oid.get("$oid") if isinstance(oid, dict) else oid
    structure = [p.get("energyRateTiers", []) if isinstance(p, dict) else p
                for p in (rec.get("energyRateStrux") or [])]
    return {
        "label": rate_id,
        "name": rec.get("rateName"),
        "utility": rec.get("utilityName"),
        "sector": rec.get("sector"),
        "approved": rec.get("approved"),
        "energyratestructure": structure,
        "energyweekdayschedule": rec.get("energyWeekdaySched") or [],
        "energyweekendschedule": rec.get("energyWeekendSched") or [],
    }


def load_bulk_db(path: str | None = None) -> list:
    """Load+normalize every record from a cached bulk .gz (or plain .json) file."""
    path = path or DEFAULT_BULK_CACHE
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    return [_bulk_record_to_urdb_shape(r) for r in raw]


def search_bulk(records: list, utility: str | None = None, sector: str = "Residential",
                name_contains: str | None = None, limit: int = 20) -> list:
    """Filter normalized bulk records by utility name (substring, case-insensitive),
    sector, and optionally a rate-name substring (e.g. "<plan name>") to narrow further
    when a utility has many plans."""
    out = []
    ul = (utility or "").lower()
    nl = (name_contains or "").lower()
    for r in records:
        if sector and (r.get("sector") or "") != sector:
            continue
        if ul and ul not in (r.get("utility") or "").lower():
            continue
        if nl and nl not in (r.get("name") or "").lower():
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


def fetch_bulk_rate(records: list, rate_id: str) -> dict:
    for r in records:
        if r.get("label") == rate_id:
            return r
    raise RuntimeError(f"rate id {rate_id!r} not found in the bulk database")


# ---------------------------------------------------------- optional live API path
def fetch_urdb_rate(rate_id: str, api_key: str) -> dict:
    """GET one rate's full detail from the LIVE URDB API (needs a free key). Only
    used with --live; the default path is the no-key bulk download above."""
    q = urllib.parse.urlencode({
        "version": "latest", "format": "json", "api_key": api_key,
        "getpage": rate_id, "detail": "full",
    })
    with urllib.request.urlopen(f"{URDB_API}?{q}", timeout=15) as r:
        data = json.load(r)
    items = data.get("items") or []
    if not items:
        raise RuntimeError(f"URDB returned no rate for id={rate_id}: {data}")
    return items[0]


def search_urdb_rates(api_key: str, utility: str | None = None, address: str | None = None,
                      sector: str = "Residential", limit: int = 20) -> list:
    """LIVE API search (needs a free key) -- supports --address geocoding, which the
    offline bulk file cannot. Returns URDB's raw item list."""
    params = {"version": "latest", "format": "json", "api_key": api_key,
             "sector": sector, "limit": limit, "detail": "minimal"}
    if utility:
        params["ratesforutility"] = utility
    if address:
        params["address"] = address
    if not utility and not address:
        raise ValueError("search needs a utility name and/or --address")
    q = urllib.parse.urlencode(params)
    with urllib.request.urlopen(f"{URDB_API}?{q}", timeout=15) as r:
        data = json.load(r)
    return data.get("items") or []


def format_search_results(items: list) -> str:
    if not items:
        return ("no rates found -- try a broader/different utility name, add "
                "--rate-name to narrow instead of widen, or (--live only) --address")
    lines = [f"found {len(items)} candidate(s) -- pick the one matching your actual "
            f"plan name and pass its id as --rate-id:", ""]
    for it in items:
        status = "current" if not it.get("enddate") else f"ended {it['enddate']}"
        default = " [utility's default residential rate]" if it.get("is_default") else ""
        lines.append(f"  --rate-id {it.get('label')}\n"
                     f"      {it.get('utility', '?')} / {it.get('name', '?')} "
                     f"[{status}]{default}")
    return "\n".join(lines)


# ---------------------------------------------------------------- shared parsing
def _collapse_hours(day_schedule: list) -> list:
    """24 period-indices (one per hour) -> [(start_h, end_h, period_idx), ...] runs."""
    out = []
    start, cur = 0, day_schedule[0]
    for h in range(1, 24):
        if day_schedule[h] != cur:
            out.append((start, h, cur))
            start, cur = h, day_schedule[h]
    out.append((start, 24, cur))
    return out


def _period_price(rate_structure: list, period_idx: int) -> float:
    tiers = rate_structure[period_idx]
    if len(tiers) > 1:
        print(f"   [urdb] WARNING: period {period_idx} has {len(tiers)} tiers "
              f"(tiered/inclining-block pricing) -- using tier 0 only; this project "
              f"doesn't model usage tiers.")
    t = tiers[0]
    return t.get("rate", 0.0) + t.get("adj", 0.0)


def _label_periods(prices_by_period: dict) -> dict:
    """Rank a season's distinct period prices -> {period_idx: (label, peak_bool)}.
    No canonical "on/mid/off-peak" label exists in URDB, so: the single most expensive
    period is "on-peak"; the cheapest is "off-peak"; anything strictly between is
    "mid-peak" and STILL flagged peak=True -- a mid-peak period is materially more
    expensive than genuine off-peak, and dispatch strategies should treat it as worth
    avoiding, not as ordinary off-peak."""
    if not prices_by_period:
        return {}
    lo, hi = min(prices_by_period.values()), max(prices_by_period.values())
    if hi - lo < 1e-9:   # flat rate, no real TOU distinction -> not "peak" at all
        return {idx: ("off-peak", False) for idx in prices_by_period}
    out = {}
    for idx, price in prices_by_period.items():
        if price >= hi - 1e-9:
            out[idx] = ("on-peak", True)
        elif price <= lo + 1e-9:
            out[idx] = ("off-peak", False)
        else:
            out[idx] = ("mid-peak", True)
    return out


def _month_end(month0: int) -> int:
    """0-indexed month -> its last day-of-month (non-leap reference year)."""
    return calendar.monthrange(_REF_YEAR, month0 + 1)[1]


def parse_urdb_timing(raw: dict) -> list:
    """Raw URDB rate detail (from either source, once normalized to the same shape)
    -> list of season dicts {name, from, to, windows[...]}.

    Groups the 12 months by identical (weekday, weekend) schedule into contiguous
    seasons (handling a year-end wrap, e.g. winter Oct-May), collapses each day-type's
    24 hourly period-indices into windows, and merges a weekday+weekend window pair
    into one "days":"all" window when their (start_h, end_h, price) agree -- matching
    the hand-written config's existing style, and keeping them SEPARATE (two windows,
    e.g. "weekday" on-peak + "weekend" mid-peak) whenever the utility's own price
    genuinely differs by day-type at the same hours.
    """
    wk_sched = raw.get("energyweekdayschedule") or []
    we_sched = raw.get("energyweekendschedule") or []
    structure = raw.get("energyratestructure") or []
    if not (wk_sched and we_sched and structure):
        raise ValueError("URDB rate has no usable energyratestructure/schedule "
                         "(demand-only or flat rate? not a TOU plan this tool handles)")

    sigs = [tuple(wk_sched[m]) + tuple(we_sched[m]) for m in range(12)]
    seasons = []
    i = 0
    while i < 12:
        j = i
        while j + 1 < 12 and sigs[j + 1] == sigs[i]:
            j += 1
        seasons.append((i, j))
        i = j + 1
    if len(seasons) > 1 and sigs[seasons[-1][0]] == sigs[seasons[0][0]]:
        last = seasons.pop()
        seasons[0] = (last[0], seasons[0][1])   # wrap: e.g. winter Oct..May

    out = []
    for si, (a, b) in enumerate(seasons):
        wk_periods, we_periods = list(wk_sched[a]), list(we_sched[a])
        prices = {p: _period_price(structure, p) for p in set(wk_periods) | set(we_periods)}
        labels = _label_periods(prices)

        wk_runs = _collapse_hours(wk_periods)
        we_runs_left = _collapse_hours(we_periods)
        windows = []
        for (sh, eh, p) in wk_runs:
            label, peak = labels[p]
            price = prices[p]
            match = next((r for r in we_runs_left if r[0] == sh and r[1] == eh
                         and abs(prices[r[2]] - price) < 1e-9), None)
            days = "all" if match else "weekday"
            if match:
                we_runs_left.remove(match)
            windows.append({"start_h": sh, "end_h": eh, "days": days,
                            "price": round(price, 5), "label": label, "peak": peak})
        for (sh, eh, p) in we_runs_left:
            label, peak = labels[p]
            windows.append({"start_h": sh, "end_h": eh, "days": "weekend",
                            "price": round(prices[p], 5), "label": label, "peak": peak})
        windows.sort(key=lambda w: (w["start_h"], w["days"]))

        name = f"season{si + 1}" if len(seasons) > 1 else "annual"
        out.append({"name": name,
                    "from": f"{a + 1:02d}-01",
                    "to": f"{b + 1:02d}-{_month_end(b):02d}",
                    "windows": windows})
    return out


def apply_generation_overlay(seasons: list, overlay: dict | None) -> list:
    """Add a retail-choice or community-aggregation GENERATION rate on top of each window's utility
    delivery price, matched by the window's `label` (+ optionally day-type). This
    models community-aggregation and competitive-supplier generation charges (found in
    several regions), where the utility bills delivery on its own TOU schedule
    but a separate generation supplier bills the SAME hours on ITS OWN (sometimes
    different) day-type pricing.

    overlay shape: {"by_label": {"on-peak": {"weekday": 0.10, "weekend": 0.05},
                                  "mid-peak": 0.05, "off-peak": 0.02}}
    A plain number applies to both weekday and weekend; a dict lets them differ.
    """
    if not overlay or not overlay.get("by_label"):
        return seasons
    by_label = overlay["by_label"]
    out = []
    for s in seasons:
        wins = []
        for w in s["windows"]:
            add = by_label.get(w["label"], 0.0)
            if isinstance(add, dict):
                day_type = "weekend" if w["days"] == "weekend" else "weekday"
                add = add.get(day_type, add.get("weekday", 0.0))
            w = dict(w)
            w["price"] = round(w["price"] + add, 5)
            wins.append(w)
        out.append({**s, "windows": wins})
    return out


def build_rateplan_json(seasons: list, meta: dict) -> dict:
    """Assemble the final config/rateplan.json-shaped dict. `meta` supplies every
    field URDB doesn't cover -- normally loaded from config/rateplan.overrides.json."""
    return {
        "name": meta.get("name", "utility rate plan"),
        "currency": meta.get("currency", "USD"),
        "timezone": meta.get("timezone", "UTC"),
        "fixed_daily": meta.get("fixed_daily", 0.0),
        "nbc_per_kwh": meta.get("nbc_per_kwh", 0.0),
        "tax_frac": meta.get("tax_frac", 0.0),
        "monthly_credit": meta.get("monthly_credit", 0.0),
        "nem": meta.get("nem", {"version": "net_billing"}),
        "export_credit_blended": meta.get("export_credit_blended"),
        "seasons": seasons,
    }


def main():
    ap = argparse.ArgumentParser(
        description="Acquire TOU timing from URDB (no signup, bulk download by "
                    "default) + merge overrides -> rateplan.json. One-time setup per "
                    "site: --search once to find your rate id, then --rate-id from "
                    "then on (revisit only if your plan changes).")
    ap.add_argument("--rate-id", default=None,
                    help="URDB rate id (from --search, or the last path segment of its "
                         "apps.openei.org/USURDB URL)")
    ap.add_argument("--search", default=None, metavar="UTILITY_NAME",
                    help="STEP 1: find your rate id by utility name (e.g. "
                         "'<utility name>') -- prints candidates, exits")
    ap.add_argument("--rate-name", default=None,
                    help="narrow --search further by (part of) the plan's own name, "
                         "e.g. '<plan name>', when a utility has many plans")
    ap.add_argument("--sector", default="Residential",
                    choices=["Residential", "Commercial", "Industrial", "Lighting"])
    ap.add_argument("--live", action="store_true",
                    help="use the live per-rate API instead of the bulk download -- "
                         "needs --api-key, only useful for the freshest single record "
                         "without the ~15MB bulk file")
    ap.add_argument("--api-key", default=os.environ.get("URDB_API_KEY"),
                    help="--live only; free key: https://api.openei.org/register")
    ap.add_argument("--address", default=None,
                    help="--live only (geocoded search); the offline bulk file has no "
                         "address lookup, use --search + --rate-name instead")
    ap.add_argument("--bulk-file", default=DEFAULT_BULK_CACHE,
                    help="local cache path for the bulk DB (auto-downloaded if missing)")
    ap.add_argument("--refresh-bulk", action="store_true",
                    help="re-download the bulk DB even if a cached copy exists")
    ap.add_argument("--overrides", default=os.path.join(repo_root(), "config", "rateplan.overrides.json"))
    ap.add_argument("--generation-overlay", default=None,
                    help="path to a standalone generation-overlay JSON "
                         "(default: the 'generation_overlay' key inside --overrides)")
    ap.add_argument("--out", default=os.path.join(repo_root(), "config", "rateplan.json"))
    ap.add_argument("--dry-run", action="store_true", help="print the result, don't write --out")
    args = ap.parse_args()

    if args.live and not args.api_key:
        raise SystemExit("--live needs --api-key or URDB_API_KEY "
                         "(free key: https://api.openei.org/register)")

    if args.search or (args.live and args.address):
        if args.live:
            items = search_urdb_rates(args.api_key, utility=args.search, address=args.address,
                                      sector=args.sector)
        else:
            download_bulk_db(args.bulk_file, force=args.refresh_bulk)
            records = load_bulk_db(args.bulk_file)
            items = search_bulk(records, utility=args.search, sector=args.sector,
                                name_contains=args.rate_name)
        print(format_search_results(items))
        return
    if not args.rate_id:
        raise SystemExit("need --rate-id (or run --search '<utility name>' first to find it)")

    if args.live:
        raw = fetch_urdb_rate(args.rate_id, args.api_key)
    else:
        download_bulk_db(args.bulk_file, force=args.refresh_bulk)
        raw = fetch_bulk_rate(load_bulk_db(args.bulk_file), args.rate_id)
    print(f"[urdb] using: {raw.get('name')} / {raw.get('utility')} (rate id {args.rate_id})")
    seasons = parse_urdb_timing(raw)

    meta = {}
    if os.path.exists(args.overrides):
        with open(args.overrides) as f:
            meta = json.load(f)
    overlay = meta.get("generation_overlay")
    if args.generation_overlay:
        with open(args.generation_overlay) as f:
            overlay = json.load(f)
    seasons = apply_generation_overlay(seasons, overlay)

    plan = build_rateplan_json(seasons, meta)
    print(json.dumps(plan, indent=2))
    if args.dry_run:
        print("[urdb] --dry-run: not written. Compare the windows above against a "
              "real bill, then re-run without --dry-run.")
        return
    with open(args.out, "w") as f:
        json.dump(plan, f, indent=2)
    print(f"[urdb] wrote -> {args.out}")


if __name__ == "__main__":
    main()
