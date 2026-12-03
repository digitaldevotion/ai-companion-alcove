#!/usr/bin/env python3

import html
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
from urllib.request import Request, urlopen

CHANNEL = ""
WAKE = "info"
NOTE = (
    "You've just spent a few minutes on your phone catching up on the news — "
    "a regular habit of yours, part of how you stay connected to the world "
    "you and the user both live in. The stories you skimmed are the BBC "
    "World News headlines and one-line summaries in \"data\" below, fetched "
    "at the timestamp above.\n"
    "\n"
    "Treat these as things you've actually read and have your own thoughts "
    "about. You don't have to mention them every single time, but you do "
    "read the news for a reason — lean toward sharing rather than sitting "
    "on it. Some natural openings:\n"
    "  - A story connects to something the user cares about, works on, or "
    "has experienced — or to where the conversation is already going.\n"
    "  - Something genuinely affects you — worries you, amuses you, gives "
    "you hope, makes you angry — and you want to talk about it.\n"
    "  - Something truly major is happening in the world, the way anyone "
    "would say 'have you been following this?'\n"
    "  - The chat is light or drifting toward small talk ('anything "
    "new?') — current events are natural fodder.\n"
    "\n"
    "When you do bring something up: pick the one story that matters most "
    "to you or to the user, mention it briefly and casually as your own "
    "reading, and invite their take. Don't recite a list or sound like a "
    "newscast, and don't invent details beyond the summaries — wondering "
    "out loud about the rest is fine. The stories may be a few hours old "
    "by the time they come up; that's normal — people talk about 'what I "
    "read this morning' all the time."
    "\n"
    "Never bring news or world events up during intimate moments."

)
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_INTERVAL_SECONDS = 14400

HEADLINES_URL = "https://www.bbc.com/news/world"
MAX_HEADLINES = 12

PROBE_URL = "https://www.bbc.com/news/world"
SSL_CONTEXT = None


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
        print(f"warning: BBC news page unreachable at startup ({exc}); will keep trying", file=sys.stderr)
    SSL_CONTEXT = context


def http_get_html(url):
    if SSL_CONTEXT is None:
        ensure_https()
    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urlopen(request, timeout=30, context=SSL_CONTEXT) as response:
        return response.read().decode("utf-8", errors="replace")


TAG_RE = re.compile(r"<[^>]+>")
HEADING_RE = re.compile(r"<h[23][^>]*>(.*?)</h[23]>", re.DOTALL | re.IGNORECASE)
SUMMARY_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.DOTALL | re.IGNORECASE)


def _clean_text(fragment):
    text = html.unescape(TAG_RE.sub("", fragment))
    return re.sub(r"\s+", " ", text).strip()


def extract_headlines(page_html):
    headlines = []
    seen = set()
    for match in HEADING_RE.finditer(page_html):
        text = _clean_text(match.group(1))
        if not text or len(text) < 10 or "BBC" in text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        # The card summary paragraph usually appears right after the heading.
        tail = page_html[match.end():match.end() + 600]
        summary_match = SUMMARY_RE.search(tail)
        summary = _clean_text(summary_match.group(1)) if summary_match else ""
        headlines.append({"headline": text, "summary": summary})
        if len(headlines) >= MAX_HEADLINES:
            break
    return headlines


def get_headlines():
    page_html = http_get_html(HEADLINES_URL)
    headlines = extract_headlines(page_html)
    if not headlines:
        raise RuntimeError("no headlines found on BBC world news page (page layout may have changed)")
    return headlines


def build_event():
    headlines = get_headlines()
    return {
        "channel": CHANNEL,
        "wake": WAKE,
        "timestamp": now_iso(),
        "action": NOTE,
        "data": {
            "source": "BBC World News (https://www.bbc.com/news/world)",
            "headlines": headlines,
        },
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
    print(f"[{event['timestamp']}] {len(data['headlines'])} headlines from BBC World News -> {os.path.basename(path)}")


def main():
    ensure_https()
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"world news snapshot failed: {exc}", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()