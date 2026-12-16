"""Environment-file loader and data-directory helper shared across all packages.

Pure stdlib. The data directory holds everything the programs write at run time (the
SQLite database, state files, the unit's address cache, rate-limit state). It is the
directory named by SOLAR_FOLLOWER_DATA_DIR when that variable is set, and
~/solar-follower-data otherwise. The database is the file named by SOLAR_FOLLOWER_DB when
that is set, and solar_follower.db in the data directory otherwise.
"""
import os


DATA_DIR_ENV = "SOLAR_FOLLOWER_DATA_DIR"
DB_ENV = "SOLAR_FOLLOWER_DB"
DEFAULT_DATA_DIR = "~/solar-follower-data"
DEFAULT_DB_NAME = "solar_follower.db"


def data_dir() -> str:
    """The directory for run-time data: $SOLAR_FOLLOWER_DATA_DIR, else ~/solar-follower-data."""
    return os.path.expanduser(os.environ.get(DATA_DIR_ENV) or DEFAULT_DATA_DIR)


def default_db_path() -> str:
    """The SQLite database: $SOLAR_FOLLOWER_DB, else solar_follower.db in the data directory."""
    p = os.environ.get(DB_ENV)
    return os.path.expanduser(p) if p else data_path(DEFAULT_DB_NAME)


def data_path(name: str) -> str:
    """Path of the file `name` inside the data directory."""
    return os.path.join(data_dir(), name)


def repo_root() -> str:
    """Repo root = four dirs up from src/solar_follower/common/env.py."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))


def load_env(path: str | None = None) -> dict:
    """Parse KEY=VALUE lines from the environment file (named `.env`, in the repo root
    by default).

    Real environment variables override file values for any key already in the file
    or any SOLAR_FOLLOWER_*/POMCUBE_*/ECOBEE_*/EV_* key (so a systemd EnvironmentFile or a
    real environment wins).
    """
    if path is None:
        path = os.path.join(repo_root(), ".env")
    env: dict[str, str] = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k] = v
    for k, v in os.environ.items():
        if k in env or k.startswith(("SOLAR_FOLLOWER_", "POMCUBE_", "ECOBEE_", "EV_")):
            env[k] = v
    return env
