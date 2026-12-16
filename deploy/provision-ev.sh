#!/usr/bin/env bash
# Install the EV charger controller (Tuya-based charger on your LAN) in SHADOW mode: it
# reads the charger and logs its decisions, and writes nothing. Idempotent.
#
# Needs: EV_TUYA_IP, EV_TUYA_ID and EV_TUYA_KEY in the environment file (the local key
# comes from tools/tuya_localkey_qr.py), and this machine on the same LAN as the charger.
#
#   bash deploy/provision-ev.sh
#   sudo systemctl edit solar-follower-ev     # add --live to ExecStart only when the DP map is right
set -euo pipefail
. "$(dirname "$0")/_lib.sh"
pc_init

echo "== Pomcube EV controller provisioning: repo=${REPO} user=${USER_NAME} =="
pc_require_keys EV_TUYA_IP EV_TUYA_ID EV_TUYA_KEY
[ -f "${REPO}/config/ev.json" ] || cp "${REPO}/config/ev.example.json" "${REPO}/config/ev.json"

# tinytuya needs a cryptography package, so the EV service runs from a virtual environment
# and the rest of the stack stays on the standard library.
if [ ! -x "${REPO}/.venv/bin/python" ]; then
  command -v python3 >/dev/null || { echo "!! python3 is missing"; exit 1; }
  python3 -m venv "${REPO}/.venv" 2>/dev/null || { sudo apt-get install -y python3-venv; python3 -m venv "${REPO}/.venv"; }
fi
"${REPO}/.venv/bin/pip" install -q --upgrade tinytuya

mkdir -p "${DATA}"
echo "== smoke test: raw data-point dump (confirms the key and that the charger is reachable) =="
PYTHONPATH="${REPO}/src" "${REPO}/.venv/bin/python" -m solar_follower.ev.controller --dump \
  || { echo "!! --dump failed (wrong key? charger asleep? address changed?)"; exit 1; }

echo "== installing the systemd unit (SHADOW) =="
pc_install_unit solar-follower-ev.service
sudo systemctl daemon-reload
sudo systemctl enable --now solar-follower-ev.service
sudo systemctl --no-pager --lines=5 status solar-follower-ev.service || true
echo ">> compare the dump above with config/ev.json, then watch: journalctl -fu solar-follower-ev"
