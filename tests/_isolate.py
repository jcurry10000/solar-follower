"""Point every data file the controller, the mode guard and the watchdog read by default
at an empty temp folder, so no test reads or writes the real data directory.

Import it (`import _isolate`) from any test module that imports one of those three. A
stale controller heartbeat on the machine running the suite once made unrelated tests see
a controller_stale alert; the top-up override, the mode-guard pause and the field-restore
file were the same accident waiting. The modules resolve these paths when called, not at
import, so setting them here is enough. Tests that want a file pass their own path.
"""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

DIR = tempfile.mkdtemp(prefix="solar-follower-test-data-")
# The data directory itself, for every path that is resolved when it is used. A test that
# reaches for the default data directory then finds this empty folder, not the real one.
os.environ["SOLAR_FOLLOWER_DATA_DIR"] = DIR
os.environ.pop("SOLAR_FOLLOWER_DB", None)

from solar_follower.adaptive import controller, modeguard  # noqa: E402
from solar_follower.report import watchdog  # noqa: E402
from solar_follower.drivers.pomcube import unitclock  # noqa: E402


def apply():
    """Point the module-level paths at DIR. Run again after a test reloads a module: a
    reload sets them back to the real data directory as it was at first import."""
    controller.OVERRIDE_PATH = os.path.join(DIR, "topup_override.json")
    controller.HEARTBEAT_PATH = os.path.join(DIR, "controller_heartbeat.json")
    modeguard.PAUSE_PATH = os.path.join(DIR, "mode_guard_pause.json")
    modeguard.FIELD_RESTORE_PATH = os.path.join(DIR, "field_test_restore.json")
    # Not the controller's file above: a heartbeat written by a controller test must not
    # be what a watchdog test then reads.
    watchdog.HEARTBEAT_PATH = os.path.join(DIR, "no-heartbeat.json")
    unitclock.LOCATION_PATH = os.path.join(DIR, "unit_location.json")
    controller.CLOCK_STATE_PATH = os.path.join(DIR, "clock_corrections.json")


apply()
