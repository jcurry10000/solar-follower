"""Offline tests for ecobee equipmentStatus parsing (no network, no requests dep)."""
import json, os, sqlite3, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.logger import ecobee as e

def therm(equip, at=740, dh=670, dc=740, mode="cool", hum=56):
    return {"equipmentStatus": equip, "settings": {"hvacMode": mode},
            "runtime": {"actualTemperature": at, "actualHumidity": hum,
                        "desiredHeat": dh, "desiredCool": dc}}

class TestEcobeeParse(unittest.TestCase):
    def test_cooling_camelcase(self):   # the real bug: compCool1 must match
        r, eq = e._row(therm("compCool1,fan"))
        self.assertEqual((r["cool_on"], r["fan_on"], r["heat_on"]), (1, 1, 0))
        self.assertEqual(eq, "compCool1,fan")
    def test_heating_camelcase(self):
        r, _ = e._row(therm("heatPump2,fan", mode="heat"))
        self.assertEqual((r["heat_on"], r["cool_on"]), (1, 0))
    def test_auxheat(self):
        r, _ = e._row(therm("auxHeat1"))
        self.assertEqual(r["heat_on"], 1)
    def test_idle(self):
        r, _ = e._row(therm(""))
        self.assertEqual((r["heat_on"], r["cool_on"], r["fan_on"]), (0, 0, 0))
    def test_scaling(self):
        r, _ = e._row(therm("", at=736, dh=670, dc=740))
        self.assertEqual((r["indoor_f"], r["desired_heat_f"], r["desired_cool_f"]),
                         (73.6, 67.0, 74.0))


def therm_with_sensors(remote_sensors):
    t = therm("")
    t["remoteSensors"] = remote_sensors
    return t


def rs(id_, name, type_="ecobee3_remote_sensor", temp=None, occupied=None,
       humidity=None, in_use=None):
    caps = []
    if temp is not None:
        caps.append({"type": "temperature", "value": str(temp)})
    if occupied is not None:
        caps.append({"type": "occupancy", "value": "true" if occupied else "false"})
    if humidity is not None:
        caps.append({"type": "humidity", "value": str(humidity)})
    d = {"id": id_, "name": name, "type": type_, "capability": caps}
    if in_use is not None:
        d["inUse"] = in_use
    return d


class TestSensorRows(unittest.TestCase):
    def test_occupied_and_temp(self):
        t = therm_with_sensors([rs("rs:100", "Bedroom", temp=745, occupied=True)])
        rows = e._sensor_rows(t)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Bedroom")
        self.assertEqual(rows[0]["temp_f"], 74.5)
        self.assertEqual(rows[0]["occupied"], 1)

    def test_unoccupied(self):
        t = therm_with_sensors([rs("rs:101", "Guest Room", temp=700, occupied=False)])
        self.assertEqual(e._sensor_rows(t)[0]["occupied"], 0)

    def test_missing_capability_is_none_not_unoccupied(self):
        t = therm_with_sensors([rs("rs:1", "Thermostat", type_="thermostat", temp=720)])
        row = e._sensor_rows(t)[0]
        self.assertIsNone(row["occupied"])
        self.assertEqual(row["temp_f"], 72.0)

    def test_no_remote_sensors_key(self):
        self.assertEqual(e._sensor_rows(therm("")), [])

    def test_multiple_sensors(self):
        t = therm_with_sensors([
            rs("rs:1", "Living Room", temp=730, occupied=True),
            rs("rs:2", "Office", temp=710, occupied=False),
        ])
        rows = e._sensor_rows(t)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["name"] for r in rows}, {"Living Room", "Office"})

    def test_humidity_and_in_use(self):
        t = therm_with_sensors([rs("rs:1", "Thermostat", type_="thermostat",
                                   temp=720, humidity=45, in_use=True)])
        row = e._sensor_rows(t)[0]
        self.assertEqual(row["humidity_pct"], 45.0)
        self.assertEqual(row["in_use"], 1)

    def test_humidity_absent_is_none(self):
        row = e._sensor_rows(therm_with_sensors([rs("rs:1", "Guest Room", temp=700)]))[0]
        self.assertIsNone(row["humidity_pct"])

    def test_in_use_absent_is_none_not_false(self):
        row = e._sensor_rows(therm_with_sensors([rs("rs:1", "Guest Room", temp=700)]))[0]
        self.assertIsNone(row["in_use"])

    def test_raw_capability_preserved(self):
        t = therm_with_sensors([rs("rs:1", "Guest Room", temp=700, occupied=True)])
        row = e._sensor_rows(t)[0]
        parsed = json.loads(row["raw"])
        self.assertEqual({c["type"] for c in parsed}, {"temperature", "occupancy"})


class TestOccupancySummary(unittest.TestCase):
    def _occ_summary(self, sensor_specs):
        known = [o for o in sensor_specs if o is not None]
        return (int(any(known)) if known else None, sum(known) if known else None)

    def test_any_and_count_mixed(self):
        self.assertEqual(self._occ_summary([True, False, True]), (1, 2))

    def test_none_occupied(self):
        self.assertEqual(self._occ_summary([False, False]), (0, 0))

    def test_no_occupancy_capable_sensors(self):
        self.assertEqual(self._occ_summary([None, None]), (None, None))


class TestCurrentHold(unittest.TestCase):
    def test_running_hold_found(self):
        t = {"events": [{"type": "hold", "running": True,
                          "coolHoldTemp": 740, "heatHoldTemp": 680}]}
        self.assertEqual(e.current_hold(t), (74.0, 68.0))

    def test_no_running_hold(self):
        t = {"events": [{"type": "hold", "running": False,
                          "coolHoldTemp": 740, "heatHoldTemp": 680}]}
        self.assertIsNone(e.current_hold(t))

    def test_no_events(self):
        self.assertIsNone(e.current_hold({}))


class TestLogOnceEndToEnd(unittest.TestCase):
    """log_once() against a real (temp-file) SQLite DB, with the network mocked out --
    proves the rows/columns actually land, and that an old-schema DB gets migrated."""

    def setUp(self):
        import tempfile
        self.dbpath = tempfile.mktemp(suffix=".db")

    def tearDown(self):
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)

    def _fake_thermostat(self):
        return {"thermostatList": [{
            "name": "Downstairs", "equipmentStatus": "compCool1,fan",
            "settings": {"hvacMode": "cool"},
            "runtime": {"actualTemperature": 736, "actualHumidity": 50,
                        "desiredHeat": 670, "desiredCool": 740},
            "remoteSensors": [
                rs("rs:1", "Living Room", temp=738, occupied=True, humidity=48, in_use=True),
                rs("rs:2", "Guest Room", temp=705, occupied=False),
            ],
        }]}

    def _log_once_mocked(self):
        from unittest import mock
        db = e.init_db(self.dbpath)
        self.addCleanup(db.close)
        with mock.patch.object(e, "_access_token", return_value="tok"), \
             mock.patch.object(e, "read_thermostat", return_value=self._fake_thermostat()):
            ok = e.log_once(db, "unused-token-path")
        return db, ok

    def test_hvac_summary_columns_populated(self):
        db, ok = self._log_once_mocked()
        self.assertTrue(ok)
        row = db.execute("SELECT any_occupied, occupied_count FROM hvac").fetchone()
        self.assertEqual(row, (1, 1))

    def test_sensor_rows_populated(self):
        db, _ = self._log_once_mocked()
        rows = db.execute("SELECT name, occupied, temp_f, humidity_pct, in_use "
                          "FROM sensors ORDER BY name").fetchall()
        self.assertEqual(rows, [
            ("Guest Room", 0, 70.5, None, None),
            ("Living Room", 1, 73.8, 48.0, 1),
        ])

    def test_migration_adds_columns_to_old_schema_db(self):
        # simulate a DB created before these columns existed
        db = sqlite3.connect(self.dbpath)
        db.execute("CREATE TABLE hvac (ts INTEGER PRIMARY KEY, ok INTEGER)")
        db.execute("CREATE TABLE sensors (ts INTEGER, sensor_id TEXT, PRIMARY KEY (ts, sensor_id))")
        db.commit(); db.close()
        db = e.init_db(self.dbpath)  # should ALTER TABLE, not raise
        self.addCleanup(db.close)
        hvac_cols = {r[1] for r in db.execute("PRAGMA table_info(hvac)")}
        sensor_cols = {r[1] for r in db.execute("PRAGMA table_info(sensors)")}
        self.assertTrue({"any_occupied", "occupied_count"} <= hvac_cols)
        self.assertTrue({"humidity_pct", "in_use", "raw"} <= sensor_cols)


if __name__ == "__main__":
    unittest.main()
