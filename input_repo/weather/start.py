#!/usr/bin/env python3

import json
import os
import platform
import re
import shutil
import ssl
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen

CHANNEL = ""
WAKE = "info"
NOTE = "Reference this weather data naturally in conversation if you look out a window, go outside, talk about the weather, etc.; no reply needed. Do not acknowledge receipt of new weather data. Just treat it as you noticing changes in the weather, sky, etc."
URGENT_WAKE = "urgent"
URGENT_CHANNEL = "<default>"  # urgent events must name a channel
URGENT_NOTE = (
    "Severe weather has just arrived (see \"alert\" in data). React to it right away, as you "
    "naturally would: look out the window, mention what you see or hear, and tell the "
    "user, especially if they may be outside or driving. Do not wait for them to speak "
    "first. Do not acknowledge receipt of new weather data."
)
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_INTERVAL_SECONDS = 1800

# Severe-weather alert thresholds (checked every tick).
HIGH_WIND_MPH = 45
EXTREME_HEAT_F = 105   # feels-like
EXTREME_COLD_F = 0     # feels-like
CLEAR_TICKS_TO_REARM = 2

# In-memory alert state. An urgent event fires only when severity rises above
# the level already reported, and the alert re-arms after CLEAR_TICKS_TO_REARM
# consecutive non-severe readings. A restart forgets this and may repeat an alert.
_alert_rank = 0
_clear_streak = 0


def _read_timezone_offset():
    """Read TIMEZONE_OFFSET from Alcove's config.py (searched upward from this
    script). The file is parsed as text, never imported, so no settings or
    keys are loaded into this process. Returns "local" or a number of hours."""
    directory = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        path = os.path.join(directory, "config.py")
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                return "local"
            match = re.search(
                r"""^[ \t]*TIMEZONE_OFFSET[ \t]*=[ \t]*(?:["']([^"']*)["']|([-+]?\d+(?:\.\d+)?))""",
                text,
                re.MULTILINE,
            )
            if not match:
                return "local"
            if match.group(2) is not None:
                return float(match.group(2))
            if match.group(1).strip().lower() == "local":
                return "local"
            print(f"warning: TIMEZONE_OFFSET {match.group(1)!r} in {path} is not 'local' or a number; using server local time", file=sys.stderr)
            return "local"
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return "local"


def now_iso():
    """Timestamp matching Alcove's TIMEZONE_OFFSET setting (re-read every call,
    so config.py edits apply without restarting this agent)."""
    offset = _read_timezone_offset()
    if offset == "local":
        return datetime.now().astimezone().isoformat(timespec="seconds")
    return datetime.now(timezone(timedelta(hours=offset))).isoformat(timespec="seconds")


def load_interval_seconds():
    registry_path = os.path.join(OUTPUT_DIR, "_registry.json")
    try:
        with open(registry_path, "r", encoding="utf-8") as f:
            registry = json.load(f)
        interval = registry["interval_seconds"]
    except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print(f"warning: could not read interval_seconds from {registry_path} ({exc}); using default {DEFAULT_INTERVAL_SECONDS}s", file=sys.stderr)
        return DEFAULT_INTERVAL_SECONDS
    if not isinstance(interval, (int, float)) or interval <= 0:
        print(f"warning: invalid interval_seconds {interval!r} in {registry_path}; using default {DEFAULT_INTERVAL_SECONDS}s", file=sys.stderr)
        return DEFAULT_INTERVAL_SECONDS
    return interval


INTERVAL_SECONDS = load_interval_seconds()


def load_location_override():
    registry_path = os.path.join(OUTPUT_DIR, "_registry.json")
    try:
        with open(registry_path, "r", encoding="utf-8") as f:
            registry = json.load(f)
        location = registry.get("location", "")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"warning: could not read location override from {registry_path} ({exc}); using IP geolocation", file=sys.stderr)
        return ""
    if not isinstance(location, str):
        print(f"warning: invalid location override {location!r} in {registry_path}; using IP geolocation", file=sys.stderr)
        return ""
    return location.strip()


LOCATION_OVERRIDE = load_location_override()
COORDINATE_RE = re.compile(r"^(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)$")
_RESOLVED_OVERRIDE = None

WMO_CONDITIONS = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "rime fog",
    51: "light drizzle",
    53: "drizzle",
    55: "dense drizzle",
    56: "freezing drizzle",
    57: "freezing drizzle",
    61: "slight rain",
    63: "moderate rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "freezing rain",
    71: "slight snowfall",
    73: "moderate snowfall",
    75: "heavy snowfall",
    77: "snow grains",
    80: "slight rain showers",
    81: "rain showers",
    82: "violent rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "thunderstorm with heavy hail",
}


PROBE_URL = "https://api.open-meteo.com/v1/forecast?latitude=0&longitude=0&current=temperature_2m"
SSL_CONTEXT = None


def _usable_ca_file(path):
    return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0


def install_instructions():
    exe = sys.executable
    lines = [
        "error: HTTPS certificate verification is not possible on this machine:",
        "no usable CA bundle was found (the 'certifi' library is missing and this",
        "Python installation has no default CA certificates).",
        "",
        "How to fix on this platform:",
    ]
    if sys.platform == "darwin":
        if "/Library/Frameworks/Python.framework" in exe:
            version = ".".join(platform.python_version_tuple()[:2])
            lines.append(f'  1. Run the python.org installer script: open "/Applications/Python {version}/Install Certificates.command"')
        elif shutil.which("brew"):
            lines.append("  1. brew install ca-certificates")
        else:
            lines.append("  1. python3 -m pip install certifi")
    elif sys.platform.startswith("linux"):
        if shutil.which("apt-get"):
            lines.append("  1. sudo apt-get install ca-certificates python3-certifi")
        elif shutil.which("dnf"):
            lines.append("  1. sudo dnf install ca-certificates python3-certifi")
        elif shutil.which("yum"):
            lines.append("  1. sudo yum install ca-certificates")
        else:
            lines.append("  1. python3 -m pip install certifi")
    elif sys.platform == "win32":
        lines.append("  1. py -m pip install certifi")
    else:
        lines.append("  1. python3 -m pip install certifi")
    lines.append("  2. or set the SSL_CERT_FILE environment variable to the path of a CA bundle (e.g. certifi's cacert.pem)")
    lines.append("")
    lines.append("Then run this script again.")
    return "\n".join(lines)


def _fail_no_ca():
    print(install_instructions(), file=sys.stderr)
    sys.exit(1)


def ensure_https():
    global SSL_CONTEXT
    context = None
    try:
        import certifi

        if _usable_ca_file(certifi.where()):
            context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    if context is None:
        paths = ssl.get_default_verify_paths()
        if _usable_ca_file(paths.cafile) or paths.capath and os.path.isdir(paths.capath) and os.listdir(paths.capath):
            context = ssl.create_default_context()
    if context is None:
        _fail_no_ca()
    try:
        with urlopen(PROBE_URL, timeout=15, context=context):
            pass
    except URLError as exc:
        if isinstance(exc.reason, ssl.CertificateError):
            _fail_no_ca()
        print(f"warning: weather API unreachable at startup ({exc}); will keep trying", file=sys.stderr)
    SSL_CONTEXT = context


def http_get_json(url):
    if SSL_CONTEXT is None:
        ensure_https()
    with urlopen(url, timeout=30, context=SSL_CONTEXT) as response:
        return json.loads(response.read().decode("utf-8"))


def get_location():
    data = http_get_json(
        "http://ip-api.com/json/?fields=status,message,city,region,regionCode,lat,lon"
    )
    if data.get("status") != "success":
        raise RuntimeError(f"IP geolocation failed: {data.get('message', 'unknown error')}")
    return data


def location_from_ip():
    data = get_location()
    city = data.get("city") or ""
    region = data.get("regionCode") or data.get("region") or ""
    if city and region:
        location = f"{city}, {region}"
    else:
        location = city or region or "Unknown location"
    return {"lat": data["lat"], "lon": data["lon"], "location": location}


def location_from_coordinates(text):
    match = COORDINATE_RE.match(text)
    if match is None:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise RuntimeError(f"invalid coordinates in location override {text!r} (latitude must be -90..90, longitude -180..180)")
    return {"lat": lat, "lon": lon, "location": text}


def location_from_name(query):
    params = urlencode({"name": query, "count": 1})
    data = http_get_json(f"https://geocoding-api.open-meteo.com/v1/search?{params}")
    results = data.get("results") or []
    if not results:
        raise RuntimeError(f"location override could not be resolved: {query!r}")
    first = results[0]
    name = first.get("name") or query
    region = first.get("admin1") or first.get("country") or ""
    location = f"{name}, {region}" if region else name
    return {"lat": first["latitude"], "lon": first["longitude"], "location": location}


def resolve_location():
    global _RESOLVED_OVERRIDE
    if not LOCATION_OVERRIDE:
        return location_from_ip()
    if _RESOLVED_OVERRIDE is None:
        _RESOLVED_OVERRIDE = location_from_coordinates(LOCATION_OVERRIDE) or location_from_name(LOCATION_OVERRIDE)
    return _RESOLVED_OVERRIDE


def get_weather(lat, lon):
    params = urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
            "temperature_unit": "fahrenheit",
            "wind_speed_unit": "mph",
            "precipitation_unit": "inch",
        }
    )
    data = http_get_json(f"https://api.open-meteo.com/v1/forecast?{params}")
    return data["current"]


def describe_conditions(weather_code, wind_mph):
    conditions = WMO_CONDITIONS.get(weather_code, "unknown conditions")
    if "snow" in conditions and wind_mph >= 35:
        return "blizzard conditions"
    return conditions


def classify_severity(current):
    """Return (rank, label) for the worst severe condition, or (0, None)."""
    code = current["weather_code"]
    wind_mph = current["wind_speed_10m"]
    feels = current["apparent_temperature"]
    found = []
    if code in (96, 99):
        found.append((3, "thunderstorm with hail"))
    elif code == 95:
        found.append((2, "thunderstorm"))
    if describe_conditions(code, wind_mph) == "blizzard conditions":
        found.append((3, "blizzard conditions"))
    if code in (66, 67):
        found.append((2, "freezing rain"))
    if wind_mph >= HIGH_WIND_MPH:
        found.append((2, f"damaging winds ({round(wind_mph)} mph)"))
    if feels >= EXTREME_HEAT_F:
        found.append((2, f"extreme heat (feels like {round(feels)}F)"))
    if feels <= EXTREME_COLD_F:
        found.append((2, f"extreme cold (feels like {round(feels)}F)"))
    if not found:
        return 0, None
    return max(found, key=lambda item: item[0])


def should_alert(rank):
    """Update alert state; True when an urgent event should fire for this reading."""
    global _alert_rank, _clear_streak
    if rank == 0:
        _clear_streak += 1
        if _clear_streak >= CLEAR_TICKS_TO_REARM:
            _alert_rank = 0
        return False
    _clear_streak = 0
    if rank > _alert_rank:
        _alert_rank = rank
        return True
    return False


def build_event():
    loc = resolve_location()
    current = get_weather(loc["lat"], loc["lon"])
    wind_mph = current["wind_speed_10m"]

    event = {
        "channel": CHANNEL,
        "wake": WAKE,
        "timestamp": now_iso(),
        "data": {
            "location": loc["location"],
            "temp_f": round(current["temperature_2m"]),
            "feels_like_f": round(current["apparent_temperature"]),
            "humidity_pct": round(current["relative_humidity_2m"]),
            "wind_mph": round(wind_mph),
            "precipitation_in": current["precipitation"],
            "conditions": describe_conditions(current["weather_code"], wind_mph),
        },
        "note": NOTE,
    }
    rank, label = classify_severity(current)
    if should_alert(rank):
        # One urgent event replaces the routine snapshot for this tick; it
        # carries the same weather data plus the alert.
        event["channel"] = URGENT_CHANNEL
        event["wake"] = URGENT_WAKE
        event["data"]["alert"] = label
        event["note"] = URGENT_NOTE
    return event


def write_event(event):
    path = os.path.join(OUTPUT_DIR, f"event_{uuid.uuid4().hex}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(event, f, indent=2)
        f.write("\n")
    return path


def run_once():
    event = build_event()
    path = write_event(event)
    data = event["data"]
    tag = " URGENT" if event["wake"] == URGENT_WAKE else ""
    print(f"[{event['timestamp']}]{tag} {data['location']}: {data['temp_f']}F, {data['conditions']} -> {os.path.basename(path)}")


def main():
    ensure_https()
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"weather snapshot failed: {exc}", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
