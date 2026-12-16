"""A second copy of the load follower, run beside the live one, that can never write.

WHY IT EXISTS. `--follow-burst shadow` lets the burst options (a 45 s smoothing window, a
100 W resize deadband and a faster upward resize, see follow.BURST_*) be judged on real
nights before they are given to the live follower. The copy is a `follow.Follower` built
with burst=True. It is fed exactly what the live follower was fed on the same logger row,
decides, and has its decision written to the table `follow_shadow_log` as if the write had
succeeded. Nothing is sent to the unit.

WHAT KEEPS IT HARMLESS. Each item below is also a test in tests/test_follow_burst.py.
  * It has no way to reach the unit. This module imports no client, no transport and no
    rate limiter, and it is never handed a client. The live path (`apply_slot_action`,
    `withdraw_orphans`) is never called with the shadow's Follower, so the device rate-limit
    state file (battery_write_ratelimit.json) is never read or written by it, and the
    device's write counter and the live follower's write counter are not changed.
  * Its slot ledger (prepos.SlotLedger) is private memory only. The ids that the live
    controller persists to disk (`persist_slot_ids`) come from the live follower alone, so
    a timer id the shadow invents can never be withdrawn by, or hidden from, the live
    controller. The shadow never has an orphan, because every one of its writes is
    recorded as having succeeded.
  * Its export branch is off (export_when_full=False and export_ride_array=False), so it
    shadows only the house-slot path. Daytime export slots are the live follower's alone.
  * An exception inside it is caught here and printed at most once an hour, so the live
    sub-tick carries on.
"""
from __future__ import annotations
import datetime as _dt
import time

from solar_follower.adaptive import follow
from solar_follower.adaptive.follow import Follower

# The unit refuses a create or a modify closer than this many seconds to the previous one
# (solar_follower.drivers.pomcube.protocol.SET_TIMER_MIN_INTERVAL_S, checked equal by a test; it is repeated
# here so that this module does not import the transport). The shadow refuses the same
# writes, so that its write count and its gaps are what the unit would have allowed. The
# gap is measured on the clock given to the shadow (the wall clock in the controller).
DEVICE_WRITE_GAP_S = 30
HEARTBEAT_EVERY_S = 60          # one heartbeat row this often (design section 7)
RETENTION_DAYS = 60             # rows older than this are deleted, once a day (see _prune)
ERROR_REPORT_EVERY_S = 3600     # an error in the shadow path is printed at most this often
REASON_MAX_CHARS = 200          # the longest `reason` text stored in follow_shadow_log


def _clip(text, n: int = REASON_MAX_CHARS) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= n else text[: n - 3] + "..."


class FollowShadow:
    """The second follower and the bookkeeping around it. See the module docstring."""

    def __init__(self, tariff, reserve_floor_pct: float, capacity_kwh: float,
                 max_writes: int = follow.MAX_WRITES_PER_DAY, clock=time.time):
        # No export branch, and burst options on: the only two differences from the live
        # follower besides never writing.
        self.fw = Follower(tariff, reserve_floor_pct, capacity_kwh, max_writes=max_writes,
                           export_when_full=False, export_ride_array=False, burst=True)
        self._clock = clock
        self._last_hb = 0.0
        self._last_err_report = -1e18
        self._last_modify_ts = -1e18      # the last create or modify the shadow "sent"
        self.refused_today = 0            # proposals the 30 s device gap would have refused
        self._refused_day = None
        self.errors = 0
        self._table_ready = False         # ensure_follow_shadow_log is run once, not per row

    # -- the one entry point the controller calls ---------------------------------------
    def step(self, con, live_fw, now: _dt.datetime, load_w, solar_w, soc_pct, grid_w,
             reserve_kwh, reserve_ts=None, floor_pct=None, prepos_busy=False, hold=None,
             sun_wm2=None, battery_w=None, hold_allows_export=False, export_block=None,
             seed_rows=None) -> None:
        """Feed the shadow follower the row the live one just saw. Never raises."""
        try:
            self._step(con, live_fw, now, load_w, solar_w, soc_pct, grid_w, reserve_kwh,
                       reserve_ts, floor_pct, prepos_busy, hold, sun_wm2, battery_w,
                       hold_allows_export, export_block, seed_rows)
        except Exception as e:                      # noqa: BLE001 - must not break the tick
            self.errors += 1
            t = self._clock()
            if t - self._last_err_report >= ERROR_REPORT_EVERY_S:
                self._last_err_report = t
                print(f"   [SHADOW:FOLLOW-BURST] error, ignored (reported at most once an "
                      f"hour, {self.errors} so far): {type(e).__name__}: {e}", flush=True)

    # -- internals -------------------------------------------------------------------------
    def _step(self, con, live_fw, now, load_w, solar_w, soc_pct, grid_w, reserve_kwh,
              reserve_ts, floor_pct, prepos_busy, hold, sun_wm2, battery_w,
              hold_allows_export, export_block, seed_rows) -> None:
        fw = self.fw
        if not fw.ticks_seen and seed_rows:
            fw.seed(seed_rows)
        if self._refused_day != now.date():
            self._refused_day, self.refused_today = now.date(), 0
            self._prune(con)
        a = fw.observe(now, load_w, solar_w, soc_pct, reserve_kwh, prepos_busy=prepos_busy,
                       hold=hold, live_floor_pct=floor_pct, reserve_ts=reserve_ts,
                       sun_wm2=sun_wm2, battery_w=battery_w,
                       hold_allows_export=hold_allows_export, export_block=export_block)
        ts = int(self._clock())
        if a.is_write:
            if a.kind != "delete" and ts - self._last_modify_ts < DEVICE_WRITE_GAP_S:
                # The unit would have refused it. As on the live path, nothing is counted
                # and the next sample proposes it again.
                fw.note_unsent(a)
                self.refused_today += 1
            else:
                if a.kind == "create":
                    # The device would have assigned an id; the follower needs one to
                    # track the slot by. The live path uses the same value.
                    a = a._replace(timer_id=str(a.start_ts))
                fw.note_write(a, ok=True)
                if a.kind != "delete":
                    self._last_modify_ts = ts
                self._log(con, ts, a.kind, a.watts, a.timer_id, a.reason, live_fw, soc_pct,
                          load_w, grid_w)
        if ts - self._last_hb >= HEARTBEAT_EVERY_S:
            self._last_hb = ts
            why = (f"live: {_clip(live_fw.last_reason, 80)} | shadow: "
                   f"{_clip(fw.last_reason, 80)} | refused {self.refused_today}")
            self._log(con, ts, "hb", None, None, why, live_fw, soc_pct, load_w, grid_w)

    def _ensure(self, con) -> None:
        if not self._table_ready:
            from solar_follower.common import db as _db
            _db.ensure_follow_shadow_log(con)
            self._table_ready = True

    def _prune(self, con) -> None:
        """Bound the table: about 1,500 rows a day (a heartbeat a minute plus the would-be
        writes), so RETENTION_DAYS of them is under 100,000 rows."""
        self._ensure(con)
        con.execute("DELETE FROM follow_shadow_log WHERE ts < ?",
                    (int(self._clock()) - RETENTION_DAYS * 86400,))
        con.commit()

    @staticmethod
    def _slot_w(f) -> int:
        s = f.slot
        return int(s["watts"] or 0) if s else 0

    def _log(self, con, ts, kind, watts, timer_id, reason, live_fw, soc_pct, load_w,
             grid_w) -> None:
        self._ensure(con)
        con.execute(
            "INSERT INTO follow_shadow_log (ts, kind, watts, timer_id, reason, live_slot_w, "
            "shadow_slot_w_after, soc_pct, load_w, grid_w, shadow_writes_today) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ts, kind, watts, timer_id, _clip(reason), self._slot_w(live_fw),
             self._slot_w(self.fw), soc_pct, load_w, grid_w, self.fw.writes_used))
        con.commit()

    def status(self, now: _dt.datetime) -> str:
        return (f"{self.fw.status(now)} | {self.refused_today} proposals refused by the "
                f"{DEVICE_WRITE_GAP_S} s gap today")
