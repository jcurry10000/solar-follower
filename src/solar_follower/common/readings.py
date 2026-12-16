"""The reading the controllers decide on, and how a logged sample row becomes one.

`Telemetry` is the controllers' view of the house and the battery at one moment. Every
driver's status snapshot converts to it (see `drivers.base.StatusSnapshot.to_telemetry`).
"""
from __future__ import annotations
from dataclasses import dataclass


@dataclass
class Telemetry:
    soc_pct: float          # 0-100
    grid_w: float           # + import from grid, - export
    solar_w: float
    load_w: float
    battery_w: float        # + discharge, - charge
    status: int             # 0=Standby ...


def sample_to_telemetry(row) -> "Telemetry":
    """Map one logged `samples` row (see solar_follower.logger.battery) to Telemetry.

    The logger already stores everything Telemetry needs, in real units and with
    batt_w ALREADY in the +discharge convention, so there is no sign flip to do here.
    """
    def f(k):
        v = row[k] if k in row.keys() else None
        return float(v) if isinstance(v, (int, float)) else 0.0
    soc = row["soc_pct"] if "soc_pct" in row.keys() else None
    if not isinstance(soc, (int, float)):
        # A row without a SoC is not a reading. Reporting it as 0 % would have the engine
        # start a pre-peak grid charge on a pack whose state it does not know.
        raise ValueError("logged sample has no soc_pct")
    return Telemetry(soc_pct=f("soc_pct"), grid_w=f("grid_w"), solar_w=f("solar_w"),
                     load_w=f("load_w"), battery_w=f("batt_w"), status=0)
