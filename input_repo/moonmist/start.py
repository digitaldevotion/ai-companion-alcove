#!/usr/bin/env python3

import json
import math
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
NOTE = "Reference this moon phase data naturally in conversation if you look out a window at night, go outside in the evening, see the moon or stars, etc.; no reply needed. Do not acknowledge receipt of new moon data. Just treat it as you noticing the moon and night sky."
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_INTERVAL_SECONDS = 43200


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

PROBE_URL = "https://api.open-meteo.com/v1/forecast?latitude=0&longitude=0&daily=moon_phase"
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
        print(f"warning: moon phase API unreachable at startup ({exc}); will keep trying", file=sys.stderr)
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


def get_moon(lat, lon):
    params = urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "daily": "moon_phase",
            "timezone": "auto",
        }
    )
    data = http_get_json(f"https://api.open-meteo.com/v1/forecast?{params}")
    moon = (data.get("daily") or {}).get("moon_phase") or []
    return moon[0] if moon else None


def describe_moon_phase(fraction):
    if fraction is None:
        return None, None
    p = fraction % 1.0
    tolerance = 0.03
    if p < tolerance or p >= 1.0 - tolerance:
        name = "new moon"
    elif abs(p - 0.25) <= tolerance:
        name = "first quarter moon"
    elif abs(p - 0.5) <= tolerance:
        name = "full moon"
    elif abs(p - 0.75) <= tolerance:
        name = "last quarter moon"
    elif p < 0.25:
        name = "waxing crescent moon"
    elif p < 0.5:
        name = "waxing gibbous moon"
    elif p < 0.75:
        name = "waning gibbous moon"
    else:
        name = "waning crescent moon"
    illumination_pct = round((1 - math.cos(2 * math.pi * p)) / 2 * 100)
    return name, illumination_pct


def build_event():
    loc = resolve_location()
    fraction = get_moon(loc["lat"], loc["lon"])
    moon_phase, moon_illumination_pct = describe_moon_phase(fraction)
    if moon_phase is None:
        raise RuntimeError("no moon phase data returned by the API")

    return {
        "channel": CHANNEL,
        "wake": WAKE,
        "timestamp": now_iso(),
        "data": {
            "location": loc["location"],
            "moon_phase": moon_phase,
            "moon_illumination_pct": moon_illumination_pct,
        },
        "note": NOTE,
    }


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
    print(f"[{event['timestamp']}] {data['location']}: {data['moon_phase']} ({data['moon_illumination_pct']}% illuminated) -> {os.path.basename(path)}")


def main():
    ensure_https()
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"moon phase snapshot failed: {exc}", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
