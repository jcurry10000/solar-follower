# Device drivers

A device driver is the part of solar-follower that talks to one make of battery or hybrid
inverter. Everything above the driver (the logger, the strategies, the pre-positioner, the load
follower and the reports) works in neutral terms: percentages of the pack's state of charge, watts
and time windows. The driver turns those into the device's own commands and fields.

This document describes the interface a driver implements, how the programs choose a driver, what
the safety gate does in front of every driver, and how to test a new driver before it touches real
equipment. `CONTRIBUTING.md` has the rules for submitting one.

## The drivers that exist

| Name | Module | What it talks to |
|---|---|---|
| `pomcube` | `solar_follower.drivers.pomcube` | A Pomcube battery over its plaintext local UDP protocol (see `docs/drivers/pomcube-protocol.md`). |
| `fake` | `solar_follower.drivers.fake` | A simulated battery in memory. The tests and the engine's preview use it. It never touches a network. The controller, the logger, the watchdog and the FILL loop refuse it unless you pass `--allow-simulated`. |

The file `src/solar_follower/drivers/_template.py` is a starting point for a new driver. It is not
registered, so it can never be selected by accident.

## How a program chooses its driver

The controller, the logger, the watchdog and the engine's FILL loop take the option
`--driver NAME`. Without the option, a program uses the environment variable `SOLAR_FOLLOWER_DRIVER`, then the same key in the `.env`
file, and then the default, which is `pomcube`.

A driver that ships inside this repository is listed in `_BUILTIN` in
`src/solar_follower/drivers/__init__.py`. A driver that you publish as your own Python package can
register itself under the entry-point group `solar_follower.drivers`, for example in your
`pyproject.toml`:

```toml
[project.entry-points."solar_follower.drivers"]
mybattery = "mybattery_driver:MyBatteryDriver"
```

A built-in name always wins over an entry point with the same name. When a driver is loaded, the
registry checks that the class is a `DeviceDriver`, that its `NAME` matches the name it was loaded
under, and that its declared capabilities are consistent (see "Capabilities" below).

## The interface

A driver is a subclass of `DeviceDriver` in `src/solar_follower/drivers/base.py`. These are its
class attributes:

| Attribute | Meaning |
|---|---|
| `NAME` | The name the driver is selected by, for example `"pomcube"`. |
| `CAPABILITIES` | A frozenset of `Capability` values: what the device can do. |
| `HOLD_INCLUDES_PV` | True when a hold of N watts means N watts of AC output in total, with the solar array counting towards it. |
| `LIMITS` | A `Limits` value: the largest hold in watts, the longest hold in seconds, the shortest gaps between writes, and whether the driver itself refuses writes after a long silence. |
| `ENV_PREFIX`, `ENV_KEYS` | The prefix of the driver's own environment variables, and a description of each one. |
| `codec` | A `SettingsCodec` that translates neutral settings into the device's fields and back. |

These are its methods:

| Method | When it is needed | What it must do |
|---|---|---|
| `__init__(env)` | always | Read the driver's settings from `env`. It must not open a connection. Raise `ValueError` naming any missing setting. |
| `read_status()` | always | Return a `StatusSnapshot`, or raise `DeviceUnavailable` once the driver's own retries are spent. |
| `read_settings()` | `READ_SETTINGS` | Return the device's settings as native fields. |
| `write_settings(patch)` | any settings capability | Apply a native patch as one transaction, without retrying it. Raise `NoAckError` when no acknowledgement came back, and `WriteRefused` when the device said no. |
| `read_holds()` | `AC_OUTPUT_HOLD` | Return `{hold_id: {"start_ts", "end_ts", "watts"}}`, or None when the list is unknown. |
| `create_hold(start, end, watts)` | `AC_OUTPUT_HOLD` | Hold the AC output at `watts` from `start` to `end` (POSIX seconds). Return `HoldResult(verified, hold_id)`. |
| `modify_hold(id, start, end, watts)` | `AC_OUTPUT_HOLD` | Change an existing hold. Return True only when a read-back shows the change. |
| `release_hold(id)` | `AC_OUTPUT_HOLD` | End a hold. Return True only when a read-back shows it is gone. |
| `read_info()` | `READ_INFO` | Return a dictionary of device information (pack health), or None. |
| `read_sample()` | optional | Return the logger's sample columns. The default builds them from `read_status()`. |
| `seconds_since_good_read()` | optional | Seconds since the device last answered, or None when unknown. |

`read_settings()` must return each field in exactly the form `codec.encode()` produces for it:
the same type and the same value. The controller writes only the fields whose read-back differs
from what it wants, so a read-back in another form (a float for an int, or a string for a number)
makes it write every field on every tick. The conformance suite checks this.

`StatusSnapshot` has these fields: `ts` (POSIX seconds), `soc_pct`, `battery_w`, `pv_w`, `grid_w`,
`load_w`, `grid_v`, `grid_present` and `raw` (the device's own reply). The sign conventions are
fixed: `battery_w` is positive while the pack discharges and negative while it charges, and
`grid_w` is positive while the house imports and negative while it exports. A reading without a
state of charge is an error. A driver must raise rather than report 0 percent, because a controller
that read 0 percent would start a grid charge on a pack whose state it does not know.

## Capabilities

A driver declares what its device can do. The controller switches off, at start-up, every feature
whose capability is missing, and it prints one line for each feature it switched off.

| Capability | What it means | What uses it |
|---|---|---|
| `READ_STATUS` | The device reports its state of charge and its power flows. Every driver must have it. | the logger, every controller |
| `READ_SETTINGS` | The device's settings can be read back. Every capability that writes settings needs it. | the write-on-change logic, the logger's hourly settings snapshot |
| `SOC_THRESHOLDS` | The discharge floor and the related thresholds can be written. | `--live` |
| `GRID_CHARGE` | The pack can be charged from the grid on request. | the pre-peak top-up and FILL |
| `AC_OUTPUT_HOLD` | The AC output can be held at a set power for a time window. | `--prepos`, `--follow`, `--follow-burst` |
| `WORK_MODE` | The self-consumption mode can be switched. | `--mode-guard` |
| `PACK_DISCHARGE_LIMIT` | The pack's discharge power can be capped. | the pack discharge limiter |
| `DEVICE_CLOCK` | The device keeps its own UTC offset, and it must be kept current. | the clock keeper |
| `NATIVE_FIELD_RESTORE` | A native field changed for an experiment can be put back. | the field-restore file |
| `MANUAL_FILL_FLAG` | The device has a "manual fill" toggle that FILL mirrors. | FILL |
| `READ_INFO` | The device reports information such as pack health. | the logger's daily information snapshot |

`validate_driver_class()` refuses a driver that declares a write capability without
`READ_SETTINGS`, or `AC_OUTPUT_HOLD` without the four hold methods and non-zero hold limits.

## Neutral settings and the codec

The strategies decide in the neutral settings of `Setting`. The driver's codec translates them. The
table shows the neutral settings and the fields the Pomcube codec writes for them.

| Setting | Unit | Pomcube field |
|---|---|---|
| `GRID_CHARGE_ENABLED` | bool | `ACDCForceCHGEN` |
| `GRID_CHARGE_START_BELOW_PCT` | percent | `ForceGridCHG_SOC` |
| `GRID_CHARGE_STOP_AT_PCT` | percent | `ForceGridStopCHG_SOC` |
| `AC_CHARGE_STOP_PCT` | percent | `ACDCStopCHGSOC` |
| `LOAD_DISCHARGE_START_PCT` | percent | `OnGridLoadDSGSOC` |
| `DISCHARGE_FLOOR_PCT` | percent | `OnGridLoadStopDSGSOC` |
| `LOW_ALARM_PCT` | percent | `LowBatterySoc` |
| `MANUAL_FILL_FLAG` | bool | `FillUp` |
| `WORK_MODE` | `WorkMode` | `DumpEnergy_En` and `Meter_En` |
| `PACK_MAX_DISCHARGE_W` | watts | `BMSMaxDSGPower` |
| `DEVICE_UTC_OFFSET_H` | whole hours | `TimeZone` |
| `DEVICE_ZONE_NAME` | IANA zone name, read only | `Location` |
| `PACK_MAX_CHARGE_W` | watts, read only | `BMSMaxCHGPower` |

A codec has these methods: `encode(settings)` returns a native patch whose keys keep the order of
the settings; `decode(native)` returns the neutral settings it can read; `quantize(setting, value)`
returns the value the device would hold after a write and a read-back; `native_keys(setting)`
returns the fields a setting is written to; `work_mode` and `work_mode_label` read the mode;
`clock_correction(native)` returns the patch that would correct the device's clock; and
`grid_present(sample_row)` says whether a logged sample shows the grid present. The base class
`SettingsCodec` is an identity codec whose field names are the neutral names. A codec lists the
settings it supports in `SUPPORTED` and raises `UnsupportedSetting` for any other.

The guardrails clamp the decided settings after they are encoded, so the comparison is made on
exactly the values that would be sent to the device.

## The safety gate

No program calls a driver's write methods directly. `solar_follower.safety.open_device()` builds the
driver and wraps it in a `SafeDevice`, and every write passes through these checks in this order:

1. **Shadow.** Unless writes were allowed, the gate prints what it would have sent and sends
   nothing.
2. **Arguments.** An empty settings patch is refused. A hold is refused when its power is below
   1 W or above the driver's `LIMITS.max_hold_w`, or when its window is empty or longer than the
   smaller of the driver's `LIMITS.max_hold_s` and one hour. A pack discharge limit above the
   driver's `LIMITS.max_pack_discharge_w` is refused when the driver knows such a maximum. The
   policy's `pack_max_discharge_w` is a limit on the pack, and a hold counts the solar array's
   output too, so the gate does not turn the pack limit into a hold ceiling. The pack is
   protected by the limiter, which writes that limit to the device. The controller lowers a slot
   to the hold ceiling before it reaches the gate, so the gate's refusal is only a backstop.
   A program that is given the policy refuses to start when the policy's pack limits are above
   the driver's pack maximum, because the limiter's release could then never be sent.
3. **Minimum interval.** Settings writes, hold writes and hold releases each have a minimum gap
   (60, 30 and 30 seconds), kept in a state file that every program shares. The gap is the larger
   of the gate's own value and the driver's `LIMITS.min_interval_s`.
4. **Daily backstop.** At most 1000 hold creates and modifies are allowed in any 24 hours. Releases
   and settings writes are never counted, because the write that is refused might be the one that
   ends a discharge or a grid charge.
5. **Read freshness.** When the device has not answered a read in the last 600 seconds, the gate
   first tries one read of its own, and it refuses the write only when that read fails. A driver
   that enforces freshness itself (`LIMITS.read_freshness_s` of 600 seconds or less) is left to
   do so, and the gate adds no read.

A write refused in steps 2 to 5 raises `WriteNotSent`, which tells the caller that nothing went
out. The controllers' own daily caps, clamps and peak rules sit above the gate and are unchanged
by it.

## Testing a driver

The conformance suite in `tests/conformance/driver_suite.py` checks every driver the same way.
Write a test case that inherits from `DriverConformance` and from `unittest.TestCase`, and that
implements `make()`. `make()` returns the driver and a test double of the device. The double
answers the driver's requests and has these methods: `set_state(soc_pct, pv_w, load_w,
battery_w)`, `advance(seconds)`, `clock()`, `offline(on)`, `drop_next_ack(n)`,
`lose_next_write(n)`, `refuse_next_write(n)`, `echo_stale_window(on)` and `writes()`.
`tests/test_conformance_pomcube.py` and `tests/test_conformance_fake.py` are two worked examples.

The suite checks that building the driver opens no connection, that the sign conventions and the
energy balance hold, that an offline device raises `DeviceUnavailable`, that every supported
setting survives an encode and a decode, that a lost acknowledgement and a refusal are reported as
such, and that holds can be created, modified, released and left to expire. A check for a
capability the driver does not declare is skipped.

Run the whole suite before you send any write to real equipment, and then run the controller in
shadow mode against your device for at least a week:

```bash
export PYTHONPATH="$PWD/src"
python3 -m unittest discover -s tests
python3 -m solar_follower.logger.battery --driver mybattery --once
python3 -m solar_follower.adaptive.controller --driver mybattery --once
```

## What works only with the Pomcube driver

Some parts of the project still speak the Pomcube protocol or its field names directly:

- The Home Assistant (MQTT), Apple Home (HomeKit) and evcc bridges. They stop with a message when
  another driver is selected.
- The command `python3 -m solar_follower.drivers.pomcube.protocol`, which is the Pomcube driver's
  own diagnostic tool.
- The watchdog's mode alarm and its force-charge-in-peak alarm, which read the Pomcube mode and
  force-charge fields. The watchdog switches both alarms off when another driver is selected.
- The controller's shadow log of the self-consumption mode, which reads the Pomcube mode fields.
  With another driver it reports the mode as unknown.
- The constants of the pre-positioner and the load follower were measured on a Pomcube unit, for
  example the unit's 15-second scheduler tick. They are starting points for another device, not
  facts about it.
