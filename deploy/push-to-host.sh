#!/usr/bin/env bash
# Copy this repository's code to another machine over ssh and run the provisioning script
# there. Run it from your own computer.
#
#   bash deploy/push-to-host.sh user@host [remote-directory] [provision options...]
#
# The default remote directory is ~/solar-follower. The environment file is NEVER copied by
# this script: create it on the remote machine from .env.example. Provision options such as
# --weather or --controller are passed through to deploy/provision.sh.
set -euo pipefail
DEST="${1:?usage: push-to-host.sh user@host [remote-directory] [provision options...]}"
shift
REMOTE_DIR="solar-follower"
if [ "$#" -gt 0 ] && [[ "$1" != --* ]]; then REMOTE_DIR="$1"; shift; fi
REPO="$(cd "$(dirname "$0")/.." && pwd)"

echo "== copying code to ${DEST}:${REMOTE_DIR} =="
rsync -av --mkpath --exclude '__pycache__' \
  "${REPO}/src" "${REPO}/deploy" "${REPO}/config" "${REPO}/homeassistant" "${REPO}/homekit" \
  "${REPO}/evcc" "${REPO}/tools" "${REPO}/pyproject.toml" "${REPO}/.env.example" \
  "${DEST}:${REMOTE_DIR}/"

echo "== provisioning on ${DEST} =="
# shellcheck disable=SC2029
ssh "${DEST}" "cd '${REMOTE_DIR}' && { test -e .env || { echo '!! create ${REMOTE_DIR}/.env from .env.example first (see docs/HOWTO-SETUP.md)'; exit 1; }; } && bash deploy/provision.sh $*"
