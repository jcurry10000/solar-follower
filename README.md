# solar-follower

solar-follower is a source-available house energy optimizer for homes with solar panels and a home
battery. It is free for noncommercial use, and selling it or any other commercial use needs a written
licence (see "Licence" and "Commercial licences" below). It follows the house load with the battery outside the peak and holds charge for the
peak. Pomcube is the first supported solar battery system, and drivers for other systems are encouraged to be submitted.

The programs talk to the battery through a device driver. The solar battery system driver talks to the battery
directly over your local network, so it needs no vendor account, no vendor cloud and no internet
connection to read the battery or to control it. A driver for another battery or inverter plugs into
the same interface, and `docs/DRIVERS.md` explains how to write one.

On top of the driver there is a logger, a time-of-use aware controller, an optional thermostat and
EV-charger coordinator, reports, and bridges to Home Assistant, Apple Home and evcc. Every
controller starts in a mode where it only decides and logs, and you switch each one to live
separately.

This is an independent project. It is **not affiliated with, endorsed by or supported by the
manufacturer or vendor of any battery it supports**. "Pomcube" is used only to say which devices
the first driver talks to.

## Safety: read this first

**This software can write to a battery inverter.** A wrong setting can empty the battery before a
peak, charge it from the grid at the most expensive hour, interrupt the house's power output, or
interact badly with the unit's firmware. It comes with no warranty (see `LICENSE.md`). You use it at
your own risk, on equipment you own, and you are responsible for the result, including any effect
on your warranty, your utility agreement and your insurance.

- Start read-only. The logger and the command `python3 -m solar_follower.drivers.pomcube.protocol status` never
  write.
- Run every controller in shadow mode (the shipped default) for at least a week. Read what it
  would have done before you let it do anything.
- Go live one switch at a time, and be present for the first live peak.
- The local protocol has no authentication. Anyone on your network who knows the device's
  DevCode can read the unit and change its settings. Keep the unit off untrusted networks. See
  `SECURITY.md`.
- Every number in `config/*.example.json` and in the constants of the controllers was tuned on one
  installation. They are starting points, not recommendations for your house.

## What it does

- **Device drivers** (`solar_follower.drivers`): one interface for reading a battery's status and
  settings, changing its settings, and holding its AC output at a set power for a time window.
  Each driver declares what its device can do, and the controller switches off any feature the
  device cannot support. The drivers today are `pomcube` and `fake` (a simulated battery for tests
  and previews).
- **Pomcube driver** (`solar_follower.drivers.pomcube`): reads status and configuration, patches
  the configuration, and creates, modifies and deletes schedule slots, over plaintext UDP on your
  LAN. It finds the unit by broadcast discovery, verifies its own writes by reading them back, and
  shares the unit's single reply port safely between programs.
- **Safety gate** (`solar_follower.safety`): every write from every program passes through it. It
  keeps shadow mode, refuses holds above the device's or the policy's power limit or longer than an
  hour, spaces writes by minimum intervals, and refuses a write when the device has not answered a
  read recently.
- **Logger** (`solar_follower.logger`): read-only samples into SQLite, every minute and every 15 seconds in
  the peak window. Optional collectors for outdoor weather (Open-Meteo, no key) and an ecobee
  thermostat.
- **Adaptive controller** (`solar_follower.adaptive`): decides, from your rate plan, a day-ahead load
  forecast and the pack's measured state, when to hold charge for the peak, when to top up from the
  grid, and when to cover loads from the pack. Parts: a rule-based strategy with a pre-peak top-up,
  an optional linear-programming strategy, an HVAC pre-positioner that covers a compressor start
  with a timer slot, an off-peak load follower that holds a slot under the baseline load, a mode
  guard, and a back-test and scoring harness (`tools/scoreboard.py`, `tools/follow_replay.py`).
- **Climate controller** (`solar_follower.climate`, optional): an occupancy-aware ecobee setpoint
  controller that can pre-cool before a peak.
- **EV coordinator** (`solar_follower.ev`, optional): coordinates a Tuya-based EV charger with the peak
  window and the battery.
- **Reports** (`solar_follower.report`): a daily digest and a watchdog that pages you (through ntfy.sh)
  when the unit leaves Self Sufficiency mode or the array sits idle at a full pack.
- **Bridges:** Home Assistant through MQTT with discovery (`homeassistant/`), Apple Home through
  HAP-python (`homekit/`) and an evcc script adapter (`evcc/`). The bridges work only with the
  Pomcube driver, and they stop with a message when another driver is selected.

## Tested on

One installation: a single Pomcube battery unit with a lithium iron phosphate pack of about
20 kWh and a roof array, on a US time-of-use plan, controlled from a Raspberry Pi 3B+ on the same
wired network, plus a Tuya-based EV charger and an ecobee thermostat. The firmware version was not
recorded. Other models, firmware versions and countries have not been tried. If the status reply
of your unit differs from `docs/drivers/pomcube-protocol.md`, please say so in an issue (without
identifiers). No other system has been tried, because no other driver exists yet.

## Quick start

```bash
git clone <url-of-this-repository> solar-follower && cd solar-follower
export PYTHONPATH="$PWD/src"
python3 -m unittest discover -s tests                  # no network and no battery needed
python3 -m solar_follower.adaptive.engine --hour 17    # a preview on the simulated battery
cp .env.example .env                                   # then set POMCUBE_DEV_CODE
python3 -m solar_follower.drivers.pomcube.protocol status   # read-only, on a Pomcube unit
```

The full walkthrough, including how to find your DevCode, build your rate plan, install the
services, run in shadow mode and go live, is in `docs/HOWTO-SETUP.md`.

## Configuration

| File | Purpose |
|---|---|
| `.env` (from `.env.example`) | Identity and secrets: the driver's own values (for Pomcube, `POMCUBE_DEV_CODE` and the optional `POMCUBE_LOCAL_IP`), `SOLAR_FOLLOWER_DRIVER`, `SOLAR_FOLLOWER_DATA_DIR`, `SOLAR_FOLLOWER_DB`, your own location for the weather (`SOLAR_FOLLOWER_LAT` and `SOLAR_FOLLOWER_LON`, or `SOLAR_FOLLOWER_ZIP`), and the optional EV, MQTT and ecobee values. |
| `config/rateplan.json` | Your time-of-use plan. The example is a made-up plan named `EXAMPLE-TOU`. Build yours by hand or with `solar_follower.common.urdb_plan`. |
| `config/policy.json` | Reserve and safety floors, charge limits and pack size. |
| `config/telemetry.json` | Maps status fields to the Home Assistant and Apple Home tiles. |
| `config/ev.json`, `config/climate_policy.json`, `config/notify.json` | Optional EV, thermostat and notification settings. |

Only the `*.example.json` files are in the repository. Your own files are ignored by git.

## How it works

The strategies decide in neutral settings, such as "discharge floor 30 percent" or "grid charging
off". The driver's codec turns them into the device's own fields, and the safety gate checks every
write before the driver sends it. A driver also declares its capabilities, and the controller
switches off at start-up any feature whose capability is missing, with a line in the log that says
so. `docs/DRIVERS.md` describes the interface.

A Pomcube unit answers plaintext JSON commands on UDP port 11018 and identifies you by its DevCode.
The driver discovers the unit by broadcasting a status request to each local network. Because the
unit always replies to port 11018, programs take turns on that port with a file lock. Writes go only
to an address that answered a read recently, and they are checked against a read-back.
`docs/drivers/pomcube-protocol.md` has the details.

The controller runs every five minutes, plus a 15 second sub-tick while it could act in the peak
window. Each tick reads the logger's rows, forms a decision, and clamps it by the policy floors.
Decisions that would change the unit's configuration or schedule are sent only for the switches you
set to `live`. In `shadow`, the decision is logged and nothing is sent.

## Running the controller safely

The five switches of `python3 -m solar_follower.adaptive.controller` are `--live`, `--prepos`, `--follow`,
`--follow-burst` and `--mode-guard`. The option `--driver` selects the device driver. Except for `--live`, each takes `off`, `shadow` or `live`. The
provided systemd unit starts with none of them live. Run it like that, read what it logs, and use the
replay tools in `tools/` to judge the decisions against your own logged days. Then enable one
switch, watch a full day including a peak, and only then consider the next.

## Limitations

- Only one real driver exists, for Pomcube units, and it uses only the local LAN transport. There
  is no cloud transport, and the unit must be on the same network as the machine that controls it.
- The protocol is known from observation of one installation. Fields can differ between firmware
  versions, and some paths in the status reply (for example grid voltage) are absent on some
  firmware.
- The unit does not apply daylight saving by itself. The live controller keeps the unit's `TimeZone`
  field current, but only for zones whose offset is a whole number of hours.
- A control loop on a Wi-Fi link loses datagrams. The client retries reads, but a control loop
  that depends on a poor link will sometimes act on old data.
- If the machine that runs the controller loses power or its network link, nothing can control the
  unit. A write that limits the unit's output (the pack discharge limiter) cannot release itself
  until the controller is running again, so power the controller from a source that survives an
  outage, or leave the limiter off.
- The rate-plan tools are built around US-style time-of-use plans, and prices are in dollars.
- The tests that need `scipy` are skipped when it is not installed.

## Layout

```
src/solar_follower/common/           environment loading, SQLite, rate-plan model, rate limiting, port lock
src/solar_follower/drivers/          the driver interface, the registry, the fake driver and a template
src/solar_follower/drivers/pomcube/  the Pomcube driver: protocol, discovery, codec, clock keeper
src/solar_follower/safety.py         the safety gate that every write passes through
src/solar_follower/logger/           battery, weather and ecobee collectors
src/solar_follower/adaptive/         the controller, strategies, pre-positioner, load follower, mode guard
src/solar_follower/climate/          thermostat controller
src/solar_follower/ev/               EV charger controller
src/solar_follower/report/           daily digest, watchdog, strategy page
homeassistant/ homekit/ evcc/        bridges (Pomcube only)
tools/                               replay, scoring, inventory and helper scripts
deploy/                              systemd units and provisioning scripts
config/                              example configuration only
docs/                                setup guide, driver guide, protocol notes
tests/                               offline unit tests, golden recordings, driver conformance suite
```

## Wanted: drivers for other systems

Only one driver for a real battery exists today, so the most useful contribution is a driver for
the battery or inverter that you own. A first useful driver is read-only: it implements only the
reading of the device's status, and it declares no other capability. With that alone, the logger
and the reports work for your system, and nothing can write to the device. Further capabilities can
follow one at a time. `CONTRIBUTING.md` explains how to submit a driver and lists the steps for
writing one, and `docs/DRIVERS.md` describes the interface.

If you own a system but cannot write code, open an issue with the "Driver request" form. Describe
the brand and model of the system and which local interface it offers (for example Modbus TCP, a
local HTTP API, MQTT or RS-485), and link to public documentation of that interface. Do not put
serial numbers, addresses or keys in the issue. Another contributor can then write the driver, and
you can help by testing it on your system.

## Contributing and security

`CONTRIBUTING.md` explains how to submit a change through a GitHub pull request. See also
`SECURITY.md`.

## Licence

solar-follower is source-available. It is not open source, because the licence does not allow
commercial use. The licence is the PolyForm Noncommercial License 1.0.0 with one additional
condition, the Share-Alike Condition. `LICENSE.md` contains the full text, and its plain-words
summary says the following.

- Anyone may use the software for free for any noncommercial purpose, such as at home, for a
  hobby, to learn, for research, or in a charity, school, public research body or government body.
- You may change the software, write new drivers for it and give copies to other people.
- You may not sell the software, or use it for any other commercial purpose, unless jcurry10000
  has given you a separate commercial licence in writing.
- If you give a changed version of the software, or a new work based on it, to anyone, you must
  give it under the same terms and publish its complete source code where anyone can get it for
  free.
- Every copy must keep the Required Notice line and a copy of the terms.
- The software comes with no warranty of any kind.

The summary is not part of the licence. The text in `LICENSE.md` is what counts.

## Commercial licences

Selling the software, or using it commercially, needs a written licence from jcurry10000. Selling
it, including it in a product or service that you sell, and charging customers to install or run it
are all commercial uses. To ask for a licence, open an issue in this repository with the
"Commercial licence enquiry" form. Give only the name of your organisation and what it wants to do.
jcurry10000 will reply in the issue with a private way to continue. The issue is public, so do not
put an e-mail address, a telephone number or any other private contact detail in it.
