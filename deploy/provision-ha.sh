#!/usr/bin/env bash
# Install the Home Assistant (MQTT) bridge, and optionally the Apple HomeKit bridge, on this
# machine. Optionally also starts Mosquitto and Home Assistant in Docker. Idempotent.
#
#   bash deploy/provision-ha.sh [--docker] [--homekit]
#
#   --docker    install Docker and start Mosquitto and Home Assistant from deploy/docker-compose.yml
#   --homekit   also install the Apple HomeKit bridge (HAP-python)
#
# Without --docker, point --mqtt-host in deploy/systemd/solar-follower-mqtt.service at a broker you
# already run before you start the service.
set -euo pipefail
. "$(dirname "$0")/_lib.sh"
pc_init

DOCKER=0; HOMEKIT=0
for a in "$@"; do
  case "$a" in
    --docker) DOCKER=1 ;;
    --homekit) HOMEKIT=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

echo "== Pomcube Home Assistant bridge: repo=${REPO} user=${USER_NAME} data=${DATA} =="
pc_require_keys POMCUBE_DEV_CODE
mkdir -p "${DATA}"

sudo apt-get update
sudo apt-get install -y python3-venv python3-pip mosquitto-clients ca-certificates curl

python3 -m venv "${REPO}/.venv"
"${REPO}/.venv/bin/pip" install --upgrade pip >/dev/null
"${REPO}/.venv/bin/pip" install -r "${REPO}/homeassistant/requirements.txt"
if [ "${HOMEKIT}" = 1 ]; then "${REPO}/.venv/bin/pip" install -r "${REPO}/homekit/requirements.txt"; fi

for f in policy telemetry; do
  [ -f "${REPO}/config/${f}.json" ] || cp "${REPO}/config/${f}.example.json" "${REPO}/config/${f}.json"
done

if [ "${DOCKER}" = 1 ]; then
  command -v docker >/dev/null 2>&1 || curl -fsSL https://get.docker.com | sudo sh
  mkdir -p "${REPO}/deploy/ha-config"
  sudo docker compose -f "${REPO}/deploy/docker-compose.yml" up -d
  echo "   Home Assistant listens on port 8123 of this machine (the first start takes a few minutes)."
fi

pc_install_unit solar-follower-mqtt.service
units=(solar-follower-mqtt.service)
if [ "${HOMEKIT}" = 1 ]; then pc_install_unit solar-follower-homekit.service; units+=(solar-follower-homekit.service); fi
sudo systemctl daemon-reload
sudo systemctl enable --now "${units[@]}"

cat <<DONE

Done. In Home Assistant: Settings -> Devices & Services -> Add Integration -> MQTT, with the
broker address of this machine and port 1883. The battery then appears as a device.
Apple Home (only if you used --homekit): add the accessory and enter the setup code that
"journalctl -u solar-follower-homekit" prints.

The FILL switches and the discharge-floor slider write the shared state file in ${DATA}.
Only the controller (solar-follower-adaptive, started in --live mode by you) acts on them.
Check the messages with:  mosquitto_sub -h localhost -t 'pomcube/#' -v
DONE
