# Contributing

Thank you for helping. This project controls real equipment, so changes are reviewed with care.

## How to submit a change

Changes arrive through GitHub pull requests. If you have never made one, follow these steps.

1. Sign in to GitHub, open `https://github.com/jcurry10000/solar-follower` and select "Fork". GitHub
   then creates your own copy of the repository, called a fork, under your account.
2. Clone your fork to your computer with `git clone` and the address that GitHub shows for your
   fork, and change into the new folder.
3. Create a branch for your change with `git switch -c my-change`, where `my-change` is a short
   name that describes it. Do not make your change on `main`.
4. Make the change. Keep it focused on one purpose, and follow the ground rules and the style
   below.
5. Run the tests with `export PYTHONPATH="$PWD/src"` and `python3 -m unittest discover -s tests`.
   All tests must pass.
6. Commit the change and push the branch to your fork with `git push -u origin my-change`.
7. Open your fork on GitHub and select "Compare & pull request". Check that the pull request is
   made against the `main` branch of `jcurry10000/solar-follower`.
8. Fill in the description and the checklist that the pull request form shows. One checklist item
   confirms the contributor agreement below, and a contribution cannot be merged without it.
9. Wait for the automatic tests to finish. They run the whole test suite on two Python versions,
   and again with `scipy` installed. If a test fails, fix it on your branch and push again, and the
   pull request updates itself.
10. Wait for review. jcurry10000 reviews every pull request, may ask for changes, and decides
    whether to merge it.

A driver can instead be published as a separate package through the entry-point group
`solar_follower.drivers`, as the section "Adding a driver for your system" below describes. Such a
package is still a new work based on this software, so the Share-Alike Condition in `LICENSE.md`
applies to it: if you distribute it, you must license it under the same terms and publish its
complete source code.

## Ground rules

1. **No identifiers.** Never put your serial number, DevCode, device ids, local keys, tokens,
   passwords, account names, e-mail addresses, MAC addresses, real IP addresses, host names,
   street addresses, coordinates, utility account numbers or bill details into code, tests,
   fixtures, documentation, issues or pull requests. Use obviously fake values: serial
   `PC-TEST-0000-0001`, DevCode `PC-TEST-DEVCODE-1`, addresses in `192.0.2.0/24` or
   `198.51.100.0/24`, and made-up prices.
2. **No vendor material.** Do not contribute decompiled vendor code, keys taken from a vendor's
   app, captured cloud traffic or anything else under a vendor's copyright. The Pomcube driver uses
   only the plaintext local protocol described in `docs/drivers/pomcube-protocol.md`, and a new
   driver must likewise rest on documented interfaces or on your own observation of your own
   device.
3. **Writes need evidence.** A change that sends something new to a device must explain how you
   checked it, on which firmware, and what the device did. Every write goes through the safety gate
   in `src/solar_follower/safety.py`; do not add a path around it, and keep verify-by-read-back in
   the driver.
4. **Keep shadow the default.** A new controller feature ships with a `shadow` mode that logs and
   writes nothing, and its default must not write.
5. **Constants carry evidence.** When you change a tuned constant, say how you measured it and on what
   kind of installation.

## Adding a driver for your system

A driver lets solar-follower read and control a battery or inverter that it does not support yet.
`docs/DRIVERS.md` describes the interface in full. The steps are these:

1. Copy `src/solar_follower/drivers/_template.py` to `src/solar_follower/drivers/<your_system>/`
   as `__init__.py` (or as `driver.py` with a codec in `codec.py`, as the Pomcube driver does).
2. Start read-only. Declare only `READ_STATUS` and implement `read_status()`. The logger and the
   reports then work for your system, and nothing can write to it.
3. Write a codec that translates the neutral settings your device supports into its own fields,
   and list exactly those settings in the codec's `SUPPORTED`.
4. Add one capability at a time, each with the methods `docs/DRIVERS.md` lists for it. Declare
   honest `LIMITS`: the largest hold and the longest hold your device accepts, and the shortest
   safe gap between writes.
5. Write a test double of your device and a test case that runs `DriverConformance` from
   `tests/conformance/driver_suite.py` against your driver. All of it must pass, with no network
   and no device.
6. Register the driver in `_BUILTIN` in `src/solar_follower/drivers/__init__.py`, or publish it as
   your own package under the entry-point group `solar_follower.drivers`.
7. Run the logger and the controller in shadow mode against your device for at least a week before
   any switch goes live, and say in the pull request what you observed.

Read the driver's own settings (addresses, codes, keys) from the environment under your
`ENV_PREFIX`, never from the code, and keep real identifiers out of the tests.

## Development

```bash
export PYTHONPATH="$PWD/src"
python3 -m unittest discover -s tests       # must pass; needs no network and no battery
python3 -m compileall -q src tools
```

Tests must not read or write your real data directory, must not touch the network and must not
need a battery. The helper `tests/_isolate.py` points the default data files at a temporary
folder. Tests that need `scipy` skip themselves when it is not installed, and CI should install it.

Use only the standard library in the protocol client, the logger and the rule-based controller, so
that the software installs on a small machine without compiling anything. Put optional dependencies
behind a lazy import and an extra in `pyproject.toml`.

## Style

- Write comments, docstrings, messages and documents in plain, complete sentences, with a subject
  and a verb. Say what is meant in literal words. Define a term where you first use it, give units,
  and name what is compared with what.
- Explain why a rule exists, not only what it does, especially for safety limits.
- Do not leave personal history in comments: no names, no dated diary entries and no dollar figures
  from your own bill. Write "measured on one installation" and state the finding.

## Reporting what your unit does

Different firmware may answer differently. A useful report says which fields or commands differ,
gives the observed values with identifiers removed, and says what you sent. Run
`python3 -m solar_follower.drivers.pomcube.protocol status` (identifiers are masked by default) and paste only that
output, after you have read it yourself.

## Pull requests

The pull request form asks you to describe what changed and why, how you tested it, and whether it can send anything to a unit. Keep
each pull request focused. Do not include generated databases, logs, captures or configuration
files.

## Contributor agreement

By opening a pull request or otherwise submitting a contribution to this project, you agree to the following terms for that contribution.

1. You wrote the contribution yourself, or you otherwise have the right to submit it under these terms, and it contains no material that you are not allowed to share, such as a vendor's code or keys.
2. You license the contribution to everyone under the same terms as the project, which are set out in `LICENSE.md`.
3. You also grant jcurry10000 a perpetual, worldwide, non-exclusive, royalty-free and irrevocable licence to use, copy, change, distribute and sublicense the contribution under any terms, including commercial licences. This lets the project keep offering commercial licences that include contributed code.
4. You keep the copyright in your contribution, and you may use it in any other way you like.

The pull request checklist asks you to confirm these terms. A contribution cannot be merged without that confirmation.
