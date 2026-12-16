## Description

What changed:

Why it changed:

How it was tested:

Can this change send anything to a device? If yes, say what it sends and how you checked it:

## Checklist

- [ ] The tests pass on my machine (`python3 -m unittest discover -s tests`).
- [ ] The change contains no serial numbers, device codes, keys, tokens, real network addresses or other identifiers.
- [ ] The change contains no code or keys that belong to a vendor.
- [ ] Every new write to a device is described above, together with the evidence of how it was checked (firmware version and what the device did).
- [ ] Every new controller feature defaults to `shadow` mode, which logs and writes nothing.
- [ ] For a new driver: the conformance suite passes, and the driver ran in shadow mode against a real device for at least a week, or the driver is read-only. (Write "not a driver change" here if it does not apply.)
- [ ] I agree to the contributor agreement in CONTRIBUTING.md for this contribution.
