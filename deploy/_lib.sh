# Shared helpers for the deploy scripts. Source this file; do not run it.
# Every path and user name is computed from the machine and the command line, never
# written into this repository.

pc_init() {
  REPO="$(cd "$(dirname "${BASH_SOURCE[1]}")/.." && pwd)"
  USER_NAME="$(id -un)"
  DATA="${SOLAR_FOLLOWER_DATA_DIR:-${HOME}/solar-follower-data}"
  DB="${SOLAR_FOLLOWER_DB:-${DATA}/solar_follower.db}"
  ENV_FILE="${REPO}/.env"
}

# pc_install_unit NAME  renders deploy/systemd/NAME with this machine's user, repository,
# data directory and database file, and installs it under /etc/systemd/system.
pc_install_unit() {
  local name="$1"
  sudo sed -e "s|__USER__|${USER_NAME}|g" \
           -e "s|__REPO__|${REPO}|g" \
           -e "s|__DATA__|${DATA}|g" \
           -e "s|__DB__|${DB}|g" \
           "${REPO}/deploy/systemd/${name}" | sudo tee "/etc/systemd/system/${name}" >/dev/null
}

# pc_require_keys KEY...  checks that the environment file defines each key, without
# printing any value.
pc_require_keys() {
  [ -f "${ENV_FILE}" ] || { echo "!! ${ENV_FILE} not found. Copy .env.example to .env and fill it in."; exit 1; }
  local k
  for k in "$@"; do
    grep -q "^${k}=." "${ENV_FILE}" || { echo "!! ${k} is missing or empty in ${ENV_FILE}"; exit 1; }
  done
}
