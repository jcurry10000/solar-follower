"""Errors shared by the safety gate, the drivers and the controllers.

The split that matters is between a write that was never sent and a write whose outcome is
unknown. A `WriteNotSent` (or any subclass) is raised before any packet leaves this machine,
so the caller may simply try again later and must not count it against a daily write budget.
A `NoAckError` means the write went out and no acknowledgement came back, so it may or may
not have been applied.
"""


class WriteNotSent(RuntimeError):
    """A write was refused before anything was sent to the device."""


class StaleLinkError(WriteNotSent):
    """A write was refused because the device has not answered a read recently."""


class HoldLimitExceeded(WriteNotSent):
    """A hold was refused because its power or its window is outside the allowed limits."""


class NoAckError(RuntimeError):
    """A write whose acknowledgement never arrived.

    This is routine on a lossy link. It is not evidence that the request was wrong, and it
    is not evidence that the request failed to apply; it only says that no answer came back.
    """


class WriteRefused(RuntimeError):
    """The device answered a write and said no."""


class DeviceUnavailable(RuntimeError):
    """A read got no answer from the device."""


class UnsupportedSetting(ValueError):
    """A neutral setting reached a driver's codec that does not support it."""


class UnsupportedOperation(NotImplementedError):
    """A driver was asked for an operation it does not provide."""
