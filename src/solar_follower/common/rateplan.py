#!/usr/bin/env python3
"""
Time-of-use rate model — generic / provider-agnostic.

Two layers:
  * RatePlan / RateWindow — the simple peak/off-peak model the rule engine consumes
    (unchanged API, back-compat). The default is a made-up plan named EXAMPLE-TOU.
  * Tariff / RateSeason  — the full model the billing estimator uses: weekday/weekend
    windows, seasons, import prices, net-metering or net-billing export credits, fixed daily charge,
    non-bypassable per-kWh charges, and tax. load_tariff() reads config/rateplan.json;
    Tariff.to_rateplan(now) projects the active season into a RatePlan for the engine.

The built-in numbers are placeholders, not a real utility's prices.
"""
from __future__ import annotations
import datetime as _dt
import json
from dataclasses import dataclass, field


# ------------------------------------------------------------ simple model (engine)
@dataclass
class RateWindow:
    start_h: float          # local hour, e.g. 17.0
    end_h: float            # e.g. 21.0
    price: float            # import $/kWh (TOU-varying part; NBC/fixed added by Tariff)
    label: str = ""
    days: str = "all"       # "all" | "weekday" | "weekend"
    export_price: float | None = None   # $/kWh credited for export in this window (net billing)
    peak: bool | None = None            # explicit peak flag; None -> derive from label

    def is_peak_flag(self) -> bool:
        return self.peak if self.peak is not None else (self.label == "on-peak")

    def matches_day(self, when: _dt.datetime) -> bool:
        if self.days == "all":
            return True
        weekday = when.weekday() < 5
        return weekday if self.days == "weekday" else (not weekday)


@dataclass
class RatePlan:
    """Time-of-use rate plan. Default = a made-up plan with a 17:00-20:00 peak, 7 days."""
    name: str = "EXAMPLE-TOU"
    windows: list[RateWindow] = field(default_factory=lambda: [
        RateWindow(17, 20, 0.60, "on-peak"),      # the expensive peak window
        RateWindow(20, 24, 0.30, "off-peak"),
        RateWindow(0, 17, 0.30, "off-peak"),
    ])
    super_offpeak: tuple[float, float] | None = (0.0, 6.0)  # cheapest charge window

    def price_at(self, when: _dt.datetime) -> tuple[float, str]:
        h = when.hour + when.minute / 60.0
        for w in self.windows:
            if w.start_h <= h < w.end_h:
                return w.price, w.label
        return self.windows[-1].price, self.windows[-1].label

    def is_peak(self, when: _dt.datetime) -> bool:
        _, label = self.price_at(when)
        return label == "on-peak"

    def is_super_offpeak(self, when: _dt.datetime) -> bool:
        if not self.super_offpeak:
            return False
        h = when.hour + when.minute / 60.0
        a, b = self.super_offpeak
        return a <= h < b

    def next_peak_start(self, now: _dt.datetime) -> _dt.datetime | None:
        """Datetime of the next on-peak window start at/after `now`. If we're
        currently inside a peak window, returns that window's start (in the past)."""
        peaks = [w for w in self.windows if w.label == "on-peak"]
        if not peaks:
            return None
        h = now.hour + now.minute / 60.0
        base = now.replace(second=0, microsecond=0)

        def _at(hour_f):
            hh = int(hour_f); mm = int(round((hour_f - hh) * 60))
            return base.replace(hour=hh, minute=mm)

        for w in peaks:                     # already in a peak window
            if w.start_h <= h < w.end_h:
                return _at(w.start_h)
        starts = sorted(w.start_h for w in peaks)
        for s in starts:                    # next start later today
            if s > h:
                return _at(s)
        return _at(starts[0]) + _dt.timedelta(days=1)   # first peak tomorrow


# ------------------------------------------------------------ full model (billing)
def _md(s: str) -> tuple[int, int]:
    m, d = s.split("-"); return int(m), int(d)


@dataclass
class RateSeason:
    name: str
    from_md: str            # "MM-DD" inclusive
    to_md: str              # "MM-DD" inclusive (may wrap the year end)
    windows: list[RateWindow]

    def contains(self, when: _dt.datetime) -> bool:
        md = (when.month, when.day)
        a, b = _md(self.from_md), _md(self.to_md)
        return (a <= md <= b) if a <= b else (md >= a or md <= b)  # wrap (e.g. winter)


@dataclass
class Tariff:
    """Full provider-agnostic tariff (import + net-billing export + fixed + NBC + tax + seasons)."""
    name: str = "EXAMPLE-TOU"
    currency: str = "USD"
    timezone: str = "UTC"
    fixed_daily: float = 0.0        # base services charge $/day
    nbc_per_kwh: float = 0.0        # non-bypassable per-imported-kWh (legacy-cost and program charges)
    tax_frac: float = 0.0           # utility users tax etc. (fraction, e.g. 0.08)
    monthly_credit: float = 0.0     # flat monthly program credit (e.g. a demand-response program credit), >=0
    nem: dict = field(default_factory=lambda: {"version": "net_billing"})
    export_credit_blended: float | None = None   # fallback $/kWh when a window has no export_price
    seasons: list[RateSeason] = field(default_factory=list)

    def active_season(self, when: _dt.datetime) -> RateSeason | None:
        for s in self.seasons:
            if s.contains(when):
                return s
        return self.seasons[0] if self.seasons else None

    def window_at(self, when: _dt.datetime) -> RateWindow | None:
        s = self.active_season(when)
        if not s:
            return None
        h = when.hour + when.minute / 60.0
        for w in s.windows:
            if w.matches_day(when) and w.start_h <= h < w.end_h:
                return w
        return None

    def import_price(self, when: _dt.datetime) -> float:
        """All-in import $/kWh at `when` (TOU energy + NBC), before tax/fixed."""
        w = self.window_at(when)
        return ((w.price if w else 0.0) + self.nbc_per_kwh)

    def export_price(self, when: _dt.datetime) -> float:
        w = self.window_at(when)
        if w and w.export_price is not None:
            return w.export_price
        return self.export_credit_blended or 0.0

    def is_peak(self, when: _dt.datetime) -> bool:
        w = self.window_at(when)
        return bool(w and w.is_peak_flag())

    def to_rateplan(self, now: _dt.datetime | None = None) -> RatePlan:
        """Project the active season into the simple RatePlan the engine consumes.
        Weekday windows are used (the expensive case) so the engine holds the battery
        for the true peak; the label "on-peak" is emitted for peak windows."""
        now = now or _dt.datetime.now()
        s = self.active_season(now)
        if not s:
            return RatePlan(name=self.name)
        wins = []
        for w in s.windows:
            if w.days == "weekend":
                continue   # engine plans for the worst (weekday) case
            wins.append(RateWindow(w.start_h, w.end_h, w.price,
                                   "on-peak" if w.is_peak_flag() else "off-peak"))
        wins.sort(key=lambda w: w.start_h)
        return RatePlan(name=f"{self.name} [{s.name}]", windows=wins, super_offpeak=None)


def _normalize_nem(nem: dict) -> dict:
    """Return the export-credit settings with the version spelled "net_billing".

    Older files wrote the same value as "nbt"; that spelling is still accepted.
    """
    nem = dict(nem or {})
    if str(nem.get("version", "")).lower() == "nbt":
        nem["version"] = "net_billing"
    return nem


def load_tariff(path: str) -> Tariff:
    """Load a Tariff from config/rateplan.json (see config/rateplan.example.json)."""
    with open(path) as f:
        d = json.load(f)
    seasons = []
    for s in d.get("seasons", []):
        wins = [RateWindow(
            start_h=w["start_h"], end_h=w["end_h"], price=w["price"],
            label=w.get("label", ""), days=w.get("days", "all"),
            export_price=w.get("export_price"), peak=w.get("peak"),
        ) for w in s.get("windows", [])]
        seasons.append(RateSeason(s["name"], s["from"], s["to"], wins))
    return Tariff(
        name=d.get("name", "tariff"), currency=d.get("currency", "USD"),
        timezone=d.get("timezone", "UTC"),
        fixed_daily=d.get("fixed_daily", 0.0), nbc_per_kwh=d.get("nbc_per_kwh", 0.0),
        tax_frac=d.get("tax_frac", 0.0), monthly_credit=d.get("monthly_credit", 0.0),
        nem=_normalize_nem(d.get("nem", {"version": "net_billing"})),
        export_credit_blended=d.get("export_credit_blended"), seasons=seasons,
    )
