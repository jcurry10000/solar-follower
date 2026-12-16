# Setting up solar-follower

This guide takes you from a fresh clone to a controller that runs on its own. It is written for
a Pomcube battery, which is the system with a driver today. For another system, first read
`docs/DRIVERS.md`. The guide assumes a Raspberry Pi or any other Linux machine with Python 3.10 or
newer and systemd. Every step is read-only until the section "Go live". Read the safety notes in
`README.md` first.

Throughout this guide, `<repo>` is the directory you cloned this repository into, and `<data>` is
your data directory (`~/solar-follower-data` unless you set `SOLAR_FOLLOWER_DATA_DIR`). The
database is `<data>/solar_follower.db` unless you set `SOLAR_FOLLOWER_DB` to another file. When you
use the systemd units, keep the database inside the data directory, because the units may write
only there. The device driver is `pomcube` unless you set `SOLAR_FOLLOWER_DRIVER` or pass
`--driver`.

## 1. Requirements

- A Pomcube battery on the same local network (the same broadcast domain) as the machine that
  will run the software. A Wi-Fi bridge or a router that puts the unit behind NAT breaks the
  protocol. Test with the read-only status command in step 5 before you install anything.
- Python 3.10 or newer. The protocol client, the logger and the rule-based controller need nothing
  beyond the standard library.
- Optional packages, installed only for the parts you use: `numpy` and `scipy` (the
  linear-programming dispatcher and some tests), `requests` (the ecobee collector), `paho-mqtt`
  (Home Assistant), `HAP-python` (Apple Home), `tinytuya`, `qrcode` and `tuya-device-sharing-sdk`
  (the EV charger). For example: `python3 -m pip install -e ".[lp,ui]"`.

```bash
git clone <url-of-this-repository> solar-follower
cd solar-follower
export PYTHONPATH="$PWD/src"     # or: python3 -m pip install -e .
python3 -m unittest discover -s tests
```

The tests need no network and no battery. Tests that need `scipy` are skipped when it is missing.

## 2. Create your configuration files

```bash
cp .env.example .env
cp config/policy.example.json config/policy.json
cp config/rateplan.example.json config/rateplan.json
cp config/telemetry.example.json config/telemetry.json     # only for Home Assistant / Apple Home
```

The files `.env` and `config/*.json` (except the `*.example.json` files) are ignored by git, so
your values stay on your machine. Never commit them, and never paste the contents of `.env` into
an issue or a chat.

## 3. Find your DevCode

The unit identifies itself with a **DevCode**, which is different from the serial number printed
on the label. Commands that carry the serial number get no reply.

1. Preferred: use the DevCode shown for your device in your account on the vendor's app or web
   page (the field is named `DevCode`). This repository does not talk to the vendor's cloud, so
   this is the only step that uses your vendor account, and you do it once by hand.
2. Alternative, unverified on every firmware: stop the programs that use the unit's port, and
   listen passively with `python3 tools/find_devcode.py --seconds 120`. The tool sends nothing.
   It prints the DevCode only if the unit sends frames without being asked. If it prints
   nothing, use option 1.

Put the DevCode in `.env` as `POMCUBE_DEV_CODE`. Treat it like a password for the unit: the
protocol has no other authentication (see `SECURITY.md`).

## 4. Find the unit's address (usually nothing to do)

You do not have to configure an address. When `POMCUBE_LOCAL_IP` is empty or missing, the first
read sends a broadcast request on every local IPv4 network and adopts the address of the one unit
that answers with your DevCode. The address is remembered in `<data>/unit_addr.json`, and it is
searched again when three reads in a row get no answer.

If your network blocks broadcasts, or you prefer a fixed address, reserve an address for the unit
in your router and put it in `.env` as `POMCUBE_LOCAL_IP`.

## 5. Read the unit, read-only

```bash
python3 -m solar_follower.drivers.pomcube.protocol status
python3 -m solar_follower.drivers.pomcube.protocol config
python3 -m solar_follower.drivers.pomcube.protocol timers
```

`status` prints a JSON tree with your state of charge and the power flows. Identifier fields are
masked unless you add `--show-ids`. If you get "no answer from the unit", check, in this order:
the DevCode, that the machine and the unit are on the same network, that no other program already
holds port 11018, and that your firewall allows UDP on port 11018 in both directions.

Read the configuration carefully. The values `config/policy.json` uses for the safety floor and
the charge limits must be consistent with the minimum-state-of-charge fields of your unit.

To save a complete read-only inventory of everything the code can read, run
`python3 tools/inventory.py`. It writes a file in `<data>` and prints no identifiers. Do not
publish that file.

## 6. Describe your rate plan

The controllers decide from your time-of-use prices, so the rate plan must match your bill. You
have two choices.

**By hand.** Edit `config/rateplan.json`. The example is a made-up plan named `EXAMPLE-TOU`; replace
every number. Each season has a name, a start and end day (`MM-DD`, inclusive, may wrap the year
end) and a list of windows. A window has `start_h` and `end_h` (local hours, 0 to 24), `days`
(`all`, `weekday` or `weekend`), `price` in dollars per kWh, a `label`, a `peak` flag and an
optional `export_price`. Windows flagged `peak: true` are the ones the controller protects. At the
top level, `fixed_daily`, `nbc_per_kwh`, `tax_frac`, `monthly_credit` and `export_credit_blended`
describe the charges that are not in the windows. The loader is `load_tariff` in
`src/solar_follower/common/rateplan.py`.

**From the OpenEI rate database.** The tool `solar_follower.common.urdb_plan` reads the public OpenEI
Utility Rate Database (it needs internet, downloads about 15 MB once, and needs no account):

```bash
python3 -m solar_follower.common.urdb_plan --search "<your utility name>"
python3 -m solar_follower.common.urdb_plan --rate-id <ID_FROM_THE_SEARCH> --dry-run
```

The database gives the time windows and the energy prices. It does not give fixed charges, taxes,
export credit or a separate generation supplier's rates. Put those in
`config/rateplan.overrides.json` (copy `config/rateplan.overrides.example.json`). When the
dry-run output matches a real bill of yours, run the same command without `--dry-run` to write
`config/rateplan.json`. Because it reads a very large file, run this on a laptop and copy the
result to the Pi. Always compare the generated windows with your own bill.

## 7. Describe your policy

`config/policy.json` holds the three floors and the charge settings. The numbers in the example
were tuned on one installation; set them for yours:

- `safety_soc_pct` is the floor nothing is ever set below.
- `reserve_floor_pct` is the reserve kept off-peak.
- `peak_target_floor_pct` is how deep the pack may drain during the peak.
- `full_target_pct`, `battery_capacity_kwh`, `charge_power_kw` and `charge_derate` drive the
  pre-peak top-up, which grid-charges just in time to reach a full pack at the start of the peak.

Keys you leave out keep the built-in defaults, and keys that start with an underscore are notes.

## 8. Run the logger

The logger is read-only. It stores one row per minute (every 15 seconds inside the peak window)
in a SQLite database. Run it for at least a week before you trust any decision, because the
controllers learn the house's load profile from it.

```bash
python3 -m solar_follower.logger.battery --db "$HOME/solar-follower-data/solar_follower.db" --once      # one sample
python3 -m solar_follower.logger.battery --db "$HOME/solar-follower-data/solar_follower.db" --rate config/rateplan.json
```

Optional collectors:

- Weather (Open-Meteo, no key): set `SOLAR_FOLLOWER_LAT` and `SOLAR_FOLLOWER_LON` (or `SOLAR_FOLLOWER_ZIP`) in `.env`
  to your own location, then `python3 -m solar_follower.logger.weather --once`.
- ecobee thermostat: `python3 -m solar_follower.logger.ecobee --login` once, then
  `python3 -m solar_follower.logger.ecobee`. It signs in with your own ecobee account and keeps the tokens in
  `<data>`. It only reads unless you start the climate controller with `--live`.

## 9. Install the services

On a Raspberry Pi or other systemd machine:

```bash
bash deploy/provision.sh --weather --controller --watchdog
```

This checks that `POMCUBE_DEV_CODE` is set, does one read, renders the unit files in
`deploy/systemd/` with your user name, repository path and data directory, and starts them. The
options are listed by `bash deploy/provision.sh --help`. To copy the code to another machine first,
use `bash deploy/push-to-host.sh user@host`; it never copies `.env`, so create that file on the
remote machine yourself.

`--controller` installs `solar-follower-adaptive.service` in **shadow mode**, which writes nothing.
`--watchdog` pages you through ntfy when something is wrong, and needs `config/notify.json`
(copy `config/notify.example.json` and choose a long random topic name, because the topic name is
the only secret of that service). `--report` adds a daily digest through the same channel.

Check on the logger and the controller with:

```bash
systemctl status solar-follower-logger solar-follower-adaptive --no-pager
journalctl -u solar-follower-adaptive -f
```

## 10. Run the controller in shadow mode

The controller has five independent switches, and each one is `off`, `shadow` or `live` (the main
one is just `--live` or not). In shadow mode the controller computes what it would do, logs it and
writes **nothing** to the unit. Run it that way first, read what it decided, and compare it with
what your house actually did.

```bash
python3 -m solar_follower.adaptive.controller --db "$HOME/solar-follower-data/solar_follower.db" \
    --state "$HOME/solar-follower-data/bridge_state.json" --rate config/rateplan.json \
    --policy config/policy.json --strategy rule --interval 300 --once
```

What the switches mean:

| Switch | What it controls when `live` |
|---|---|
| `--live` | Applies the selected strategy's configuration changes (reserve floors, forced charge), clamped by the policy floors and the 60 second write limit. |
| `--prepos` | Covers an air-conditioner compressor start in the peak window with a timer slot. |
| `--follow` | Holds one continuous timer slot under the house's baseline load off-peak, so that the pack, not the grid, covers it. |
| `--follow-burst` | Gives the live follower faster resizing options. `shadow` runs a second follower beside the live one and logs what it would have written. |
| `--mode-guard` | Restores Self Sufficiency mode when the unit reads back a different mode. |

To judge what the shadow runs would have done, use the tools that replay logged days:

```bash
python3 tools/scoreboard.py                    # compares strategies against your meter's logged data
python3 tools/follow_replay.py --days 7        # what the load follower would have done on logged days
python3 tools/follow_shadow_judge.py           # compares the burst-option shadow with the live follower
python3 tools/curtailment.py --days 14         # is the array being throttled at a full pack
```

## 11. Go live

Go live only after you have read the shadow logs for at least a week, and only one switch at a time.
Be present for the first live peak, and know how to stop: `sudo systemctl stop solar-follower-adaptive`
stops the controller, but the unit keeps the last configuration written to it, so write your
previous values back if you want the unit to return to how it was. Keep a copy of your
configuration from before the first live run (the logger stores one every hour in the
`config_snap` table of its database, and `python3 -m solar_follower.drivers.pomcube.protocol config` prints the
current one).

1. Edit `ExecStart` in `/etc/systemd/system/solar-follower-adaptive.service` (or use
   `sudo systemctl edit --full solar-follower-adaptive`) and change one switch from `shadow` to `live`, or
   add `--live`.
2. `sudo systemctl daemon-reload && sudo systemctl restart solar-follower-adaptive`.
3. Watch `journalctl -u solar-follower-adaptive -f` through at least one full day, including a peak.

All writes are clamped by the policy floors, pass through the safety gate in
`src/solar_follower/safety.py` (which spaces them by minimum intervals and caps the hold power and
length), and are verified against a read-back, but none of that replaces your own judgement.

## 12. Home Assistant, Apple Home and evcc (optional)

These three bridges speak the Pomcube protocol and its field names directly, so they work only with
the `pomcube` driver. Each of them stops with a message when another driver is selected.

- **Home Assistant through MQTT:** `bash deploy/provision-ha.sh --docker` starts Mosquitto and Home
  Assistant in Docker and installs `solar-follower-mqtt.service`. Without `--docker`, point
  `--mqtt-host` in the unit file at a broker you already run. In Home Assistant add the MQTT
  integration; the battery appears with sensors, a discharge-floor number and two FILL switches.
  Try it without hardware: `python3 homeassistant/pomcube_mqtt.py --sim --dry`.
- **Apple Home:** add `--homekit` to the same script. The setup code is printed by
  `journalctl -u solar-follower-homekit`.
- **evcc:** `evcc/evcc.dist.yaml` is a template that runs `evcc/pomcube_adapter.py` as a custom
  battery meter. Battery writes from evcc are ignored unless you set `SOLAR_FOLLOWER_ALLOW_WRITES=1`.
  Try `python3 evcc/pomcube_adapter.py get soc --sim`.

The FILL switches and the slider only change the shared state file. They take effect when the
controller runs in live mode.

## 13. EV charger (optional)

The EV controller talks to a Tuya-based charger over the local network. It holds the charge off
the peak window and, in `solar_surplus` mode, charges from surplus. It needs the charger's address,
device id and **local key** in `.env` (`EV_TUYA_IP`, `EV_TUYA_ID`, `EV_TUYA_KEY`). To get the local
key with only the Smart Life or Tuya Smart app, no developer account:

```bash
python3 -m pip install tuya-device-sharing-sdk "qrcode[pil]" tinytuya
python3 tools/tuya_localkey_qr.py --qr-png qr.png
```

Open `qr.png`, scan it in the app, and the tool proves the key against your charger before it
reports success. The key changes whenever you re-pair the charger in the app. Then copy
`config/ev.example.json` to `config/ev.json`, check the data-point map against
`python3 -m solar_follower.ev.controller --dump`, and install the service in shadow mode with
`bash deploy/provision-ev.sh`. Only add `--live` once the dump matches your charger.

## 14. Troubleshooting

- **No answer from the unit.** See step 5. Run `python3 -m solar_follower.drivers.pomcube.protocol status --host <ip>`
  to bypass discovery.
- **Values missing from Home Assistant or Apple Home tiles.** Compare `config/telemetry.json` with
  the paths in `python3 -m solar_follower.drivers.pomcube.protocol status` and correct the field names.
- **Two programs fighting over the port.** Only one long-lived process may bind port 11018 at a time,
  and all programs in this repository share a lock; do not run your own listener beside them.
- **The unit's peak window is an hour off after a clock change.** The controller keeps the unit's
  `TimeZone` field current when it runs live. In shadow mode it only reports.
