#!/usr/bin/env python3
"""
Fetch a Tuya device's LOCAL KEY with nothing but the Smart Life app -- no Tuya IoT
developer account, no cloud project, no API key.

This is the same "scan a QR code with the Smart Life app" login Home Assistant's
official Tuya integration uses (Tuya's device-sharing SDK). Run it on a box with
internet; the key never changes UNLESS THE DEVICE IS RE-PAIRED in the app (a re-pair
silently invalidates the old key, and every read then fails with Tuya error 914).

    python3 -m pip install tuya-device-sharing-sdk "qrcode[pil]" tinytuya
    python3 tools/tuya_localkey_qr.py [--qr-png qr.png] [--write-env]

USER_CODE comes from EV_TUYA_USER_CODE (or TUYA_USER_CODE) in the repo .env, or --user-code:
Smart Life app -> Me -> (gear) Settings -> Account and Security -> User Code.

The local key is NEVER printed -- only its length and a match against the device.
With --write-env the new key replaces EV_TUYA_KEY in the repo .env in place, and only
after it has been proven against the charger on the LAN. EV_TUYA_IP is left alone: the
cloud reports the WAN address, not the LAN one.
"""
from __future__ import annotations
import argparse, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "src"))

from solar_follower.common.env import load_env  # noqa: E402

# The client id / schema HA core registers with Tuya for the QR login flow.
CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"


def replace_env_values(path: str, updates: dict[str, str]) -> None:
    """Set KEY=VALUE for each update in the .env at `path`, in place.

    Every existing line for a key is dropped and the new value goes where the first one
    was (appended if the key was absent), so the file never carries a stale duplicate.
    Written via a temp file + rename, keeping the original file mode."""
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    out, placed = [], set()
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k in updates:
            if k not in placed:
                out.append(f"{k}={updates[k]}")
                placed.add(k)
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in placed]
    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)


def probe(dev_id: str, ip: str, key: str, version: str) -> str:
    """'OK' if the charger answers a status read with this key, else the Tuya error."""
    import tinytuya
    d = tinytuya.Device(dev_id, ip, key, version=float(version))
    d.set_socketTimeout(5)
    r = d.status()
    if isinstance(r, dict) and "dps" in r:
        return "OK"
    return f"{r.get('Err')} {r.get('Error')}" if isinstance(r, dict) else repr(r)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user-code", help="default: TUYA_USER_CODE from the repo .env")
    ap.add_argument("--id", help="device id (default: EV_TUYA_ID from .env, else the only device)")
    ap.add_argument("--write-env", action="store_true",
                    help="replace EV_TUYA_KEY in .env once the new key is proven on the LAN")
    ap.add_argument("--qr-png", help="also save the login QR as a PNG here")
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()

    env_path = os.path.join(REPO, ".env")
    env = load_env(env_path)
    user_code = (args.user_code or env.get("EV_TUYA_USER_CODE", "")
                 or env.get("TUYA_USER_CODE", "")).strip()
    if not user_code:
        sys.exit(f"no user code: add EV_TUYA_USER_CODE=... to {env_path} or pass --user-code")

    from tuya_sharing import LoginControl, Manager
    lc = LoginControl()
    r = lc.qr_code(CLIENT_ID, SCHEMA, user_code)
    if not r.get("success"):
        sys.exit(f"qr_code request failed: code={r.get('code')} msg={r.get('msg')}")
    token = r["result"]["qrcode"]
    url = f"tuyaSmart--qrLogin?token={token}"
    import qrcode
    q = qrcode.QRCode(border=2); q.add_data(url); q.make(fit=True)
    if args.qr_png:
        q.make_image(fill_color="black", back_color="white").save(args.qr_png)
        print(f"QR saved to {args.qr_png}", flush=True)
    else:
        q.print_ascii(invert=True)
    print("Smart Life app -> Me -> scan icon (top right) -> scan the QR -> Confirm login.", flush=True)

    t0 = time.time()
    info = None
    while time.time() - t0 < args.timeout:
        ok, res = lc.login_result(token, CLIENT_ID, user_code)
        if ok:
            info = res; break
        time.sleep(3)
    if not info:
        sys.exit("login not confirmed in time; re-run")
    print("login confirmed", flush=True)

    token_info = {"t": info["t"], "uid": info["uid"], "expire_time": info["expire_time"],
                  "access_token": info["access_token"], "refresh_token": info["refresh_token"]}
    m = Manager(CLIENT_ID, user_code, info["terminal_id"], info["endpoint"], token_info)
    m.update_device_cache()
    devs = list(m.device_map.values())
    if not devs:
        sys.exit("no devices on this account")
    want = args.id or env.get("EV_TUYA_ID", "")
    for d in devs:
        print(f"- {d.name!r} category={d.category} online={d.online} "
              f"matches_EV_TUYA_ID={d.id == want} local_key_len={len(d.local_key or '')}")

    pick = [d for d in devs if d.id == want] if want else devs
    if len(pick) != 1:
        sys.exit("could not pick exactly one device: pass --id <device id>")
    d = pick[0]
    ip, version = env.get("EV_TUYA_IP", ""), env.get("EV_TUYA_VERSION", "3.4")
    old_ok = probe(d.id, ip, env.get("EV_TUYA_KEY", ""), version) if ip else "no EV_TUYA_IP"
    new_ok = probe(d.id, ip, d.local_key, version) if ip else "no EV_TUYA_IP"
    print(f"LAN status read at {ip} v{version}: old key -> {old_ok}; new key -> {new_ok}; "
          f"key changed={d.local_key != env.get('EV_TUYA_KEY', '')}")

    if args.write_env:
        if new_ok != "OK":
            sys.exit("new key NOT proven on the LAN -- .env left untouched")
        replace_env_values(env_path, {"EV_TUYA_ID": d.id, "EV_TUYA_KEY": d.local_key})
        print(f"EV_TUYA_KEY replaced in place in {env_path}")


if __name__ == "__main__":
    main()
