#!/usr/bin/env python3
"""
Policy (guardrails / preferences) and persistent BridgeState.

Guardrail SOC values are whole percent; the engine converts to the device's 0.1% units.
"""
from __future__ import annotations
import json, os
from dataclasses import dataclass, asdict, fields as _dc_fields
from solar_follower.common.env import repo_root

DEFAULT_STATE = os.path.join(repo_root(), "state", "bridge_state.json")


@dataclass
class Policy:
    # --- the three distinct SOC floors (keep them separate; see README) ---
    safety_soc_pct: float = 10.0        # BMS hard floor; NOTHING is ever set below this.
    reserve_floor_pct: float = 30.0     # never discharge below this (off-peak reserve)
    peak_target_floor_pct: float = 30.0 # during peak, ride battery down to here
    # "at peak, don't grid-charge unless SOC is below this" — configurable rescue threshold.
    grid_charge_emergency_pct: float = 15.0
    peak_grid_charge_tracks_safety: bool = False
    low_alarm_pct: float = 20.0
    max_dsg_w: float = 12500.0
    # --- recharge model (MAIN MODE = wait for PV; grid only as pre-peak backstop) ---
    full_target_pct: float = 95.0       # what "full" means (FILL + pre-peak goal); max SoC
    solar_only_recharge: bool = True     # off-peak: wait for PV, never grid-charge to refill
    prepeak_topup_enabled: bool = True
    # Size the pre-peak top-up to what the coming peak is forecast to need, independent of
    # the toggle above (autotune owns that one; it is all-or-nothing to full_target_pct,
    # which is why it loses on mild days). See engine.topup_target_pct. A kWh delivered in
    # the peak costs the off-peak price divided by the round-trip efficiency (0.80-0.86) to
    # buy, and avoids the peak price; one bought and not needed costs only the round-trip
    # loss.
    topup_to_peak_need: bool = False
    battery_capacity_kwh: float = 22.0
    charge_power_kw: float = 6.5         # BMSMaxCHGPower = 6500 W (nameplate)
    charge_derate: float = 0.8           # effective charge rate vs nameplate (taper/losses)
    prepeak_margin_frac: float = 0.15    # start this fraction earlier as a safety buffer
    # --- forecast bias (the LP plans against this, not against the mean) ---
    # Getting the pre-peak state of charge wrong is NOT symmetric. Fall short by a kWh and
    # that kWh is imported at the peak price instead of the off-peak price. Overshoot by a
    # kWh and the only loss is the round trip on energy that still gets used later. On the
    # tariff this was tuned on, underage cost 4.2x overage, so the cost-minimising forecast
    # is not the middle of the distribution but the Cu/(Cu+Co) = 81st percentile of it. This is the newsvendor
    # quantile, and 0.88 is its z-score (a normal residual is assumed only to turn the
    # quantile into a multiple of the fitted spread; nothing downstream needs normality).
    # On one logged block the forecast-driven LP (`lp_fc`) improved from z=0 to z=0.88, and
    # the sweep bottomed out flat across z=0.5..1.0 -- i.e. where the newsvendor quantile
    # says it should, and insensitive enough that the number needs little tuning. Beyond
    # z of about 1.5 it degrades again as hoarding losses overtake the peak imports
    # avoided. Tuned on one installation; adjust for yours.
    # See profiles.load_profile_temp for where the spread comes from. 0.0 plans against
    # the mean, which is the wrong target on any tariff with a peak/off-peak spread.
    load_forecast_uplift_z: float = 0.88
    # --- external-signal tuning (HVAC / solar forecast) ---
    hvac_grid_assist_pct: float = 5.0
    solar_low_kwh: float = 10.0         # forecast below this == "poor solar tomorrow"
    solar_low_floor_bump_pct: float = 10.0  # extra reserve on poor-solar days
    # --- EV charger coupling (solar_follower.ev) ---
    # Off-peak the car should fill from cheap grid, not from the home battery (which is
    # then unavailable for the next peak and costs a round-trip). While the charger is
    # drawing, hold the pack at its current SoC instead of self-consuming into the car.
    ev_hold_battery_offpeak: bool = True
    ev_charging_threshold_w: float = 1000.0   # charger power above this == "EV is charging"
    # --- the pack's discharge limiter (controller.limiter_target) ---
    # Heat from a high discharge rate shortens the life of the pack, so a user may want to
    # cap it. The unit's own BMSMaxDSGPower is held at this many watts while the grid is
    # demonstrably there, and put back to the shipped value when it is not, so a power cut
    # has the whole inverter. The unit honours the field (measured on one installation:
    # pack 2061 W -> 1030 W -> 2054 W under a 2000 W slot as the field went 12500 -> 1000
    # -> 12500).
    # None = the controller leaves the field alone.
    pack_max_discharge_w: "float | None" = None
    pack_shipped_max_discharge_w: float = 12500.0
    # --- export when full (follow.Follower's export branch) ---
    # Off-peak, with the pack full and the sun up, hold the follower's one timer slot just
    # above the array's output so the array runs free and the surplus is exported, instead
    # of standing down while the unit throttles the array to the house load. Off until the
    # user turns it on.
    export_when_full: bool = False
    # Size a settled export slot on what the pack gives instead of the array's output plus
    # 250 W (follow.RIDE_*). Only matters with export_when_full on. Off until the user
    # turns it on.
    export_ride_array: bool = False

    def peak_grid_charge_threshold(self) -> float:
        """The SOC below which we allow (expensive) grid charging during peak."""
        return self.safety_soc_pct if self.peak_grid_charge_tracks_safety \
            else self.grid_charge_emergency_pct


def load_policy(path: str | None) -> Policy:
    """Load a Policy from a JSON file, overriding only the keys present.
    Unknown keys are ignored (with a warning) so the config file can carry notes."""
    pol = Policy()
    if not path:
        return pol
    with open(path) as f:
        data = json.load(f)
    known = {f.name for f in _dc_fields(pol)}
    for k, v in data.items():
        if k in known:
            if isinstance(getattr(pol, k), bool):
                try:
                    v = _as_bool(k, v)
                except ValueError as e:
                    print(f"   [config] {e} -- keeping the default {getattr(pol, k)}")
                    continue
            setattr(pol, k, v)
        elif not k.startswith("_"):
            print(f"   [config] ignoring unknown policy key {k!r}")
    return pol


def _as_bool(key: str, v) -> bool:
    """A switch from the config file as a real bool. `"false"` in quotes is a non-empty
    string and therefore true to Python, which would turn a switch ON; so words are read
    as words, and anything that is not plainly on or off is refused (ValueError)."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ("true", "yes", "on", "1"):
        return True
    if isinstance(v, str) and v.strip().lower() in ("false", "no", "off", "0"):
        return False
    raise ValueError(f"policy key {key!r} must be true or false, not {v!r}")


@dataclass
class BridgeState:
    """Small persisted state. Only the one-shot FILL override needs to survive
    across ticks, plus the pre-peak top-up latch (see the topup_* fields)."""
    fill_active: bool = False
    fill_mode: str = "now"          # "now" (charge immediately) | "offpeak" (defer past peak)
    fill_target_pct: float = 95.0
    # Live override for the peak discharge floor (e.g. HomeKit slider / storm reserve). None ->
    # use the policy's peak_target_floor_pct. The engine still clamps it to reserve/safety.
    peak_floor_override_pct: "float | None" = None
    # Pre-peak top-up latch (engine.resolve_mode): the ISO start of the peak a top-up is
    # running for, and of the peak it has already finished for. Persisted so a restart
    # mid-charge neither forgets the charge nor starts a second one.
    topup_peak: "str | None" = None
    topup_target_pct: "float | None" = None     # the SoC that latched charge is going to
    topup_done_peak: "str | None" = None


def load_state(path: str | None) -> BridgeState:
    """An unreadable state file is a fresh state, said out loud. It used to raise, and a
    file truncated by a power cut then stopped the controller from ever starting."""
    st = BridgeState()
    if not path or not os.path.exists(path):
        return st
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        print(f"   [state] {path} is unreadable ({type(e).__name__}: {e}) -- starting from "
              f"defaults", flush=True)
        return st
    known = {f.name for f in _dc_fields(st)}
    for k, v in data.items():
        if k in known:
            setattr(st, k, v)
    return st


def save_state(path: str, state: BridgeState) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(asdict(state), f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)               # never a half-written file under the real name
