#!/usr/bin/env python3
# ============================================
# Alcove — purge.py
# Consolidated daily retention purge
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
#
# One daily task (00:05, same slot the old orphan-channel prune used)
# that runs EVERY retention-based purge in a single pass, each with its
# own retention knob and its own try/except so one failure can't skip
# the rest:
#
#   orphaned channel data   PRUNE_MIN_AGE_DAYS    (default 180)
#   output/ videos          VIDEO_RETENTION_DAYS  (default 7)
#   output/ images          IMAGE_RETENTION_DAYS  (default 7)
#   diag/ debug dumps       DIAG_RETENTION_DAYS   (default 7)
#   input/ event_*.json     EVENT_RETENTION_DAYS   (default 7)
#   logs/ all log files     LOG_RETENTION_DAYS     (default 15, by mtime)
#
# These absorb the former idle.prune_orphan_channels_task and the four
# idle.cleanup_old_*_task loops (which fired "24h after boot" and thus
# rarely ran on frequently-restarted installs; the fixed daily time
# fixes that).

import time as _time
from datetime import time as dt_time
from pathlib import Path

import discord.ext.tasks as tasks

from .utils import build_channel_key
from .database import get_db, companion_exists, prune_orphan_channels
import config

LOGS_DIR = Path(__file__).parent.parent / "logs"

_client = None


def init(client):
    """Called from on_ready to provide the Discord client (used by the
    orphan-channel purge to discover live channels)."""
    global _client
    _client = client


def _delete_by_age(root, retention_days, pattern=None, suffixes=None):
    """Delete files under *root* older than *retention_days* (by mtime).

    pattern:  when given, recursive glob (e.g. "event_*.json" under input/).
    suffixes: when given, set of allowed file extensions (e.g. {".mp4"}).
    Returns the number of files deleted. Individual unlink failures are
    warned about and never abort the sweep.
    """
    cutoff = _time.time() - (retention_days * 86400)
    deleted = 0
    entries = root.rglob(pattern) if pattern else root.iterdir()
    for f in entries:
        try:
            if not f.is_file():
                continue
            if suffixes is not None and f.suffix not in suffixes:
                continue
            if f.stat().st_mtime < cutoff:
                f.unlink()
                deleted += 1
        except Exception as e:
            print(f"⚠️ Could not delete {f}: {e}")
    return deleted


def _purge_orphaned_channels():
    """Prune messages/settings/anchors/crontab for channels that no longer
    exist in any guild the bot can see (plus DM/_global protection), per
    config.PRUNE_MIN_AGE_DAYS. Returns a short status string."""
    try:
        if _client is None:
            return "skipped (client not initialized)"
        live_names = set()
        for guild in _client.guilds:
            g = guild.name.lower()
            for ch in guild.text_channels:
                live_names.add(build_channel_key(g, ch.name))
            for th in guild.threads:
                live_names.add(build_channel_key(g, th.name))
            # Voice and stage channels host text chat too — commands typed
            # there (e.g. !voicetextmodel) key channel_settings under the
            # voice-channel name, but guild.text_channels only returns
            # TextChannel objects, so without this those keys look like
            # orphans and get their settings pruned.
            for ch in guild.voice_channels:
                live_names.add(build_channel_key(g, ch.name))
            for ch in guild.stage_channels:
                live_names.add(build_channel_key(g, ch.name))

        databases_dir = Path("databases")
        if not databases_dir.is_dir():
            return "skipped (no databases/ dir)"

        companions = []
        for p in databases_dir.iterdir():
            if p.is_dir() and p.name != "registry" and companion_exists(p.name):
                companions.append(p.name.lower())
        if not companions:
            companions = ["default"]

        for comp in companions:
            comp_db = get_db(comp)
            cursor = comp_db.cursor()
            for table in ("messages", "channel_settings", "anchored_memories"):
                cursor.execute(f"SELECT DISTINCT channel FROM {table} WHERE channel LIKE 'dm:::%' OR channel = '_global'")
                for row in cursor.fetchall():
                    live_names.add(row[0])

        if not live_names:
            print("⚠️ purge: no live channels found — skipping channel prune to avoid wiping DB")
            return "skipped (no live channels)"

        total_msg = 0
        total_settings = 0
        total_anchors = 0
        total_crontab = 0
        for comp in companions:
            comp_db = get_db(comp)
            msg_removed, settings_removed, anchors_removed, crontab_removed = prune_orphan_channels(comp_db, live_names)
            total_msg += msg_removed
            total_settings += settings_removed
            total_anchors += anchors_removed
            total_crontab += crontab_removed

        return (f"pruned {total_msg} messages, {total_settings} settings, "
                f"{total_anchors} anchors, {total_crontab} scheduled tasks "
                f"across {len(companions)} companion database(s)")
    except Exception as e:
        print(f"⚠️ orphan channel purge failed: {e}")
        return "FAILED"


def _purge_old_videos():
    """Delete output/ videos older than config.VIDEO_RETENTION_DAYS."""
    try:
        from .video_delivery import _resolve_video_dir
        video_dir = _resolve_video_dir()
        if not video_dir.is_dir():
            return "0 video(s)"
        retention_days = getattr(config, "VIDEO_RETENTION_DAYS", 7)
        deleted = _delete_by_age(video_dir, retention_days, suffixes={".mp4"})
        return f"{deleted} video(s)"
    except Exception as e:
        print(f"⚠️ video purge failed: {e}")
        return "FAILED"


def _purge_old_images():
    """Delete output/ images older than config.IMAGE_RETENTION_DAYS."""
    try:
        from .image_delivery import _resolve_image_dir
        image_dir = _resolve_image_dir()
        if not image_dir.is_dir():
            return "0 image(s)"
        retention_days = getattr(config, "IMAGE_RETENTION_DAYS", 7)
        deleted = _delete_by_age(
            image_dir, retention_days,
            suffixes={".png", ".jpg", ".jpeg", ".gif", ".webp"})
        return f"{deleted} image(s)"
    except Exception as e:
        print(f"⚠️ image purge failed: {e}")
        return "FAILED"


def _purge_old_diag():
    """Delete diag/ debug dumps older than config.DIAG_RETENTION_DAYS."""
    try:
        from .debug import DEBUG_DIR
        if not DEBUG_DIR.is_dir():
            return "0 diag file(s)"
        retention_days = getattr(config, "DIAG_RETENTION_DAYS", 7)
        deleted = _delete_by_age(DEBUG_DIR, retention_days)
        return f"{deleted} diag file(s)"
    except Exception as e:
        print(f"⚠️ diag purge failed: {e}")
        return "FAILED"


def _purge_old_event_files():
    """Delete event_*.json files under input/ older than config.EVENT_RETENTION_DAYS."""
    try:
        from .input_streams import INPUT_ROOT
        input_dir = Path(INPUT_ROOT)
        if not input_dir.is_dir():
            return "0 event file(s)"
        retention_days = getattr(config, "EVENT_RETENTION_DAYS", 7)
        deleted = _delete_by_age(input_dir, retention_days, pattern="event_*.json")
        return f"{deleted} event file(s)"
    except Exception as e:
        print(f"⚠️ event file purge failed: {e}")
        return "FAILED"


def _purge_old_logs():
    """Delete every file directly under logs/ whose mtime is older than
    config.LOG_RETENTION_DAYS. This covers ALL logs that now live there:
    launcher logs (alcove_*), install_deps_*, upgrade_*, and the input
    watchdog logs (input_<companion>_<agent>_*)."""
    try:
        if not LOGS_DIR.is_dir():
            return "0 log file(s)"
        retention_days = getattr(config, "LOG_RETENTION_DAYS", 15)
        deleted = _delete_by_age(LOGS_DIR, retention_days)
        return f"{deleted} log file(s)"
    except Exception as e:
        print(f"⚠️ log purge failed: {e}")
        return "FAILED"


@tasks.loop(time=dt_time(hour=0, minute=5))
async def daily_purge_task():
    """Single daily umbrella for every retention-based purge (00:05)."""
    sections = [
        ("orphan channels", _purge_orphaned_channels),
        ("videos", _purge_old_videos),
        ("images", _purge_old_images),
        ("diag", _purge_old_diag),
        ("events", _purge_old_event_files),
        ("logs", _purge_old_logs),
    ]
    parts = []
    for label, fn in sections:
        parts.append(f"{label}: {fn()}")
    print(f"🧹 daily purge — {', '.join(parts)}")
