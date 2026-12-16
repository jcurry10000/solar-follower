#!/usr/bin/env python3
"""Listen passively for frames from the unit and print the DevCode they carry.

    python3 tools/find_devcode.py                 # listen for 60 seconds
    python3 tools/find_devcode.py --seconds 180

The local protocol needs the unit's DevCode (see docs/drivers/pomcube-protocol.md). This tool binds UDP
port 11018 and prints the source address and the DevCode of every JSON frame that carries
one. It SENDS NOTHING, so it cannot change the unit.

LIMITS. It only works when the unit sends frames without being asked, and not every
firmware may do that. The author has not confirmed it on every firmware. When nothing
arrives, take the DevCode from your own account's device list in the vendor's app or
account page (the field is called DevCode) instead.

It cannot share the port with another running program. Stop the logger and the controller
first (sudo systemctl stop solar-follower-logger solar-follower-adaptive), or run it from a machine that
runs neither.

The DevCode identifies your device, so it is printed on your screen only. Do not paste it
into an issue or a chat.
"""
from __future__ import annotations
import argparse, json, socket, time

UNI_PORT = 11018


def devcode_of(data: bytes):
    """The DevCode string in one received datagram, or None when the datagram is not a JSON
    object with a DevCode field."""
    try:
        obj = json.loads(data.rstrip(b"\x00").decode("utf-8", "replace"))
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    code = obj.get("DevCode")
    return str(code) if isinstance(code, (str, int)) and str(code) else None


def main() -> int:
    ap = argparse.ArgumentParser(description="Passively listen for the unit's DevCode (sends nothing).")
    ap.add_argument("--seconds", type=float, default=60.0, help="how long to listen (default 60)")
    args = ap.parse_args()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", UNI_PORT))
    end = time.time() + args.seconds
    seen: dict[tuple[str, str], int] = {}
    print(f"listening on UDP {UNI_PORT} for {args.seconds:.0f} s ...")
    while time.time() < end:
        sock.settimeout(max(0.1, end - time.time()))
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            break
        code = devcode_of(data)
        if code is None:
            continue
        key = (addr[0], code)
        if key not in seen:
            print(f"frame from {addr[0]}: DevCode={code}")
        seen[key] = seen.get(key, 0) + 1
    if not seen:
        print("no frame with a DevCode arrived. Take the DevCode from your account's device list.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
