#!/usr/bin/env python3

import json
import os
import random
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

CHANNEL = ""
WAKE = "info"
NOTE = "The user's music/media just changed to the track in data (\"source\" is the app playing it); no reply needed. Reference it naturally in conversation if relevant (you can hear it playing), but do not announce each new track or acknowledge receipt of this data."
STOPPED_NOTE = "The user's music has stopped (see \"reason\" in data); no reply needed. Do not acknowledge receipt of this data. Just treat it as the music no longer playing."
URGENT_WAKE = "urgent"
URGENT_CHANNEL = "<default>"  # urgent events must name a channel
URGENT_NOTE = "A different song just started playing (see \"now_playing\" in data; \"source\" is the app playing it). React to it right away, as you naturally would: comment on it, hum along, ask about it, or tie it to what you were just talking about. Do not wait for the user to speak first. If the moment is intense or serious, keep it subtle or let it pass. Do not acknowledge receipt of this data."
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_INTERVAL_SECONDS = 60
DEFAULT_PROACTIVE_EVENTS = True
DEFAULT_PROACTIVE_ODDS = 10
DEFAULT_PROACTIVE_COOLDOWN_SECONDS = 600
OSASCRIPT_TIMEOUT_SECONDS = 15
FIELD_SEP = "\x1f"

# macOS: each player is probed with its own AppleScript. The app's process is
# checked with pgrep first, so a closed player is never launched (or asked
# for Automation permission). Each script returns one line: a state keyword,
# or "PLAYING" followed by unit-separator delimited fields.
MAC_PLAYERS = [
    # (display name, process name, AppleScript, duration divisor to get seconds)
    (
        "Spotify",
        "Spotify",
        '''
tell application "Spotify"
    if player state is playing then
        set sep to ASCII character 31
        set t to current track
        set trackName to ""
        set trackArtist to ""
        set trackAlbum to ""
        set trackDuration to 0
        set trackUrl to ""
        try
            set trackName to name of t
        end try
        try
            set trackArtist to artist of t
        end try
        try
            set trackAlbum to album of t
        end try
        try
            set trackDuration to duration of t
        end try
        try
            set trackUrl to spotify url of t
        end try
        if trackUrl starts with "spotify:ad" then return "AD"
        return "PLAYING" & sep & trackName & sep & trackArtist & sep & trackAlbum & sep & "" & sep & "0" & sep & (trackDuration as text)
    else if player state is paused then
        return "PAUSED"
    else
        return "STOPPED"
    end if
end tell
''',
        1000.0,  # Spotify reports duration in milliseconds
    ),
    (
        "Music",
        "Music",
        '''
tell application "Music"
    if player state is playing then
        set sep to ASCII character 31
        set t to current track
        set trackName to ""
        set trackArtist to ""
        set trackAlbum to ""
        set trackGenre to ""
        set trackYear to 0
        set trackDuration to 0
        try
            set trackName to name of t
        end try
        try
            set trackArtist to artist of t
        end try
        try
            set trackAlbum to album of t
        end try
        try
            set trackGenre to genre of t
        end try
        try
            set trackYear to year of t
        end try
        try
            set trackDuration to duration of t
        end try
        return "PLAYING" & sep & trackName & sep & trackArtist & sep & trackAlbum & sep & trackGenre & sep & (trackYear as text) & sep & (trackDuration as text)
    else if player state is paused then
        return "PAUSED"
    else
        return "STOPPED"
    end if
end tell
''',
        1.0,
    ),
]

# In-memory state. Silent at startup until music is first heard; after that,
# one event per track change and one "stopped" event per stop. A restart
# forgets this and may repeat the current track.
_last_track_key = None   # track currently playing (cleared on stop)
_last_heard_key = None   # last track ever heard (kept across stops, to tell a resume from a real change)
_was_playing = False
_last_urgent_at = None   # time.monotonic() of the last urgent event
_warned = set()
_last_error = None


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


def _warn_once(message):
    if message not in _warned:
        _warned.add(message)
        print(f"warning: {message}", file=sys.stderr)


def load_proactive_settings():
    """Read the proactive-event settings from _registry.json on every call, so
    edits apply without restarting. Invalid values fall back to the defaults.
    Returns (enabled, odds, cooldown_seconds)."""
    registry_path = os.path.join(OUTPUT_DIR, "_registry.json")
    try:
        with open(registry_path, "r", encoding="utf-8") as f:
            registry = json.load(f)
        if not isinstance(registry, dict):
            raise ValueError("registry is not a JSON object")
    except (OSError, ValueError) as exc:
        _warn_once(f"could not read proactive settings from {registry_path} ({exc}); using defaults")
        return DEFAULT_PROACTIVE_EVENTS, DEFAULT_PROACTIVE_ODDS, DEFAULT_PROACTIVE_COOLDOWN_SECONDS

    enabled = registry.get("proactive_events", DEFAULT_PROACTIVE_EVENTS)
    if not isinstance(enabled, bool):
        _warn_once(f"invalid proactive_events {enabled!r} in {registry_path}; using default {DEFAULT_PROACTIVE_EVENTS}")
        enabled = DEFAULT_PROACTIVE_EVENTS

    odds = registry.get("proactive_event_odds", DEFAULT_PROACTIVE_ODDS)
    if isinstance(odds, bool) or not isinstance(odds, int) or odds < 1:
        _warn_once(f"invalid proactive_event_odds {odds!r} in {registry_path} (need an integer >= 1); using default {DEFAULT_PROACTIVE_ODDS}")
        odds = DEFAULT_PROACTIVE_ODDS

    cooldown = registry.get("proactive_event_cooldown_seconds", DEFAULT_PROACTIVE_COOLDOWN_SECONDS)
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or cooldown < 0:
        _warn_once(f"invalid proactive_event_cooldown_seconds {cooldown!r} in {registry_path}; using default {DEFAULT_PROACTIVE_COOLDOWN_SECONDS}")
        cooldown = DEFAULT_PROACTIVE_COOLDOWN_SECONDS
    return enabled, odds, cooldown


def should_go_urgent(is_track_change):
    """True when this track change should be sent as an urgent event. Only a
    different track than the last one heard qualifies (not a first track after
    startup, not a resume of the same track)."""
    global _last_urgent_at
    if not is_track_change:
        return False
    enabled, odds, cooldown = load_proactive_settings()
    if not enabled:
        return False
    if _last_urgent_at is not None and time.monotonic() - _last_urgent_at < cooldown:
        return False
    if random.randint(1, odds) != 1:
        return False
    _last_urgent_at = time.monotonic()
    return True


def _clean_track(title, artist, album, genre, year, duration_sec, source):
    track = {"title": title, "artist": artist, "album": album, "genre": genre, "source": source}
    try:
        year_value = int(float(year))
        if year_value > 0:
            track["year"] = year_value
    except (TypeError, ValueError):
        pass
    try:
        duration_value = round(float(duration_sec))
        if duration_value > 0:
            track["duration_sec"] = duration_value
    except (TypeError, ValueError):
        pass
    return {k: v for k, v in track.items() if v not in ("", None)}


def _mac_process_running(process_name):
    return subprocess.run(["pgrep", "-x", process_name], capture_output=True).returncode == 0


def _query_mac_player(name, script, duration_divisor):
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=OSASCRIPT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{name}: osascript timed out after {OSASCRIPT_TIMEOUT_SECONDS}s")
    if result.returncode != 0:
        message = result.stderr.strip() or f"osascript exited with {result.returncode}"
        if "-1743" in message or "not authorized" in message.lower():
            message += (
                f"\n  macOS blocked access to {name}. Grant permission in System Settings > "
                f"Privacy & Security > Automation (allow your terminal/Python to control {name}), "
                "then it will work on the next tick."
            )
        raise RuntimeError(f"{name}: {message}")

    output = result.stdout.rstrip("\n")
    if output == "PAUSED":
        return {"state": "paused"}
    if output == "STOPPED":
        return {"state": "stopped"}
    if output == "AD":
        return {"state": "ad"}
    parts = output.split(FIELD_SEP)
    if parts[0] != "PLAYING" or len(parts) != 7:
        raise RuntimeError(f"{name}: unexpected osascript output: {output!r}")
    _, title, artist, album, genre, year, duration = parts
    try:
        duration_sec = float(duration) / duration_divisor
    except ValueError:
        duration_sec = 0
    return {"state": "playing", "track": _clean_track(title, artist, album, genre, year, duration_sec, name)}


def query_mac():
    """Check Spotify, then Music; the first one that is playing wins. Players
    that are not running are skipped without being launched. Errors from one
    player don't hide a result from the other; they are raised only if nothing
    was playing."""
    states = []
    errors = []
    for name, process_name, script, divisor in MAC_PLAYERS:
        if not _mac_process_running(process_name):
            continue
        try:
            status = _query_mac_player(name, script, divisor)
        except RuntimeError as exc:
            errors.append(str(exc))
            continue
        if status["state"] == "playing":
            return status
        states.append(status["state"])
    if errors:
        raise RuntimeError("; ".join(errors))
    for state in ("ad", "paused", "stopped"):
        if state in states:
            return {"state": state}
    return {"state": "not_running"}


def _windows_app_name(app_id):
    """Turn an SMTC app id (e.g. 'Spotify.exe' or 'SpotifyAB.SpotifyMusic_xxx!Spotify') into a short name."""
    name = (app_id or "").split("!")[-1]
    if name.lower().endswith(".exe"):
        name = name[:-4]
    return name or "unknown"


async def _query_windows_async():
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as SessionManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )

    manager = await SessionManager.request_async()
    sessions = list(manager.get_sessions())
    current = manager.get_current_session()
    if current is not None:
        # Prefer the system's current session when several apps are playing.
        current_id = current.source_app_user_model_id
        sessions.sort(key=lambda s: s.source_app_user_model_id != current_id)

    saw_paused = False
    for session in sessions:
        status = session.get_playback_info().playback_status
        if status == PlaybackStatus.PLAYING:
            props = await session.try_get_media_properties_async()
            duration_sec = 0
            try:
                timeline = session.get_timeline_properties()
                duration_sec = (timeline.end_time - timeline.start_time).total_seconds()
            except Exception:
                pass
            track = _clean_track(
                props.title,
                props.artist,
                props.album_title,
                ", ".join(str(g) for g in (props.genres or [])),
                0,
                duration_sec,
                _windows_app_name(session.source_app_user_model_id),
            )
            return {"state": "playing", "track": track}
        if status == PlaybackStatus.PAUSED:
            saw_paused = True
    if saw_paused:
        return {"state": "paused"}
    return {"state": "stopped" if sessions else "not_running"}


def query_windows():
    """Ask Windows' system media session (any app that registers with it:
    Spotify, Apple Music, browsers, VLC, ...)."""
    try:
        import asyncio

        return asyncio.run(_query_windows_async())
    except ImportError:
        raise RuntimeError(
            "the winrt packages are not installed. Run Alcove's install_deps.py, or:\n"
            "  python -m pip install winrt-runtime winrt-Windows.Media.Control "
            "winrt-Windows.Foundation winrt-Windows.Foundation.Collections\n"
            "(requires Python 3.11 or newer)"
        )


def query_music():
    """Return {"state": "playing" | "paused" | "stopped" | "not_running" | "ad", "track": {...}}.
    Raises RuntimeError when the platform query fails."""
    if sys.platform == "darwin":
        return query_mac()
    return query_windows()


STOP_REASONS = {
    "paused": "paused",
    "stopped": "stopped",
    "not_running": "player closed",
}


def build_event(status):
    """Return an event for this reading, or None when nothing should be emitted."""
    global _last_track_key, _last_heard_key, _was_playing

    if status["state"] == "ad":
        return None  # an ad is neither a track change nor a stop

    if status["state"] == "playing":
        track = status["track"]
        key = (track.get("source"), track.get("title"), track.get("artist"), track.get("album"))
        changed = not _was_playing or key != _last_track_key
        is_track_change = _last_heard_key is not None and key != _last_heard_key
        _was_playing = True
        _last_track_key = key
        _last_heard_key = key
        if not changed:
            return None
        event = {
            "channel": CHANNEL,
            "wake": WAKE,
            "timestamp": now_iso(),
            "data": {"now_playing": track},
            "note": NOTE,
        }
        if should_go_urgent(is_track_change):
            event["channel"] = URGENT_CHANNEL
            event["wake"] = URGENT_WAKE
            event["note"] = URGENT_NOTE
        return event

    if not _was_playing:
        return None
    _was_playing = False
    _last_track_key = None
    return {
        "channel": CHANNEL,
        "wake": WAKE,
        "timestamp": now_iso(),
        "data": {"now_playing": None, "reason": STOP_REASONS[status["state"]]},
        "note": STOPPED_NOTE,
    }


def write_event(event):
    path = os.path.join(OUTPUT_DIR, f"event_{uuid.uuid4().hex}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(event, f, indent=2)
        f.write("\n")
    return path


def run_once():
    global _last_error
    try:
        status = query_music()
    except RuntimeError as exc:
        # Log a given failure once, not every tick.
        if str(exc) != _last_error:
            print(f"music query failed: {exc}", file=sys.stderr)
            _last_error = str(exc)
        return
    _last_error = None

    event = build_event(status)
    if event is None:
        return
    path = write_event(event)
    track = event["data"]["now_playing"]
    if track:
        summary = f"{track.get('title', 'Unknown')} - {track.get('artist', 'Unknown artist')}"
    else:
        summary = f"stopped ({event['data']['reason']})"
    tag = " URGENT" if event["wake"] == URGENT_WAKE else ""
    print(f"[{event['timestamp']}]{tag} {summary} -> {os.path.basename(path)}")


def main():
    if sys.platform not in ("darwin", "win32"):
        print("error: test_music only supports macOS (Spotify / Music) and Windows (system media session).", file=sys.stderr)
        sys.exit(1)
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"music snapshot failed: {exc}", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
