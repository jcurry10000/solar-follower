"""A template for a new driver. Copy this file to `drivers/<your_system>/__init__.py`.

The smallest useful driver only reads: it declares READ_STATUS and implements
`read_status`, and the logger and the reports then work for your system. Add the other
capabilities one at a time, each with the operations that docs/DRIVERS.md lists for it,
and run the conformance suite in tests/conformance/ against your driver before you use any
write on real equipment.

Keep the vendor's own code, keys and captured traffic out of the driver. Keep serial
numbers, addresses and account details out of the code and the tests; read them from the
environment under your driver's ENV_PREFIX.

This module is not registered, so it can never be selected by accident.
"""
from __future__ import annotations

from solar_follower.drivers.base import (
    Capability, DeviceDriver, HoldResult, Limits, SettingsCodec, StatusSnapshot,
    UnsupportedOperation, template_stub)


class TemplateCodec(SettingsCodec):
    """Translate neutral settings to your device's fields. Start from the identity codec and
    override `encode`, `decode`, `native_keys` and, if your device has one, `work_mode`."""


class TemplateDriver(DeviceDriver):
    NAME = "template"
    CAPABILITIES = frozenset({Capability.READ_STATUS})
    LIMITS = Limits(max_hold_w=0, max_hold_s=0)
    ENV_PREFIX = "TEMPLATE_"
    ENV_KEYS = {"TEMPLATE_HOST": "the address of the device on your network"}
    codec = TemplateCodec()

    def __init__(self, env):
        """Read your settings from `env`. Do not open a connection here."""
        super().__init__(env)
        self.host = self.env.get("TEMPLATE_HOST")
        if not self.host:
            raise ValueError("TEMPLATE_HOST is required")

    @template_stub
    def read_status(self) -> StatusSnapshot:
        """Return one reading. The pack's power is positive while it discharges, and the
        grid's power is positive while the house imports. Raise DeviceUnavailable when the
        device does not answer, and never report a missing state of charge as 0 %."""
        raise UnsupportedOperation("TODO: read the device")

    @template_stub
    def read_settings(self) -> dict:
        """Return the device's settings as native fields (needed for any settings write)."""
        raise UnsupportedOperation("TODO")

    @template_stub
    def write_settings(self, native_patch: dict):
        """Apply a field-level patch once. Do not retry it. Raise NoAckError when no
        acknowledgement arrives and WriteRefused when the device says no."""
        raise UnsupportedOperation("TODO")

    @template_stub
    def read_holds(self):
        """Return {hold_id: {"start_ts", "end_ts", "watts"}}, or None when the list could not
        be read. Never return {} for a failed read."""
        raise UnsupportedOperation("TODO")

    @template_stub
    def create_hold(self, start_ts, end_ts, watts) -> HoldResult:
        """Hold the AC output at `watts` from start_ts to end_ts, ending by itself at end_ts.
        Verify by reading the hold list back, check the list again before any resend, and
        return the id even when the hold could not be verified."""
        raise UnsupportedOperation("TODO")

    @template_stub
    def modify_hold(self, hold_id, start_ts, end_ts, watts) -> bool:
        """True only when the power and both ends of the window read back as requested."""
        raise UnsupportedOperation("TODO")

    @template_stub
    def release_hold(self, hold_id) -> bool:
        """True when the hold is gone, including when it was already gone."""
        raise UnsupportedOperation("TODO")
