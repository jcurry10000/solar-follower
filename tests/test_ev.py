"""Offline tests for the EV charger layer: DP parsing, the charge engine, the write
planner, the controller's table + battery coupling."""
import os, sys, sqlite3, tempfile, time, datetime as dt, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import _isolate  # noqa: F401  (no test reads the real ~/pomcube-data)
from solar_follower.ev.charger import ChargerConfig, ChargerStatus, status_from_dps, SimCharger
from solar_follower.ev.engine import EvPolicy, EvState, decide, plan_writes, amps_for
from solar_follower.ev import controller
from solar_follower.common.readings import Telemetry
from solar_follower.common.rateplan import load_tariff
from solar_follower.adaptive import engine as batt_engine
from solar_follower.adaptive.policy import Policy
from solar_follower.common import db as _db

RATE = os.path.join(os.path.dirname(__file__), "fixtures", "rateplan.json")
PEAK = dt.datetime(2026, 7, 22, 18, 0)      # summer 6 pm = on-peak
OFF = dt.datetime(2026, 7, 22, 23, 0)       # 11 pm = off-peak
NOON = dt.datetime(2026, 7, 22, 12, 0)


def batt(soc=80.0, load=1500.0, solar=0.0):
    return Telemetry(soc_pct=soc, grid_w=0, solar_w=solar, load_w=load, battery_w=0, status=0)


def charger(plugged=True, charging=False, sw=False, amps=32.0, w=0.0):
    return ChargerStatus(ts=time.time(), online=True, plugged=plugged, charging=charging,
                         switch_on=sw, set_current_a=amps, power_w=w)


class DpParsing(unittest.TestCase):
    # a typical frame from a Tuya "qccdz" charger (car plugged, waiting, switch off)
    REAL = {"1": 123456, "3": "charger_wait", "4": 32, "5": 0, "10": 0, "13": "controlpi_9v",
            "15": 0, "18": False, "22": "1700000000", "23": "HW V1.0.0,SW V1.0.0", "24": 35}

    def test_real_frame_idle(self):
        cfg = ChargerConfig(ip="1", dev_id="2", key="3")
        st = status_from_dps(dict(self.REAL), cfg)
        self.assertTrue(st.online and st.plugged); self.assertFalse(st.charging)
        self.assertFalse(st.switch_on); self.assertEqual(st.set_current_a, 32)
        self.assertEqual(st.pilot, "controlpi_9v"); self.assertEqual(st.state, "charger_wait")
        self.assertAlmostEqual(st.total_kwh, 1234.56); self.assertEqual(st.temp_c, 35)
        self.assertEqual(st.power_w, 0.0)            # idle + no phase DP -> 0 W, not unknown
        self.assertIsNone(st.fault); self.assertIsNone(st.voltage_v)

    def test_real_frame_charging_with_packed_phase(self):
        import base64
        cfg = ChargerConfig(ip="1", dev_id="2", key="3")
        # 240.0 V, 31.5 A, 7560 W packed the Tuya way: V x0.1 (2B), A x0.001 (3B), W (3B)
        ph = base64.b64encode((2400).to_bytes(2, "big") + (31500).to_bytes(3, "big")
                              + (7560).to_bytes(3, "big")).decode()
        d = dict(self.REAL, **{"3": "charger_charging", "13": "controlpi_6v", "18": True,
                               "6": ph, "5": 1234})
        st = status_from_dps(d, cfg)
        self.assertTrue(st.charging and st.plugged and st.switch_on)
        self.assertAlmostEqual(st.voltage_v, 240.0); self.assertAlmostEqual(st.current_a, 31.5)
        self.assertEqual(st.power_w, 7560.0); self.assertAlmostEqual(st.session_kwh, 12.34)

    def test_pilot_12v_means_unplugged_even_if_state_says_wait(self):
        cfg = ChargerConfig(ip="1", dev_id="2", key="3")
        st = status_from_dps(dict(self.REAL, **{"13": "controlpi_12v", "3": "charger_free"}), cfg)
        self.assertFalse(st.plugged); self.assertFalse(st.charging)

    def test_custom_map_and_scales_and_derived_power(self):
        cfg = ChargerConfig.from_dict({"dps": {"work_state": 101, "switch": 1, "current": 5,
                                               "voltage": 6, "power": 999, "phase_a": 998,
                                               "pilot": 997, "total_kwh": 996, "session_kwh": 995},
                                       "scales": {"current": 0.1}},
                                      env={"EV_TUYA_IP": "i", "EV_TUYA_ID": "d", "EV_TUYA_KEY": "k"})
        st = status_from_dps({"101": "300", "1": True, "5": 160, "6": 240, "13": "x"}, cfg)
        self.assertTrue(st.charging); self.assertEqual(st.current_a, 16.0)
        self.assertEqual(st.power_w, 16.0 * 240)     # derived when no power DP

    def test_identity_from_env(self):
        cfg = ChargerConfig.from_dict({}, env={})
        self.assertEqual(set(cfg.missing()), {"EV_TUYA_IP", "EV_TUYA_ID", "EV_TUYA_KEY"})


class Engine(unittest.TestCase):
    def setUp(self):
        self.pol = EvPolicy(max_current_a=40, peak_battery_start_soc_pct=70,
                            peak_battery_stop_soc_pct=40, battery_headroom_w=2500)

    def test_peak_holds_when_battery_low(self):
        d = decide(PEAK, charger(), True, batt(soc=50), self.pol)
        self.assertFalse(d.allow); self.assertEqual(d.mode, "PEAK_HOLD")

    def test_peak_holds_without_battery_data(self):
        d = decide(PEAK, charger(), True, None, self.pol)
        self.assertFalse(d.allow); self.assertIn("no battery", d.reason)

    def test_peak_from_battery_sized_to_headroom(self):
        d = decide(PEAK, charger(), True, batt(soc=85, load=2000), self.pol)
        self.assertTrue(d.allow); self.assertEqual(d.mode, "PEAK_FROM_BATTERY")
        # 12500 - 2500 headroom - 2000 house = 8000 W / 240 V = 33 A
        self.assertEqual(d.current_a, 33)
        self.assertTrue(d.state.peak_battery_active)

    def test_the_car_draw_is_not_taken_off_the_unit_load(self):
        # When the car is on a circuit the unit does not measure, a 2 kW load_w is
        # 2 kW of house whatever the car draws.
        d = decide(PEAK, charger(charging=True, sw=True, w=7200), True,
                   batt(soc=85, load=2000), self.pol)
        self.assertEqual(d.current_a, 33)

    def test_solar_surplus_does_not_grow_by_the_car_draw(self):
        pol = EvPolicy(offpeak_mode="solar_surplus", surplus_start_w=1500, surplus_stop_w=300)
        st = EvState(surplus_active=True)
        # 1700 W of PV over a 1500 W panel load is a 200 W surplus, under the 300 W stop,
        # even while the car draws 7.2 kW; the old subtraction made it 7400 W.
        d = decide(NOON, charger(charging=True, sw=True, w=7200), False,
                   batt(solar=1700, load=1500), pol, st)
        self.assertFalse(d.allow); self.assertFalse(d.state.surplus_active)

    def test_peak_hysteresis(self):
        st = EvState(peak_battery_active=True)
        d = decide(PEAK, charger(), True, batt(soc=55), self.pol, st)     # 55 > 40 stop -> keep
        self.assertTrue(d.allow)
        d = decide(PEAK, charger(), True, batt(soc=39), self.pol, d.state)  # below stop -> drop
        self.assertFalse(d.allow); self.assertFalse(d.state.peak_battery_active)
        d = decide(PEAK, charger(), True, batt(soc=60), self.pol, d.state)  # 60 < 70 start -> stays off
        self.assertFalse(d.allow)

    def test_peak_house_load_can_leave_no_room(self):
        d = decide(PEAK, charger(), True, batt(soc=90, load=9000), self.pol)
        self.assertFalse(d.allow); self.assertIn("house load", d.reason)

    def test_offpeak_max(self):
        d = decide(OFF, charger(), False, batt(soc=20), self.pol)
        self.assertTrue(d.allow); self.assertEqual(d.current_a, 40); self.assertEqual(d.mode, "OFFPEAK_MAX")

    def test_offpeak_solar_surplus(self):
        pol = EvPolicy(offpeak_mode="solar_surplus", surplus_start_w=1500, surplus_stop_w=300)
        d = decide(NOON, charger(), False, batt(solar=6000, load=1200), pol)
        self.assertTrue(d.allow); self.assertEqual(d.current_a, 20)    # 4800 W / 240
        d = decide(NOON, charger(), False, batt(solar=1000, load=900), pol)
        self.assertFalse(d.allow); self.assertEqual(d.mode, "OFFPEAK_WAIT_SURPLUS")
        # once active, a dip to 800 W surplus (>= stop 300) keeps going... but 800/240 = 3 A < 6 min -> hold
        st = EvState(surplus_active=True)
        d = decide(NOON, charger(), False, batt(solar=1700, load=900), pol, st)
        self.assertFalse(d.allow)

    def test_overrides(self):
        d = decide(PEAK, charger(), True, batt(soc=20), self.pol, EvState(override="now"))
        self.assertTrue(d.allow); self.assertEqual(d.current_a, 40)
        d = decide(OFF, charger(), False, batt(soc=90), self.pol, EvState(override="hold"))
        self.assertFalse(d.allow)

    def test_amps_for_clamps(self):
        self.assertEqual(amps_for(-5, self.pol), 0)
        self.assertEqual(amps_for(1e6, self.pol), 40)


class WritePlanner(unittest.TestCase):
    def test_current_before_enable(self):
        pol = EvPolicy()
        d = decide(OFF, charger(sw=False, amps=16), False, None, pol)
        w = plan_writes(charger(sw=False, amps=16), d, pol)
        self.assertEqual(w, [("set_current", 40), ("switch", True)])

    def test_noop_when_matching_and_small_delta_ignored(self):
        pol = EvPolicy(current_step_a=2)
        d = decide(OFF, charger(sw=True, amps=40), False, None, pol)
        self.assertEqual(plan_writes(charger(sw=True, amps=40), d, pol), [])
        self.assertEqual(plan_writes(charger(sw=True, amps=39), d, pol), [])

    def test_disable_at_peak_only_flips_switch(self):
        pol = EvPolicy()
        d = decide(PEAK, charger(sw=True, amps=40, charging=True), True, batt(soc=30), pol)
        self.assertEqual(plan_writes(charger(sw=True, amps=40, charging=True), d, pol), [("switch", False)])

    def test_offline_writes_nothing(self):
        pol = EvPolicy()
        off = ChargerStatus(online=False, error="timeout")
        d = decide(OFF, off, False, None, pol)
        self.assertEqual(plan_writes(off, d, pol), [])


class ControllerLoop(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbp = os.path.join(self.dir, "d.db")
        self.con = _db.connect(self.dbp)
        self.con.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, ok INTEGER, soc_pct REAL, "
                         "grid_w REAL, solar_w REAL, load_w REAL, batt_w REAL)")
        self.con.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                         (int(time.time()), 1, 85.0, 0.0, 0.0, 2000.0, 0.0))
        self.con.commit()
        controller.ensure_table(self.con)
        self.tariff = load_tariff(RATE)
        self.rl = os.path.join(self.dir, "ev_ratelimit.json")

    def test_shadow_records_but_never_writes(self):
        ch = SimCharger(plugged=True, switch_on=True, set_current_a=32)
        controller.tick(self.con, self.tariff, EvPolicy(), EvState(), ch, False, self.rl, now=PEAK)
        self.assertEqual(ch.writes, [])
        row = _db.latest(self.con, "ev_samples")
        self.assertEqual(row["mode"], "PEAK_FROM_BATTERY"); self.assertEqual(row["charging"], 1)

    def test_live_applies_and_rate_limits(self):
        ch = SimCharger(plugged=True, switch_on=False, set_current_a=16)
        st = controller.tick(self.con, self.tariff, EvPolicy(), EvState(), ch, True, self.rl, now=OFF)
        self.assertEqual(ch.writes, [("set_current", 40), ("switch", True)])
        # now at peak with a low battery: would flip off, but the 60 s gate blocks it
        self.con.execute("UPDATE samples SET soc_pct=20"); self.con.commit()
        controller.tick(self.con, self.tariff, EvPolicy(), st, ch, True, self.rl, now=PEAK)
        self.assertEqual(len(ch.writes), 2)

    def test_battery_engine_holds_pack_while_ev_charges_offpeak(self):
        ch = SimCharger(plugged=True, switch_on=True, set_current_a=32)
        controller.tick(self.con, self.tariff, EvPolicy(), EvState(), ch, False, self.rl, now=OFF)
        from solar_follower.adaptive import signals
        w = signals.ev_charging_w(self.con)
        self.assertGreater(w, 1000)
        pol = Policy(reserve_floor_pct=15, safety_soc_pct=0, full_target_pct=95)
        t = Telemetry(soc_pct=80, grid_w=0, solar_w=0, load_w=9000, battery_w=0, status=0)
        plan = self.tariff.to_rateplan(OFF)
        d = batt_engine.decide(OFF, t, plan, pol, batt_engine.ExternalSignals(ev_charging_w=w))
        self.assertEqual(d.mode, "OFFPEAK_SOLAR")
        self.assertEqual(d.config["OnGridLoadStopDSGSOC"], 800)      # held at 80%
        d0 = batt_engine.decide(OFF, t, plan, pol, batt_engine.ExternalSignals())
        self.assertEqual(d0.config["OnGridLoadStopDSGSOC"], 150)     # normal reserve

    def test_state_roundtrip_and_override_cli(self):
        p = os.path.join(self.dir, "ev_state.json")
        controller.save_state(p, EvState(override="hold", peak_battery_active=True))
        s = controller.load_state(p)
        self.assertEqual(s.override, "hold"); self.assertTrue(s.peak_battery_active)


class DailyDigestEv(unittest.TestCase):
    """The digest prices what the car took at the real TOU rate and reports shadow holds."""
    def setUp(self):
        self.con = _db.connect(os.path.join(tempfile.mkdtemp(), "d.db"))
        controller.ensure_table(self.con)
        self.tariff = load_tariff(RATE)

    def _row(self, when, charging, w, plugged=True, allow=1, mode="OFFPEAK_MAX"):
        self.con.execute("INSERT INTO ev_samples (ts, ok, charging, plugged, power_w, allow, mode) "
                         "VALUES (?,?,?,?,?,?,?)", (int(when.timestamp()), 1, int(charging),
                                                   int(plugged), w, allow, mode))

    def test_energy_priced_by_tou_window_and_sessions_counted(self):
        from solar_follower.report import daily
        now = dt.datetime.now().replace(second=0, microsecond=0)
        base = now - dt.timedelta(hours=3)
        # 2 h at 9.6 kW, one sample a minute, then a 10-min break, then 30 min more.
        # 121 charging samples = 120 one-minute steps + the step into the "stopped" row
        # (the charger was still drawing until that row), so 121 + 31 = 152 min = 24.32 kWh.
        t = base
        for i in range(121):
            self._row(t, True, 9600.0); t += dt.timedelta(minutes=1)
        self._row(t, False, 0.0); t += dt.timedelta(minutes=10)
        for i in range(31):
            self._row(t, True, 9600.0); t += dt.timedelta(minutes=1)
        self._row(t, False, 0.0)
        self.con.commit()
        e = daily.ev_energy_by_label(self.con, self.tariff, int(base.timestamp()) - 1)
        self.assertAlmostEqual(e["kwh"], 9.6 * 152 / 60, places=2)
        self.assertEqual(e["sessions"], 2)
        self.assertGreater(e["cost"], 0.0)
        self.assertAlmostEqual(sum(k for k, _ in e["by_label"].values()), e["kwh"], places=6)
        lines = daily._ev_section(self.con, self.tariff)
        self.assertTrue(any("24.32 kWh in 2 session(s)" in l for l in lines), lines)

    def test_gap_is_not_bridged_and_holds_reported(self):
        from solar_follower.report import daily
        now = dt.datetime.now()
        self._row(now - dt.timedelta(minutes=30), True, 9600.0)
        self._row(now - dt.timedelta(minutes=1), True, 9600.0)     # 29-min hole: poller was down
        self._row(now, False, 0.0, allow=0, mode="PEAK_HOLD")
        self.con.commit()
        e = daily.ev_energy_by_label(self.con, self.tariff, int(now.timestamp()) - 3600)
        self.assertAlmostEqual(e["kwh"], 9.6 / 60, places=3)      # only the 1-min step counts
        self.assertEqual(e["held_ticks"], 1); self.assertEqual(e["held_peak_ticks"], 1)
        self.assertFalse(e["charging_now"]); self.assertTrue(e["plugged_now"])

    def test_no_data_is_reported_as_no_data_not_unplugged(self):
        """The charger being unreachable is not the same fact as the car being unplugged.

        With no successful row in the window the digest used to print "now: unplugged" --
        a state nobody measured, and reassurance at exactly the wrong moment (for example when the
        poller had been dark for days on a charger whose wifi was misconfigured, and the
        digest reported the car as unplugged every morning)."""
        from solar_follower.report import daily
        now = dt.datetime.now()
        self._row(now - dt.timedelta(days=3), True, 9600.0)      # good data, but old
        self.con.commit()
        e = daily.ev_energy_by_label(self.con, self.tariff, int(now.timestamp()) - 86400)
        self.assertIsNone(e["last_ok_ts"])
        lines = daily._ev_section(self.con, self.tariff)
        joined = " ".join(lines)
        self.assertIn("NO DATA", joined)
        self.assertIn("UNKNOWN, not zero", joined)
        self.assertNotIn("unplugged", joined)
        self.assertNotIn("no charging logged", joined)

    def test_no_successful_row_ever_says_so(self):
        from solar_follower.report import daily
        now = dt.datetime.now()
        self.con.execute("INSERT INTO ev_samples (ts, ok, charging, plugged, power_w, allow, mode) "
                         "VALUES (?,0,0,0,0,1,'OFFPEAK_MAX')", (int(now.timestamp()),))
        self.con.commit()
        joined = " ".join(daily._ev_section(self.con, self.tariff))
        self.assertIn("no successful poll ever logged", joined)
        self.assertNotIn("unplugged", joined)

    def test_stale_state_is_labelled_last_known_not_now(self):
        """A row from inside the window is still not "now" if the poller died after it."""
        from solar_follower.report import daily
        now = dt.datetime.now()
        self._row(now - dt.timedelta(hours=6), False, 0.0, plugged=True)
        self.con.commit()
        lines = daily._ev_section(self.con, self.tariff)
        joined = " ".join(lines)
        self.assertIn("last known: plugged, not charging", joined)
        self.assertIn("6.0 h ago", joined)
        self.assertNotIn("now:", joined)

    def test_one_dropped_poll_neither_splits_the_session_nor_drops_its_energy(self):
        """A failed poll is absence of evidence, not a gap.

        ok=0 used to reset the continuity cursor, so a single missed poll on a flaky link
        both zeroed that minute's energy and counted the rest of the charge as a second
        session -- on the very link whose flakiness is the reason the row exists."""
        from solar_follower.report import daily
        now = dt.datetime.now().replace(second=0, microsecond=0)
        base = now - dt.timedelta(minutes=10)
        t = base
        for i in range(4):
            self._row(t, True, 9600.0); t += dt.timedelta(minutes=1)
        self.con.execute("INSERT INTO ev_samples (ts, ok, charging, plugged, power_w, allow, mode) "
                         "VALUES (?,0,0,0,0,1,'OFFPEAK_MAX')", (int(t.timestamp()),))
        t += dt.timedelta(minutes=1)                       # one dropped poll, 60 s hole
        for i in range(4):
            self._row(t, True, 9600.0); t += dt.timedelta(minutes=1)
        self._row(t, False, 0.0)
        self.con.commit()
        e = daily.ev_energy_by_label(self.con, self.tariff, int(base.timestamp()) - 1)
        self.assertEqual(e["sessions"], 1)                  # one charge, not two
        self.assertAlmostEqual(e["kwh"], 9.6 * 9 / 60, places=3)   # 9 one-minute steps, hole bridged

    def test_a_real_outage_still_breaks_continuity(self):
        """The gap tolerance is the clock, so a genuine hole is still not bridged."""
        from solar_follower.report import daily
        now = dt.datetime.now().replace(second=0, microsecond=0)
        self._row(now - dt.timedelta(minutes=40), True, 9600.0)
        self._row(now - dt.timedelta(minutes=1), True, 9600.0)     # 39-min hole
        self._row(now, False, 0.0)
        self.con.commit()
        e = daily.ev_energy_by_label(self.con, self.tariff, int(now.timestamp()) - 3600)
        self.assertEqual(e["sessions"], 2)
        self.assertAlmostEqual(e["kwh"], 9.6 / 60, places=3)

    def test_no_table_is_graceful(self):
        from solar_follower.report import daily
        con = _db.connect(os.path.join(tempfile.mkdtemp(), "e.db"))
        self.assertIn("no ev_samples yet", " ".join(daily._ev_section(con, self.tariff)))


if __name__ == "__main__":
    unittest.main()
