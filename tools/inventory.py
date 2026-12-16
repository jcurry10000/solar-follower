#!/usr/bin/env python3
"""
READ-ONLY inventory of what the unit reports over the local protocol.

Sends only read commands: 0x64 status, 0x65 device info, 0x6e config and 0x88 timers
(see READ_CMDS in solar_follower.drivers.pomcube.protocol). Nothing here writes. Raw replies go to a private file; only field NAMES and non-credential
values are printed (the config also carries apn/user/password/IDs).

    inventory.py [--out FILE]     writes a JSON with every reply, prints a summary
    inventory.py --diff A B       shows what differs between two inventory files
"""
from __future__ import annotations
import argparse, json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

CRED = ("apn", "imsi", "user", "pass", "pwd", "key", "token", "ssid", "psk", "cookie", "mobile",
        "devsn", "devcode", "gps", "mac", "imei", "iccid")

# (label, cmd, fields). Only reads. Extend deliberately.
READS = [
    ("status",      0x64, None),
    ("info",        0x65, None),
    ("config",      0x6e, None),
    ("timers",      0x88, None),
]


def is_cred(k: str) -> bool:
    k = k.lower()
    return any(c in k for c in CRED)


def scrub(o):
    if isinstance(o, dict):
        return {k: ("<hidden>" if is_cred(k) else scrub(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [scrub(v) for v in o]
    return o


def collect(lc, attempts=8):
    out = {"ts": time.time()}
    for label, cmd, fields in READS:
        r = lc.call(cmd, fields, attempts=attempts, timeout=2.5, retry_wait_s=0.4)
        out[label] = r
        time.sleep(0.3)
    return out


def flatten(o, p=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from flatten(v, f"{p}{k}.")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from flatten(v, f"{p}{i}.")
    else:
        yield p.rstrip("."), o


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="output file (default: inventory-<time>.json in the data directory)")
    ap.add_argument("--host", default=None, help="unit IP address (default: the address cache, POMCUBE_LOCAL_IP, then discovery)")
    ap.add_argument("--diff", nargs=2)
    a = ap.parse_args()
    if a.diff:
        A = dict(flatten(scrub(json.load(open(a.diff[0])))))
        B = dict(flatten(scrub(json.load(open(a.diff[1])))))
        for k in sorted(set(A) | set(B)):
            if k.startswith("ts") or k.endswith(".Time"):
                continue
            if A.get(k) != B.get(k):
                print(f"{k}: {A.get(k)!r} -> {B.get(k)!r}")
        return
    from solar_follower.common.env import load_env, data_path
    from solar_follower.drivers.pomcube.protocol import LocalControl
    inv = collect(LocalControl(load_env(), host=a.host))
    out = a.out or data_path(f"inventory-{time.strftime('%Y%m%d-%H%M%S')}.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(inv, f)
    print("saved", out)
    for label, cmd, _ in READS:
        r = inv.get(label)
        if not r:
            print(f"{label} (0x{cmd:02x}): NO REPLY"); continue
        flat = dict(flatten(scrub(r)))
        print(f"{label} (0x{cmd:02x}): {len(flat)} leaf values; Ret={r.get('Ret')}")


if __name__ == "__main__":
    main()
