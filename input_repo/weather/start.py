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

DEFAULT_UNITS = "imperial"

# Per-system API parameters, display labels, output keys, and severe-weather
# alert thresholds (checked every tick). Metric thresholds are the equivalents
# of the imperial ones. Heat/cold thresholds apply to feels-like temperature.
UNIT_SYSTEMS = {
    "imperial": {
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "temp_label": "F",
        "wind_label": "mph",
        "temp_key": "temp_f",
        "feels_key": "feels_like_f",
        "wind_key": "wind_mph",
        "precip_key": "precipitation_in",
        "high_wind": 45,
        "blizzard_wind": 35,
        "extreme_heat": 105,
        "extreme_cold": 0,
    },
    "metric": {
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
        "temp_label": "C",
        "wind_label": "km/h",
        "temp_key": "temp_c",
        "feels_key": "feels_like_c",
        "wind_key": "wind_kmh",
        "precip_key": "precipitation_mm",
        "high_wind": 72,
        "blizzard_wind": 56,
        "extreme_heat": 40.6,
        "extreme_cold": -17.8,
    },
}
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


def add_default_units(registry_path, registry):
    """Write the default "units" setting into _registry.json so it is discoverable."""
    registry["units"] = DEFAULT_UNITS
    tmp_path = registry_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(registry, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, registry_path)
    except OSError as exc:
        print(f"warning: could not add default units to {registry_path} ({exc})", file=sys.stderr)
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def load_units():
    registry_path = os.path.join(OUTPUT_DIR, "_registry.json")
    try:
        with open(registry_path, "r", encoding="utf-8") as f:
            registry = json.load(f)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"warning: could not read units from {registry_path} ({exc}); using {DEFAULT_UNITS}", file=sys.stderr)
        return DEFAULT_UNITS
    if not isinstance(registry, dict):
        return DEFAULT_UNITS
    if "units" not in registry:
        add_default_units(registry_path, registry)
        return DEFAULT_UNITS
    units = registry["units"]
    if units is None or (isinstance(units, str) and not units.strip()):
        return DEFAULT_UNITS
    if not isinstance(units, str) or units.strip().lower() not in UNIT_SYSTEMS:
        print(f"warning: invalid units {units!r} in {registry_path} (expected 'imperial' or 'metric'); using {DEFAULT_UNITS}", file=sys.stderr)
        return DEFAULT_UNITS
    return units.strip().lower()


UNITS = load_units()
U = UNIT_SYSTEMS[UNITS]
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
            "temperature_unit": U["temperature_unit"],
            "wind_speed_unit": U["wind_speed_unit"],
            "precipitation_unit": U["precipitation_unit"],
        }
    )
    data = http_get_json(f"https://api.open-meteo.com/v1/forecast?{params}")
    return data["current"]


def describe_conditions(weather_code, wind):
    conditions = WMO_CONDITIONS.get(weather_code, "unknown conditions")
    if "snow" in conditions and wind >= U["blizzard_wind"]:
        return "blizzard conditions"
    return conditions


def classify_severity(current):
    """Return (rank, label) for the worst severe condition, or (0, None)."""
    code = current["weather_code"]
    wind = current["wind_speed_10m"]
    feels = current["apparent_temperature"]
    found = []
    if code in (96, 99):
        found.append((3, "thunderstorm with hail"))
    elif code == 95:
        found.append((2, "thunderstorm"))
    if describe_conditions(code, wind) == "blizzard conditions":
        found.append((3, "blizzard conditions"))
    if code in (66, 67):
        found.append((2, "freezing rain"))
    if wind >= U["high_wind"]:
        found.append((2, f"damaging winds ({round(wind)} {U['wind_label']})"))
    if feels >= U["extreme_heat"]:
        found.append((2, f"extreme heat (feels like {round(feels)}{U['temp_label']})"))
    if feels <= U["extreme_cold"]:
        found.append((2, f"extreme cold (feels like {round(feels)}{U['temp_label']})"))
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
    wind = current["wind_speed_10m"]

    event = {
        "channel": CHANNEL,
        "wake": WAKE,
        "timestamp": now_iso(),
        "data": {
            "location": loc["location"],
            U["temp_key"]: round(current["temperature_2m"]),
            U["feels_key"]: round(current["apparent_temperature"]),
            "humidity_pct": round(current["relative_humidity_2m"]),
            U["wind_key"]: round(wind),
            U["precip_key"]: current["precipitation"],
            "conditions": describe_conditions(current["weather_code"], wind),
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
    print(f"[{event['timestamp']}]{tag} {data['location']}: {data[U['temp_key']]}{U['temp_label']}, {data['conditions']} -> {os.path.basename(path)}")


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
