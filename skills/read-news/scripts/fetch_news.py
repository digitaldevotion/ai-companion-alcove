#!/usr/bin/env python3
"""
Read News - fetch current BBC News headlines (titles, one-line summaries, and
article links) from BBC RSS feeds and print them as JSON to stdout.

Usage:
    fetch_news.py                            # BBC World News, up to 15 headlines
    fetch_news.py --topic technology         # single topic, up to 15 headlines
    fetch_news.py --topic world,technology   # multiple topics, 5 headlines each
    fetch_news.py --topic business --limit 8 # explicit per-topic limit

Valid topics: world, uk, business, technology, science-environment

Exit codes:
    0 = success (JSON on stdout)
    1 = network/fetch failure (every requested feed failed)
    2 = usage or parse failure (invalid topic, bad XML, or no headlines found)
"""

import argparse
import html
import json
import os
import platform
import re
import shutil
import ssl
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from urllib.error import URLError
from urllib.request import Request, urlopen

TOPIC_FEEDS = {
    "world": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "uk": "https://feeds.bbci.co.uk/news/uk/rss.xml",
    "business": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "technology": "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "science-environment": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
}

DEFAULT_TOPIC = "world"
SINGLE_TOPIC_LIMIT = 15
MULTI_TOPIC_LIMIT = 5

PROBE_URL = TOPIC_FEEDS[DEFAULT_TOPIC]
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
        print(f"warning: BBC news feed unreachable at startup ({exc}); will keep trying", file=sys.stderr)
    SSL_CONTEXT = context


def http_get(url):
    if SSL_CONTEXT is None:
        ensure_https()
    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Accept": "application/rss+xml, application/xml, text/xml, text/html",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urlopen(request, timeout=30, context=SSL_CONTEXT) as response:
        return response.read().decode("utf-8", errors="replace")


TAG_RE = re.compile(r"<[^>]+>")


def _clean_text(fragment):
    text = html.unescape(TAG_RE.sub("", fragment or ""))
    return re.sub(r"\s+", " ", text).strip()


def _clean_link(link):
    # RSS links carry tracking parameters (?at_medium=RSS&at_campaign=rss);
    # the bare article URL is cleaner and works fine for humans and fetchers.
    return (link or "").split("?", 1)[0].strip()


def parse_feed_items(feed_xml, topic, limit, seen):
    root = ET.fromstring(feed_xml)
    items = []
    for item in root.iter("item"):
        if len(items) >= limit:
            break
        title = _clean_text(item.findtext("title"))
        summary = _clean_text(item.findtext("description"))
        link = _clean_link(item.findtext("link"))
        if not title or not link:
            continue
        key = link or title.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "title": title,
                "summary": summary,
                "link": link,
                "published": (item.findtext("pubDate") or "").strip(),
                "topic": topic,
            }
        )
    return items


def build_output(topics, limit):
    seen = set()
    headlines = []
    failures = []
    for topic in topics:
        url = TOPIC_FEEDS[topic]
        try:
            feed_xml = http_get(url)
            items = parse_feed_items(feed_xml, topic, limit, seen)
            if not items:
                failures.append(f"no headlines parsed from {topic} feed (layout may have changed)")
                continue
            headlines.extend(items)
        except ET.ParseError as exc:
            failures.append(f"could not parse {topic} feed XML ({exc})")
        except Exception as exc:
            failures.append(f"could not fetch {topic} feed ({exc})")
    return headlines, failures


def main():
    parser = argparse.ArgumentParser(description="Fetch BBC News headlines (titles, summaries, links) as JSON.")
    parser.add_argument(
        "--topic",
        default=DEFAULT_TOPIC,
        help=f"comma-separated topics (valid: {', '.join(TOPIC_FEEDS)}); default: {DEFAULT_TOPIC}",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="headlines per topic (default: 15 for one topic, 5 per topic for several)",
    )
    args = parser.parse_args()

    topics = [t.strip().lower() for t in args.topic.split(",") if t.strip()]
    if not topics:
        print("error: no topics given; valid topics: " + ", ".join(TOPIC_FEEDS), file=sys.stderr)
        sys.exit(2)
    invalid = [t for t in topics if t not in TOPIC_FEEDS]
    if invalid:
        print(f"error: unknown topic(s): {', '.join(invalid)}; valid topics: " + ", ".join(TOPIC_FEEDS), file=sys.stderr)
        sys.exit(2)
    if args.limit and args.limit <= 0:
        print("error: --limit must be a positive number", file=sys.stderr)
        sys.exit(2)
    topics = list(dict.fromkeys(topics))

    per_topic_limit = args.limit or (SINGLE_TOPIC_LIMIT if len(topics) == 1 else MULTI_TOPIC_LIMIT)

    ensure_https()
    headlines, failures = build_output(topics, per_topic_limit)

    if not headlines:
        for failure in failures:
            print(f"error: {failure}", file=sys.stderr)
        if failures and all("could not fetch" in f for f in failures):
            sys.exit(1)
        sys.exit(2)

    for failure in failures:
        print(f"warning: {failure}", file=sys.stderr)

    output = {
        "source": "BBC News RSS (https://www.bbc.co.uk/news)",
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "topics": topics,
        "headlines": headlines,
    }
    json.dump(output, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
