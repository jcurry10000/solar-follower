#!/usr/bin/env python3
"""
Optimal battery dispatch as a linear program — the tariff-agnostic replacement for the
hand-written rule/planner heuristics.

WHY AN LP AND NOT A MILP. The reference formulation for this problem (Stanford/Boyd,
"Home Battery Dispatch under a Tiered Peak Power Tariff") needs binary variables because
that tariff bills the N largest daily power peaks. A plain time-of-use tariff has no
demand charge — the bill is per-kWh energy plus a flat daily charge — so the whole problem collapses to
a linear program that solves to the exact optimum in milliseconds, with no binaries and
no commercial solver. Two facts make the relaxation tight:

  * Import price normally exceeds the export credit (assumed here), so
    simultaneously importing and exporting strictly costs money and never appears in an
    optimal solution. The cost of net grid power, p*max(g,0) - q*max(-g,0), is therefore
    a CONVEX piecewise-linear function and is exactly LP-representable.
  * The same p > q argument rules out simultaneous charge and discharge.

WHAT THIS DOES AND DOES NOT BUY. `simulate._rule_tou` and
`_planner` both branch on a single boolean `peak`, which is expressible only for a
two-tier tariff. This module never sees a season, a tier count or a peak flag: it reads
`tariff.import_price(t)` and `tariff.export_price(t)` per interval and optimises against
whatever vector comes back, so a rate change, a new season or a different utility is a
config edit rather than a code change. That is a real property and it is the reason to
keep this module.

On a strictly two-tier tariff (one peak price and one off-peak price for every other
hour of every day) the LP is not worth money: there is no cheap midday window to
arbitrage, so there is nothing here that the boolean cannot express. In the backtests run
on the installation this was developed on, the LP finished behind the shippable
heuristic planner on a two-tier tariff, and ahead of it only on a hypothetical three-tier
tariff. Do not claim an edge for the LP on your own tariff without measuring it with
the backtest tools in this repository.

TERMINAL VALUE. A finite-horizon dispatch LP will always drain the pack against the
horizon edge, because energy left in the battery is worth nothing to an objective that
stops there. Residual energy is therefore priced at its replacement cost — the cheapest
import price anywhere in the horizon — which makes the optimiser willing to hold cheap
energy for the next day but never willing to buy at a premium purely to hoard. This is
the standard water-value approximation; without it the last few hours of every solve are
garbage.
"""
from __future__ import annotations
import datetime as _dt
from dataclasses import dataclass, field

try:
    from scipy.optimize import linprog
    import numpy as _np
    HAVE_SOLVER = True
except ImportError:                     # keep the module importable without the solver
    linprog = None
    _np = None
    HAVE_SOLVER = False


class SolverUnavailable(RuntimeError):
    """Raised when a dispatch solve is attempted without scipy installed."""


@dataclass
class Step:
    ts: int
    dt_h: float
    load_kw: float
    solar_kw: float


@dataclass
class DispatchPlan:
    steps: list = field(default_factory=list)     # the Step list solved over
    bucket_s: int = 900                           # planning-grid interval of those steps
    charge_kw: list = field(default_factory=list)
    discharge_kw: list = field(default_factory=list)
    soc_kwh: list = field(default_factory=list)   # end-of-interval energy
    cost: float = 0.0                             # horizon energy cost, pre-tax/fixed
    status: str = ""

    def as_schedule(self) -> dict:
        """{bucket_start_ts: (charge_w, discharge_w)} for replay via
        solar_follower.adaptive.simulate.schedule_strategy, which floors each sample's timestamp
        onto the same grid."""
        return {s.ts: (self.charge_kw[i] * 1000.0, self.discharge_kw[i] * 1000.0)
                for i, s in enumerate(self.steps)}


def solve(steps: list, tariff, pol, soc0_kwh: float,
          pv_only_export: bool = True, terminal_value: float | None = None) -> DispatchPlan:
    """Least-cost charge/discharge over `steps`, given a starting state of charge.

    Variable layout, 4 per interval: charge, discharge, grid import, grid export — all
    in kW, all non-negative. `pv_only_export` caps export at the interval's PV, which is
    how a hybrid inverter on a net billing tariff actually behaves; the LP would rarely
    export stored energy anyway (it costs more to store than the credit returns), but the
    constraint keeps an implausible schedule from ever being proposed.
    """
    if not HAVE_SOLVER:
        raise SolverUnavailable("scipy is required for LP dispatch (apt install python3-scipy)")
    n = len(steps)
    if n == 0:
        return DispatchPlan(status="empty")

    cap = pol.battery_capacity_kwh
    # The reserve is a DISCHARGE floor, not a state the pack is guaranteed to be in. A
    # pack that starts below it (after an outage, a cold night, a floor raised in
    # policy.json) made `e_t >= e_lo` unreachable inside the first bucket: one bucket can
    # add at most charge_power_kw * charge_derate * dt_h, so with a 20% reserve on 20.0 kWh
    # every start below ~13.5% was INFEASIBLE, and between 13.5% and 20% the only feasible
    # point was a grid charge in the first bucket at whatever the price was -- including
    # on-peak. Admitting the measured starting state (the mirror of e_hi below) keeps the
    # floor meaningful: e_lo never drops below where the pack already is, so the LP may
    # hold or recharge but can never discharge a below-reserve pack any further.
    e_lo = min(max(pol.reserve_floor_pct, pol.safety_soc_pct) / 100.0 * cap, soc0_kwh)
    # full_target_pct is a GRID-CHARGE SETPOINT, not a physical ceiling on the pack. PV
    # legitimately pushes the pack past it -- it can sit at 100% all afternoon
    # against a 95% target -- and treating the setpoint as a hard bound made the SoC
    # constraint `e_t <= e_hi` violated at t=0, with no way to repair it inside the first
    # bucket when the house is too quiet to absorb the excess and export is capped at PV.
    # The solver then returned INFEASIBLE for the whole horizon, on many live ticks of one day. Admitting the
    # measured starting state keeps the ceiling meaningful (it still forbids CHARGING
    # above the target, since e_hi never rises above where the pack already is) while
    # letting a full pack be a solvable state rather than an impossible one.
    e_hi = max(pol.full_target_pct / 100.0 * cap, soc0_kwh)
    c_max = pol.charge_power_kw
    d_max = getattr(pol, "max_dsg_w", 12500.0) / 1000.0
    eff_c = pol.charge_derate                      # kWh stored per kWh drawn
    eff_d = 1.0                                    # discharge losses already in the derate

    p = [tariff.import_price(_dt.datetime.fromtimestamp(s.ts)) for s in steps]
    q = [tariff.export_price(_dt.datetime.fromtimestamp(s.ts)) for s in steps]
    if terminal_value is None:
        terminal_value = min(p) if p else 0.0

    iC, iD, iP, iM = 0, n, 2 * n, 3 * n
    nv = 4 * n
    obj = _np.zeros(nv)
    for t, s in enumerate(steps):
        obj[iP + t] = p[t] * s.dt_h
        obj[iM + t] = -q[t] * s.dt_h
        # residual energy is worth its replacement cost, so the horizon edge doesn't
        # dump the pack (see the module docstring)
        obj[iC + t] += -terminal_value * eff_c * s.dt_h
        obj[iD + t] += terminal_value * s.dt_h / eff_d

    # energy balance: import - export - charge + discharge = load - solar
    Aeq = _np.zeros((n, nv)); beq = _np.zeros(n)
    for t, s in enumerate(steps):
        Aeq[t, iP + t] = 1.0; Aeq[t, iM + t] = -1.0
        Aeq[t, iC + t] = -1.0; Aeq[t, iD + t] = 1.0
        beq[t] = s.load_kw - s.solar_kw

    # running SoC must stay inside [e_lo, e_hi] at the end of every interval
    Aub = _np.zeros((2 * n, nv)); bub = _np.zeros(2 * n)
    for t, s in enumerate(steps):
        for k in range(t + 1):
            g = eff_c * steps[k].dt_h
            h = steps[k].dt_h / eff_d
            Aub[t, iC + k] = g;  Aub[t, iD + k] = -h        # e_t <= e_hi
            Aub[n + t, iC + k] = -g; Aub[n + t, iD + k] = h  # e_t >= e_lo
        bub[t] = e_hi - soc0_kwh
        bub[n + t] = soc0_kwh - e_lo

    bounds = ([(0.0, c_max)] * n + [(0.0, d_max)] * n +
              [(0.0, None)] * n +
              [(0.0, (s.solar_kw if pv_only_export else None)) for s in steps])

    res = linprog(obj, A_ub=Aub, b_ub=bub, A_eq=Aeq, b_eq=beq, bounds=bounds,
                  method="highs")
    if not res.success:
        return DispatchPlan(steps=steps, status="infeasible: " + str(res.message))

    x = res.x
    c = [float(max(0.0, x[iC + t])) for t in range(n)]
    d = [float(max(0.0, x[iD + t])) for t in range(n)]
    soc, e = [], soc0_kwh
    for t, s in enumerate(steps):
        e += eff_c * c[t] * s.dt_h - d[t] * s.dt_h / eff_d
        soc.append(e)
    cost = sum(p[t] * max(0.0, x[iP + t]) * steps[t].dt_h -
               q[t] * max(0.0, x[iM + t]) * steps[t].dt_h for t in range(n))
    bs = int(round(steps[0].dt_h * 3600.0)) if steps else DEFAULT_BUCKET_S
    return DispatchPlan(steps=steps, bucket_s=bs, charge_kw=c, discharge_kw=d,
                        soc_kwh=soc, cost=float(cost), status="optimal")


DEFAULT_BUCKET_S = 900          # 15-minute planning grid, the MPC-literature standard


def bucket_start(ts: int, bucket_s: int = DEFAULT_BUCKET_S) -> int:
    """Epoch-aligned start of the planning interval containing `ts`.
    Shared by the solver and the replay wrapper so a schedule cannot be mis-indexed."""
    return int(ts) - (int(ts) % bucket_s)


def steps_from_samples(rows, bucket_s: int = DEFAULT_BUCKET_S) -> list:
    """Aggregate logged `samples` rows (ts, load_w, solar_w) onto the planning grid.

    The LP is solved on a COARSE grid and its schedule replayed against the fine
    samples. Planning at the logger's raw 60 s cadence would mean ~5760 variables and a
    dense constraint matrix in the tens of megabytes — minutes of solve time on a small single-board computer,
    for a plan whose decisions genuinely change on a quarter-hour scale. Load and solar
    are averaged within each bucket, so the energy the LP plans against matches the
    energy the scorer integrates.
    """
    acc: dict = {}
    for r in rows:
        if r["load_w"] is None or r["solar_w"] is None:
            continue
        k = bucket_start(r["ts"], bucket_s)
        a = acc.setdefault(k, [0.0, 0.0, 0])
        a[0] += r["load_w"]; a[1] += r["solar_w"]; a[2] += 1
    return [Step(ts=k, dt_h=bucket_s / 3600.0,
                 load_kw=a[0] / a[2] / 1000.0, solar_kw=a[1] / a[2] / 1000.0)
            for k, a in sorted(acc.items())]
