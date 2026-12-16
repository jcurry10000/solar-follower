#!/usr/bin/env python3
"""
Exterior-weather collector -> same SQLite DB as the battery logger.

Free, NO API KEY (Open-Meteo). Logs current outdoor conditions plus a short solar
forecast so the control policy can (a) correlate load with ambient temp / HVAC
demand and (b) gate pre-peak grid charging on tomorrow's expected solar.

Pure stdlib (urllib) so it needs no pip packages. Coordinates come from --lat/--lon
or --zip (resolved via the free zippopotam.us). Units are US (F, mph).
"""
import argparse, json, os, sqlite3, sys, time, urllib.request, urllib.parse
from solar_follower.common.env import default_db_path

HERE = os.path.dirname(os.path.abspath(__file__))

WX_COLS = ["temp_f", "apparent_f", "humidity_pct", "cloud_pct", "shortwave_wm2",
           "wind_mph", "today_radiation_mj", "today_tmax_f",
           "tomorrow_radiation_mj", "tomorrow_tmax_f"]


def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "pomcube-weather/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def resolve_zip(zip_code, country="us"):
    d = _get_json(f"https://api.zippopotam.us/{country}/{zip_code}")
    p = d["places"][0]
    return float(p["latitude"]), float(p["longitude"]), p.get("place name", "")


def fetch_weather(lat, lon):
    q = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon,
        "current": ("temperature_2m,apparent_temperature,relative_humidity_2m,"
                    "cloud_cover,shortwave_radiation,wind_speed_10m"),
        "daily": "shortwave_radiation_sum,temperature_2m_max",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
        "timezone": "auto", "forecast_days": 2,
    })
    d = _get_json("https://api.open-meteo.com/v1/forecast?" + q)
    cur = d.get("current", {})
    daily = d.get("daily", {})
    def d0(k, i):
        v = daily.get(k) or []
        return v[i] if len(v) > i else None
    return {
        "temp_f":        cur.get("temperature_2m"),
        "apparent_f":    cur.get("apparent_temperature"),
        "humidity_pct":  cur.get("relative_humidity_2m"),
        "cloud_pct":     cur.get("cloud_cover"),
        "shortwave_wm2": cur.get("shortwave_radiation"),
        "wind_mph":      cur.get("wind_speed_10m"),
        "today_radiation_mj":    d0("shortwave_radiation_sum", 0),
        "today_tmax_f":          d0("temperature_2m_max", 0),
        "tomorrow_radiation_mj": d0("shortwave_radiation_sum", 1),
        "tomorrow_tmax_f":       d0("temperature_2m_max", 1),
    }


def init_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    cols = ", ".join(f"{c} REAL" for c in WX_COLS)
    db.execute(f"CREATE TABLE IF NOT EXISTS weather (ts INTEGER PRIMARY KEY, ok INTEGER, {cols}, raw TEXT)")
    db.commit()
    return db


def log_once(db, lat, lon):
    ts = int(time.time())
    try:
        w = fetch_weather(lat, lon)
    except Exception as e:
        # Recording the miss is itself a DB write and can fail (a locked or full DB). It
        # is guarded so that a fetch error plus a DB error still returns False instead
        # of raising out of the handler and ending the collector.
        try:
            db.execute("INSERT OR REPLACE INTO weather (ts, ok) VALUES (?, 0)", (ts,))
            db.commit()
        except Exception as e2:
            print(f"[{ts}] weather MISS (and failed to record it: {e2!r})", flush=True)
        print(f"[{ts}] weather MISS: {e}", flush=True); return False
    ph = ", ".join(["?"] * (2 + len(WX_COLS) + 1))
    vals = [ts, 1] + [w[c] for c in WX_COLS] + [json.dumps(w, separators=(",", ":"))]
    db.execute(f"INSERT OR REPLACE INTO weather (ts, ok, {', '.join(WX_COLS)}, raw) VALUES ({ph})", vals)
    db.commit()
    print(f"[{ts}] outdoor={w['temp_f']}F (feels {w['apparent_f']}) cloud={w['cloud_pct']}% "
          f"sun={w['shortwave_wm2']}W/m2 | tmrw solar={w['tomorrow_radiation_mj']}MJ "
          f"tmax={w['tomorrow_tmax_f']}F", flush=True)
    return True


def main():
    ap = argparse.ArgumentParser(description="Open-Meteo exterior weather -> SQLite (no API key)")
    ap.add_argument("--db", default=default_db_path())
    ap.add_argument("--lat", type=float, default=os.environ.get("SOLAR_FOLLOWER_LAT"))
    ap.add_argument("--lon", type=float, default=os.environ.get("SOLAR_FOLLOWER_LON"))
    ap.add_argument("--zip", dest="zipc", default=os.environ.get("SOLAR_FOLLOWER_ZIP"))
    ap.add_argument("--interval", type=int, default=900, help="seconds between polls (default 15 min)")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    lat, lon = args.lat, args.lon
    if (lat is None or lon is None) and args.zipc:
        lat, lon, place = resolve_zip(args.zipc)
        print(f"resolved zip {args.zipc} -> {lat},{lon} ({place})", flush=True)
    if lat is None or lon is None:
        sys.exit("need --lat/--lon or --zip (or SOLAR_FOLLOWER_LAT/LON/ZIP in env)")

    db = init_db(args.db)
    print(f"weather up: db={args.db} lat={lat} lon={lon} interval={args.interval}s", flush=True)
    if args.once:
        log_once(db, lat, lon); return
    # log_once() handles a failed fetch itself, but its success path writes to the DB
    # too, and one sqlite3.OperationalError ("database is locked" -- the battery logger
    # and the controller share this file) used to end the process. Log it, drop any
    # half-open transaction, sleep, and poll again.
    while True:
        try:
            log_once(db, lat, lon)
        except Exception as e:
            print(f"weather: loop error, continuing: {type(e).__name__}: {e}", flush=True)
            try:
                db.rollback()
            except Exception:
                pass
        time.sleep(max(300, args.interval))


if __name__ == "__main__":
    main()
