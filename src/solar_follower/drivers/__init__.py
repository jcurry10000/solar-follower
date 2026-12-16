"""Device drivers and the registry that finds them.

A driver is chosen by name. The name comes from the `--driver` option of a program, else
from the environment variable SOLAR_FOLLOWER_DRIVER, else from the same key in the `.env`
file, else it is "pomcube". The built-in drivers are listed in `_BUILTIN`. A driver published
as its own Python package can register itself under the entry-point group
`solar_follower.drivers`; a built-in name always wins over an entry point of the same name.
"""
from __future__ import annotations

import importlib
from typing import Mapping

DEFAULT_DRIVER = "pomcube"
ENV_KEY = "SOLAR_FOLLOWER_DRIVER"
_BUILTIN = {
    "pomcube": "solar_follower.drivers.pomcube.driver:PomcubeDriver",
    "fake": "solar_follower.drivers.fake:FakeDriver",
}


def _entry_points() -> dict:
    try:
        from importlib import metadata
    except ImportError:             # pragma: no cover
        return {}
    try:
        eps = metadata.entry_points()
        group = (eps.select(group="solar_follower.drivers") if hasattr(eps, "select")
                 else eps.get("solar_follower.drivers", []))
        return {ep.name: ep.value for ep in group}
    except Exception:
        return {}


def available() -> dict:
    """{name: "module:Class"} for every driver that can be loaded."""
    out = dict(_entry_points())
    out.update(_BUILTIN)
    return out


def driver_class(name: str):
    from solar_follower.drivers.base import DeviceDriver, validate_driver_class
    spec = available().get(name)
    if spec is None:
        raise ValueError(f"unknown driver {name!r}; available: {', '.join(sorted(available()))}")
    mod, _, attr = spec.partition(":")
    cls = getattr(importlib.import_module(mod), attr)
    if not (isinstance(cls, type) and issubclass(cls, DeviceDriver)):
        raise ValueError(f"driver {name!r} ({spec}) is not a DeviceDriver")
    if cls.NAME != name:
        raise ValueError(f"driver {spec} calls itself {cls.NAME!r}, not {name!r}")
    validate_driver_class(cls)
    return cls


def codec_for(name: str):
    """The settings codec of a driver, without building the driver."""
    return driver_class(name).codec


def selected_name(env: "Mapping[str, str] | None" = None, cli: "str | None" = None) -> str:
    """The driver to use: `cli`, else the process environment, else `env`, else the default."""
    import os
    if cli:
        return cli
    if os.environ.get(ENV_KEY):
        return os.environ[ENV_KEY]
    if env and env.get(ENV_KEY):
        return env[ENV_KEY]
    return DEFAULT_DRIVER


def load_driver(name: str, env: Mapping[str, str], **kwargs):
    """Build the named driver. Building one never touches the network."""
    return driver_class(name)(env, **kwargs)


def require_pomcube(tool: str, env: "Mapping[str, str] | None" = None,
                    cli: "str | None" = None) -> None:
    """Stop a Pomcube-only program when another driver is selected.

    The HomeKit, MQTT and evcc bridges speak the Pomcube protocol and its field names
    directly. They exit with this message rather than send Pomcube fields to another
    device."""
    if env is None:
        from solar_follower.common.env import load_env
        env = load_env()
    name = selected_name(env, cli)
    if name != "pomcube":
        raise SystemExit(f"{tool} works only with the pomcube driver, and the selected "
                         f"driver is {name!r}. See docs/DRIVERS.md.")


def check_simulated(name: str, allow: bool, tool: str) -> None:
    """Stop `tool` when the selected driver only simulates a device, unless `allow` is set.

    The fake driver answers like a battery but is not one. A program left on it by mistake
    would log invented data and decide on it, so it must be asked for explicitly with
    --allow-simulated. When it is allowed, one line says so at start-up."""
    cls = driver_class(name)
    if not getattr(cls, "SIMULATED", False):
        return
    if not allow:
        raise SystemExit(f"{tool}: the driver {name!r} is a SIMULATED DEVICE, not a battery. "
                         f"Pass --allow-simulated to run against it on purpose.")
    print(f"SIMULATED DEVICE: {tool} is running against the simulated driver {name!r}; "
          f"nothing it reads or writes is real.", flush=True)
