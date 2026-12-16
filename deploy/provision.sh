#!/usr/bin/env bash
# Install the Pomcube logger, and optionally the other services, as systemd units on this
# machine (a Raspberry Pi or any Linux box with systemd). Idempotent: safe to run again.
# The logger is read-only and needs no Python packages beyond the standard library.
#
#   bash deploy/provision.sh [--weather] [--controller] [--watchdog] [--report]
#                            [--ecobee] [--climate]
#
#   --weather     outdoor weather collector (needs SOLAR_FOLLOWER_LAT and SOLAR_FOLLOWER_LON, or SOLAR_FOLLOWER_ZIP)
#   --controller  the adaptive controller, installed in SHADOW mode (it writes nothing)
#   --watchdog    read-only alert check every 10 minutes (needs config/notify.json)
#   --report      daily digest (needs config/notify.json)
#   --ecobee      ecobee thermostat collector (run its --login once first, see the guide)
#   --climate     occupancy climate controller in shadow mode (needs the ecobee collector)
#
# Environment: SOLAR_FOLLOWER_DATA_DIR overrides the data directory (default
# ~/solar-follower-data), and SOLAR_FOLLOWER_DB overrides the database file (default
# solar_follower.db in the data directory). The database must be inside the data directory,
# because the units may write only there.
set -euo pipefail
. "$(dirname "$0")/_lib.sh"
pc_init

WEATHER=0; CONTROLLER=0; WATCHDOG=0; REPORT=0; ECOBEE=0; CLIMATE=0
for a in "$@"; do
  case "$a" in
    --weather) WEATHER=1 ;;
    --controller) CONTROLLER=1 ;;
    --watchdog) WATCHDOG=1 ;;
    --report) REPORT=1 ;;
    --ecobee) ECOBEE=1 ;;
    --climate) CLIMATE=1 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

echo "== Pomcube provisioning: repo=${REPO} user=${USER_NAME} data=${DATA} =="
command -v python3 >/dev/null || { echo "!! python3 is missing"; exit 1; }
pc_require_keys POMCUBE_DEV_CODE
mkdir -p "${DATA}"

for f in rateplan policy; do
  [ -f "${REPO}/config/${f}.json" ] || {
    cp "${REPO}/config/${f}.example.json" "${REPO}/config/${f}.json"
    echo "   created config/${f}.json from the example. EDIT IT before you trust any decision."
  }
done

echo "== smoke test: one read, nothing written to the unit =="
PYTHONPATH="${REPO}/src" python3 -m solar_follower.logger.battery --db "${DB}" --once \
  || { echo "!! the single read failed. Is this machine on the unit's network? Is POMCUBE_DEV_CODE right?"; exit 1; }

units=(solar-follower-logger.service)
[ "${WEATHER}" = 1 ]    && units+=(solar-follower-weather.service)
[ "${CONTROLLER}" = 1 ] && units+=(solar-follower-adaptive.service)
[ "${ECOBEE}" = 1 ]     && units+=(solar-follower-ecobee.service)
[ "${CLIMATE}" = 1 ]    && units+=(solar-follower-climate.service)

echo "== installing systemd units =="
for u in "${units[@]}"; do pc_install_unit "$u"; done
timers=()
if [ "${WATCHDOG}" = 1 ]; then
  pc_install_unit solar-follower-watchdog.service; pc_install_unit solar-follower-watchdog.timer
  timers+=(solar-follower-watchdog.timer)
fi
if [ "${REPORT}" = 1 ]; then
  pc_install_unit solar-follower-daily-report.service; pc_install_unit solar-follower-daily-report.timer
  timers+=(solar-follower-daily-report.timer)
fi
sudo systemctl daemon-reload
sudo systemctl enable --now "${units[@]}" "${timers[@]}"

echo
echo "== done =="
echo "   status:  systemctl status solar-follower-logger --no-pager"
echo "   logs:    journalctl -u solar-follower-logger -f"
echo "   data:    sqlite3 ${DB} 'SELECT count(*), min(ts), max(ts) FROM samples;'"
if [ "${CONTROLLER}" = 1 ]; then
  echo "   The controller is in SHADOW mode: it decides and logs but writes nothing."
  echo "   Going live is a separate, deliberate step: see docs/HOWTO-SETUP.md."
fi
