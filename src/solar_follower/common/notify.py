#!/usr/bin/env python3
"""
Lightweight, no-account notification via ntfy.sh -- a public pub/sub push service
where the TOPIC NAME is the whole address; there's no signup, no API key, no account
for either the sender (this machine) or the receiver (you). Publishing is a single HTTP
POST; subscribing is the ntfy phone app, a browser at https://ntfy.sh/<topic>, or
`curl -s https://ntfy.sh/<topic>/json`. Pick a long random topic name (see
config/notify.example.json) so it's not guessable -- that IS the privacy model here,
there's no auth layer underneath it. Fine for a temporary, low-stakes daily digest;
swap for something with real auth if this becomes permanent/sensitive.

Pure stdlib (urllib) -- no pip needed, matches solar_follower.logger.weather's philosophy.
"""
from __future__ import annotations
import json, os, time, urllib.error, urllib.request

DEFAULT_SERVER = "https://ntfy.sh"


def send_ntfy(topic: str, message: str, title: str | None = None,
             priority: int | None = None, server: str = DEFAULT_SERVER,
             timeout: float = 20.0, attempts: int = 3, backoff_s: float = 10.0) -> bool:
    """POST `message` to ntfy topic `topic`. Returns True on success, False on any
    failure (network down, server error) -- never raises, so a notification failure
    never crashes whatever's calling it (e.g. a nightly cron job that has other work
    to do regardless of whether the ping got through)."""
    headers = {"Content-Type": "text/plain; charset=utf-8"}
    if title:
        headers["Title"] = title.encode("ascii", "ignore").decode()  # ntfy headers are ASCII-only
    if priority is not None:
        headers["Priority"] = str(priority)
    req = urllib.request.Request(f"{server.rstrip('/')}/{topic}",
                                 data=message.encode("utf-8"), headers=headers, method="POST")
    # A single attempt can be lost to one TLS handshake timeout on a weak uplink.
    # Retry a few times with backoff before giving up.
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return 200 <= r.status < 300
        except (urllib.error.URLError, OSError) as e:
            print(f"   [notify] ntfy send failed (attempt {attempt}/{attempts}): {e}", flush=True)
            if attempt < attempts:
                time.sleep(backoff_s * attempt)
    return False


def load_notify_config(path: str) -> dict | None:
    """{'ntfy_topic': ..., 'ntfy_server': ...} from config/notify.json, or None if
    it doesn't exist yet (notifications are opt-in, not required for anything else
    in this project to function)."""
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)
