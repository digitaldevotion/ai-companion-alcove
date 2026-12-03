#!/usr/bin/env python3
# ============================================
# Alcove — input_streams.py
# Per-turn external input stream processor.
#
# Called by main.py / idle.py prompt paths via process_input_stream()
# BEFORE history assembly, so the keep data can be save_message()'d into
# the DB ahead of the history load, and the temp data can be appended to
# the in-payload ephemeral zone. Produces two output files per turn
# under the OS temp dir (alcove_input/), named per calling channel
# (<channel> = sanitized channel key, e.g. guild:::channel ->
# guild-channel):
#   context_out/<companion>/context_keep_<channel>_<RUN_ID>.txt  -> INPUT_KEEP_DATA
#   context_out/<companion>/context_temp_<channel>_<RUN_ID>.txt -> INPUT_TEMP_DATA
#
# Channel scoping: each event file's optional "channel" field selects
# which channel's turns may process it —
#   missing / ""  -> every channel (unscoped)
#   "<default>"   -> only the companion's default input channel
#   "guild:::channel" -> only that exact channel
# Channel-ineligible events are left in place (never processed,
# archived, or counted) until a matching call picks them up.
#
# Files that exist but cannot be read/parsed yet (producer mid-write on a
# synced/slow filesystem, transient cloud-sync state) are eligible for NO
# channel: left in place and retried on a later turn. Files still
# unparseable after UNPARSEABLE_EVICT_SECONDS are quarantined to errors/
# (which is never auto-deleted) so one bad file can neither block the
# stream forever nor be silently destroyed.
#
# Urgent events: an event file with "wake": "urgent" is (a) marked with a
# one-line importance banner in the context output (render_event), (b)
# sorted ahead of other events so max_recent_entries can never push it into
# the skipped archive, and (c) picked up by urgent_input_tick_task, a
# 60-second timer that prompts the companion in the event's channel via
# idle._run_idle_prompt (which in turn calls process_input_stream). Urgent
# events must name a channel ("<default>" or "guild:::channel").
#
# Event images: an event may carry images. The producer writes each image
# file into the agent dir FIRST (tmp name, then atomic rename), then the
# event JSON LAST. Image names are event_<hex32>_<n>.<png|jpg|jpeg|gif|webp>
# where <hex32> is the OWNING event's id (event_<hex32>.json); the event
# lists them in an optional "images": ["event_<hex32>_1.jpg", ...] field
# (a single string is also accepted). The consumer enforces the naming rule
# (an event can only claim its own images, no path components, <=10 MB each),
# fills one raw-byte budget (state.INPUT_STREAM_MAX_IMAGE_BYTES) across all
# events of a turn in priority order (urgent first, then newest first), and
# returns the images as data URIs: process_input_stream returns
# (keep_text, temp_text, keep_images, temp_images). Images ride the same
# keep/temp split as the text but are NEVER persisted (keep text is saved,
# the pixels are sent in this turn's ephemeral block only). Processed images
# move with their event into archive_processed/.../context_images and
# skipped ones into archive_skipped/ (both reset every call); images are
# never sent to errors/. Orphaned images (no sibling event file, older than
# ORPHAN_IMAGE_SECONDS) are deleted. Event ordering/skip rules are unchanged;
# over-budget/rejected images only add a note to their event's text.
#
# Backlog pruning: the urgent tick also prunes each agent dir that holds more
# than PRUNE_MULTIPLIER x max_recent_entries events (oldest deleted first,
# urgent events exempt), under the same lock as process_input_stream.
#
# CLI usage (manual test): python modules/input_streams.py [companion [channel [default_input_channel]]]
# ============================================
import asyncio
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid

import discord.ext.tasks as tasks

# Override knobs: when set (non-None), they replace the values passed by
# the caller. Leave None to let main.py/idle.py drive them per turn.
COMPANION_NAME = None        # e.g. "default" to force one companion
TARGET_CHANNEL = None        # calling channel (guild:::channel / dm:::user)
DEFAULT_INPUT_CHANNEL = None  # companion's default input channel, or None

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INPUT_ROOT = os.path.join(_ROOT, "input")
OUTPUT_ROOT = os.path.join(tempfile.gettempdir(), "alcove_input")
REGISTRY_FILE = "_registry.json"
CONTEXT_KEEP_DIR = "context_keep"  # -> INPUT_KEEP_DATA (persisted via save_message)
CONTEXT_TEMP_DIR = "context_temp"  # -> INPUT_TEMP_DATA (ephemeral, never persisted)
# Channel tag in an event file meaning "deliver on the default input
# channel" — only processed when the current channel IS the default.
DEFAULT_CHANNEL_TAG = "<default>"
EVENT_RE = re.compile(r"event_[0-9a-f]{32}\.json")
# Event images: written by the producer next to the event JSON BEFORE the
# event itself (so an event can never be picked up ahead of its images),
# named after their owning event: event_<hex32>_<n>.<ext>. Never matches
# EVENT_RE, so image files are invisible to event discovery. Each image
# belongs to exactly one event; the event's "images" list names them.
IMAGE_RE = re.compile(r"event_([0-9a-f]{32})_(\d+)\.((?i:png|jpe?g|gif|webp))")
IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
CONTEXT_IMAGES_DIR = "context_images"  # processed event images (temp dir; reset every turn)
IMAGE_MAX_FILE_BYTES = 10 * 1024 * 1024  # sanity cap on any single image file
# Image files with no sibling event_<hex>.json and older than this are
# orphans (producer crashed between writes, event quarantined, ...) and are
# deleted. Deliberately far longer than UNPARSEABLE_EVICT_SECONDS.
ORPHAN_IMAGE_SECONDS = 3600
RUN_ID = uuid.uuid4().hex[:8]
# Sentinel returned by get_event_meta() when an event file exists but cannot
# be read or parsed yet (producer mid-write, transient cloud-sync state, or
# corruption). It matches NO channel (see event_matches_channel), so the
# file is left in place and retried on a later turn instead of being
# misrouted as "unscoped" and then destroyed.
UNPARSEABLE_CHANNEL = "__unparseable__"
# Files still unparseable after this many seconds are quarantined to
# errors/ (preserved — that directory is never reset/deleted) so one bad
# file can neither block the stream forever nor vanish silently.
UNPARSEABLE_EVICT_SECONDS = 600
# Urgent-event handling (internal; intentionally not in config.py).
URGENT_WAKE = "urgent"
URGENT_SCAN_SECONDS = 60
URGENT_RETRY_SECONDS = 300  # backoff after a failed urgent prompt run
URGENT_LOG_LABEL = "urgent_input_tick"
URGENT_PROMPT = ("time has passed. Please review your latest inputs for any "
                 "important or meaningful updates and weave them into your "
                 "narrative.")
URGENT_MARKER = ("⚠️ [URGENT — high-priority input event; give it prompt "
                 "attention]")


def _dirs_for(companion_name):
    processed_dir = os.path.join(OUTPUT_ROOT, "archive_processed", companion_name)
    skipped_dir = os.path.join(OUTPUT_ROOT, "archive_skipped", companion_name)
    context_out_dir = os.path.join(OUTPUT_ROOT, "context_out", companion_name)
    errors_dir = os.path.join(OUTPUT_ROOT, "errors", companion_name)
    return processed_dir, skipped_dir, context_out_dir, errors_dir


def reset_dir(path):
    os.makedirs(path, exist_ok=True)
    for name in os.listdir(path):
        full = os.path.join(path, name)
        if os.path.isdir(full) and not os.path.islink(full):
            reset_dir(full)
        else:
            try:
                os.unlink(full)
            except OSError:
                pass


def find_registry_subdirs(input_dir):
    return sorted(
        os.path.join(input_dir, name)
        for name in os.listdir(input_dir)
        if os.path.isdir(os.path.join(input_dir, name))
        and os.path.isfile(os.path.join(input_dir, name, REGISTRY_FILE))
    )


def get_event_files(subdir):
    files = []
    for name in os.listdir(subdir):
        full = os.path.join(subdir, name)
        if EVENT_RE.fullmatch(name) and os.path.isfile(full):
            try:
                files.append((name, os.path.getmtime(full)))
            except OSError:
                pass
    return files


def file_sort_key(item):
    name, mtime = item
    digits = re.search(r"\d+", name)
    return (-mtime, int(digits.group()) if digits else 0)


_META_CACHE = {}  # (path, mtime) -> (channel, wake); successful parses only
_META_CACHE_MAX = 5000


def get_event_meta(subdir, name, mtime=None):
    """Return (channel, wake) for an event file with a single parse.

    Cached by (path, mtime) so the 60s urgent scan doesn't re-parse hundreds
    of unchanged files. Unreadable / half-written / non-object files return
    (UNPARSEABLE_CHANNEL, "") and are never cached.
    """
    path = os.path.join(subdir, name)
    key = None
    if mtime is not None:
        key = (path, mtime)
        hit = _META_CACHE.get(key)
        if hit is not None:
            return hit
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return UNPARSEABLE_CHANNEL, ""
    except (OSError, ValueError):
        # Unreadable or half-written (producer mid-write on a slow/synced
        # filesystem). This is NOT the same as an unscoped event: return the
        # sentinel so the caller treats the file as eligible for no channel,
        # leaves it in place, and retries it next turn instead of letting the
        # first channel to run consume and destroy it.
        return UNPARSEABLE_CHANNEL, ""
    channel = data.get("channel")
    channel = channel if isinstance(channel, str) or channel is None else str(channel)
    wake = data.get("wake")
    meta = (channel, wake.strip().lower() if isinstance(wake, str) else "")
    if key is not None:
        if len(_META_CACHE) >= _META_CACHE_MAX:
            _META_CACHE.clear()
        _META_CACHE[key] = meta
    return meta


def _norm_channel(value):
    return (value or "").strip().lower()


def _channel_token(channel_name):
    # Filesystem-safe token for the calling channel's key, used in the
    # per-turn context_out filenames (guild:::channel -> guild-channel,
    # dm:::user -> dm-user). Falls back to "nochannel" when empty/None.
    token = re.sub(r"[^A-Za-z0-9._-]+", "-", (channel_name or "").strip()).strip("-")
    return token or "nochannel"


def event_matches_channel(event_channel, channel_name, default_input_channel):
    """Channel-scoping rules for an event file's "channel" tag.

    Returns True when an event tagged `event_channel` may be processed by
    a call running as `channel_name`:
      - missing / "" / whitespace -> always eligible (unscoped)
      - "<default>" -> eligible iff a default input channel is set AND
        the current channel IS that default
      - "guild:::channel" -> eligible iff it equals the current channel
      - UNPARSEABLE_CHANNEL (get_event_meta couldn't read/parse the file) ->
        never eligible: the file is left in place and retried next turn.
    Comparisons are whitespace-trimmed and case-insensitive.
    """
    tag = _norm_channel(event_channel)
    if not tag:
        return True
    if tag == DEFAULT_CHANNEL_TAG:
        default = _norm_channel(default_input_channel)
        return bool(default) and default == _norm_channel(channel_name)
    return tag == _norm_channel(channel_name)


def move_stale(src, dst, hwm):
    try:
        if os.path.getmtime(src) > hwm:
            # print(f"warning: left in place (newer than high-water mark): {os.path.basename(src)}")
            return False
        if os.path.exists(dst):
            # print(f"warning: left in place (target already exists): {os.path.basename(dst)}")
            return False
        shutil.move(src, dst)
        return True
    except OSError:
        # Vanished mid-run (FileNotFoundError) or transiently locked/held by
        # a sync client, scanner, or pruner (PermissionError on Windows):
        # leave it in place and retry on a later turn.
        # print(f"warning: left in place (vanished/locked mid-run): {os.path.basename(src)}")
        return False


def sweep_orphan_images(subdir):
    """Delete image files whose owning event file no longer exists.

    Only files matching IMAGE_RE are ever touched (never start.py,
    _registry.json, or misnamed files), and only when there is no sibling
    event_<same hex>.json and the file is older than ORPHAN_IMAGE_SECONDS.
    Images of channel-ineligible / not-yet-parseable events have a sibling
    event, so they are never swept. Returns {hex: [image names]} for the
    images that remain.
    """
    by_hex = {}
    try:
        names = os.listdir(subdir)
    except OSError:
        return by_hex
    present = set(names)
    now = time.time()
    for name in names:
        m = IMAGE_RE.fullmatch(name)
        if not m:
            continue
        hex_id = m.group(1)
        full = os.path.join(subdir, name)
        if f"event_{hex_id}.json" not in present:
            try:
                if os.path.isfile(full) and now - os.path.getmtime(full) > ORPHAN_IMAGE_SECONDS:
                    os.unlink(full)
                    continue
            except OSError:
                pass
        by_hex.setdefault(hex_id, []).append(name)
    return by_hex


def move_event_images(subdir, hex_id, images_by_hex, dst_dir, dst_prefix=""):
    """Move every image owned by event <hex_id> into dst_dir (best effort)."""
    names = images_by_hex.get(hex_id)
    if not names:
        return
    os.makedirs(dst_dir, exist_ok=True)
    for img in names:
        src = os.path.join(subdir, img)
        dst = os.path.join(dst_dir, dst_prefix + img)
        try:
            if os.path.isfile(src) and not os.path.exists(dst):
                shutil.move(src, dst)
        except OSError:
            # Left in place: the orphan sweep removes it once its event is gone.
            pass


def process_subdir(subdir, channel_name, default_input_channel, processed_dir, skipped_dir, errors_dir):
    label = os.path.basename(subdir)
    try:
        with open(os.path.join(subdir, REGISTRY_FILE)) as f:
            registry = json.load(f)
        max_recent = int(registry["max_recent_entries"])
        keep = bool(registry.get("keep_in_session_history", False))
    except (OSError, json.JSONDecodeError, KeyError, ValueError):
        return [], [], []

    images_by_hex = sweep_orphan_images(subdir)

    snapshot = get_event_files(subdir)
    if not snapshot:
        # print(f"[{label}] event files: 0")
        return [], [], []

    hwm = max(mtime for _, mtime in snapshot)
    snapshot.sort(key=file_sort_key)

    # Channel eligibility, applied BEFORE the recent/older split so that
    # channel-ineligible events are never promoted, never archived as
    # stale, and never counted against max_recent_entries — they simply
    # stay in input/ until a call from their channel (or, for
    # <default>-tagged events, a call from the default input channel)
    # picks them up.
    eligible, ineligible, urgent_names = [], [], set()
    for name, mtime in snapshot:
        event_channel, wake = get_event_meta(subdir, name, mtime)
        if event_channel == UNPARSEABLE_CHANNEL:
            # Exists but not readable/parsable yet (producer mid-write or
            # corrupted). Eligible for no channel: leave it in place for a
            # later turn — unless it has been unparseable for a long time,
            # in which case quarantine it to errors/ (never auto-deleted,
            # so nothing is silently destroyed and the stream can't be
            # blocked forever by one bad file).
            if time.time() - mtime > UNPARSEABLE_EVICT_SECONDS:
                if move_stale(os.path.join(subdir, name),
                              os.path.join(errors_dir, name), hwm):
                    print(f"🚨 [input_streams] quarantined unparseable event "
                          f"after {UNPARSEABLE_EVICT_SECONDS}s: {name} -> errors/")
            continue
        if event_matches_channel(event_channel, channel_name,
                                 default_input_channel):
            eligible.append((name, mtime))
            if wake == URGENT_WAKE:
                urgent_names.add(name)
        else:
            ineligible.append(name)

    # Urgent events first (stable: newest-first order is kept within each
    # group) so max_recent_entries can never push one into the skipped archive.
    if urgent_names:
        eligible.sort(key=lambda item: 0 if item[0] in urgent_names else 1)

    recent, older = eligible[:max_recent], eligible[max_recent:]

    context_name = CONTEXT_KEEP_DIR if keep else CONTEXT_TEMP_DIR
    context_dir = os.path.join(processed_dir, context_name)
    os.makedirs(context_dir, exist_ok=True)
    prefix = f"{label}_{'keep' if keep else 'tmp'}_"

    processed, skipped, left = [], [], list(ineligible)
    for name, _ in older:
        if move_stale(os.path.join(subdir, name), os.path.join(skipped_dir, name), hwm):
            skipped.append(name)
            # Images follow their event into the (per-turn reset) skipped
            # archive; never to errors/, which is never cleaned.
            move_event_images(subdir, name[6:38], images_by_hex, skipped_dir)
        else:
            left.append(name)

    images_dir = os.path.join(processed_dir, CONTEXT_IMAGES_DIR)
    for name, _ in recent:
        target = prefix + name
        if move_stale(os.path.join(subdir, name), os.path.join(context_dir, target), hwm):
            processed.append(target)
            # Prefixed identically to the event so build_context_output can
            # locate them (reset every turn with the rest of processed_dir).
            move_event_images(subdir, name[6:38], images_by_hex, images_dir, prefix)
        else:
            left.append(name)

    # hwm_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(hwm))
    # print(f"[{label}] event files: {len(snapshot)}  max_recent_entries: {max_recent}  high-water mark: {hwm_text}")
    # print(f"[{label}] processed -> {processed_dir}/{context_name}: {', '.join(processed) or 'none'}")
    # print(f"[{label}] skipped -> {skipped_dir}: {', '.join(skipped) or 'none'}")
    # print(f"[{label}] left in place: {', '.join(left) or 'none'}")
    return processed, skipped, left


CONTEXT_OUT_HEADER = (
    "- The following information is part of an input stream of data approved "
    "by the user. The information contained may or may not provide additional "
    "useful context within the current conversation. Use where needed/appropriate."
)

# Maps context dir -> (filename suffix, fence title). The fence title
# carries the group name so each input source is self-describing:
#   temp -> --- BEGIN/END INPUT TEMP DATA FOR: <GROUP> ---
#   keep -> --- BEGIN/END HISTORICAL DATA FOR: <GROUP> ---
# The END fence repeats the identical BEGIN name (self-validating pair,
# per the prompt_sections.py dash-fence grammar).
CONTEXT_OUT_SUFFIXES = {
    CONTEXT_KEEP_DIR: ("keep", "HISTORICAL DATA"),
    CONTEXT_TEMP_DIR: ("tmp", "INPUT TEMP DATA"),
}


def parse_group(name, suffix):
    marker = f"_{suffix}_"
    if not name.startswith(f"{suffix}_") and marker in name:
        return name[: name.index(marker)]
    digits = re.search(r"\d+", name)
    return name[: digits.start()] if digits else name


def read_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def render_event(contents):
    """Prefix an urgent event with a one-line importance banner.

    The event text is otherwise passed through verbatim (never re-serialized);
    non-JSON / non-object / non-urgent contents are returned unchanged.
    """
    try:
        data = json.loads(contents)
    except ValueError:
        return contents
    if isinstance(data, dict):
        wake = data.get("wake")
        if isinstance(wake, str) and wake.strip().lower() == URGENT_WAKE:
            return f"{URGENT_MARKER}\n{contents}"
    return contents


EVENT_FILE_TAIL_RE = re.compile(r"event_([0-9a-f]{32})\.json\Z")


def _event_image_names(data):
    """Return the event's declared image entries as a de-duplicated list."""
    if not isinstance(data, dict):
        return []
    raw = data.get("images")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if item not in out:
            out.append(item)
    return out


def _load_event_image(name, hex_id, prefix, images_dir):
    """Validate one declared image and return (path, size, error).

    Enforced here (the producer is arbitrary code): the name must be exactly
    event_<this event's hex>_<n>.<ext> (so an event can only claim its own
    images), carry no path components, resolve inside images_dir, exist, and
    be <= IMAGE_MAX_FILE_BYTES.
    """
    if not isinstance(name, str):
        return None, 0, "invalid entry"
    m = IMAGE_RE.fullmatch(name)
    if not m:
        return None, 0, "name must be event_<id>_<n>.<png|jpg|jpeg|gif|webp>"
    if m.group(1) != hex_id:
        return None, 0, "image belongs to a different event"
    path = os.path.join(images_dir, prefix + name)
    root = os.path.realpath(images_dir)
    if os.path.dirname(os.path.realpath(path)) != root:
        return None, 0, "path outside agent directory"
    try:
        size = os.path.getsize(path)
    except OSError:
        return None, 0, "file not found"
    if size > IMAGE_MAX_FILE_BYTES:
        return None, size, f"file too large ({size / (1024 * 1024):.1f} MB, max {IMAGE_MAX_FILE_BYTES // (1024 * 1024)} MB)"
    return path, size, None


def _to_data_uri(path):
    ext = os.path.splitext(path)[1].lower()
    mime = IMAGE_MIME_BY_EXT.get(ext, "application/octet-stream")
    with open(path, "rb") as f:
        raw = f.read()
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def build_context_output(processed_dir, context_out_dir, channel_token):
    """Write the keep/temp context_out text files and collect event images.

    Returns {context_name: [data_uri, ...]} for the images that passed
    validation and fit INPUT_STREAM_MAX_IMAGE_BYTES (one raw-byte budget for
    ALL events in the turn, across keep and temp). The budget is filled in
    event priority order — urgent first, then newest first — independent of
    the display order; an image that does not fit is omitted but its event
    text is still delivered, with a note. Each list is ordered to match the
    "[image attached: ...]" markers in the corresponding text file.
    """
    from . import state

    os.makedirs(context_out_dir, exist_ok=True)
    images_dir = os.path.join(processed_dir, CONTEXT_IMAGES_DIR)

    # Pass 1: read every processed event.
    records = {}  # context_name -> {group: [rec]}
    all_recs = []
    for context_name, (suffix, title) in CONTEXT_OUT_SUFFIXES.items():
        context_dir = os.path.join(processed_dir, context_name)
        if not os.path.isdir(context_dir):
            continue
        groups = {}
        for name in os.listdir(context_dir):
            full = os.path.join(context_dir, name)
            if not os.path.isfile(full):
                continue
            contents = read_file(full)
            if contents is None:
                continue
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                mtime = 0
            try:
                data = json.loads(contents)
            except ValueError:
                data = None
            wake = data.get("wake") if isinstance(data, dict) else None
            tail = EVENT_FILE_TAIL_RE.search(name)
            rec = {
                "context": context_name,
                "mtime": mtime,
                "contents": contents,
                "urgent": isinstance(wake, str) and wake.strip().lower() == URGENT_WAKE,
                "hex": tail.group(1) if tail else None,
                "prefix": name[: tail.start()] if tail else "",
                "image_names": _event_image_names(data) if tail else [],
                "notes": {},   # image name -> marker line
                "uris": {},    # image name -> data URI (attached only)
                "order": [],   # declared image names, in order
            }
            groups.setdefault(parse_group(name, suffix), []).append(rec)
            all_recs.append(rec)
        records[context_name] = groups

    # Pass 2: allocate the image byte budget in priority order.
    images_out = {name: [] for name in CONTEXT_OUT_SUFFIXES}
    budget = state.INPUT_STREAM_MAX_IMAGE_BYTES
    used = 0
    for rec in sorted(all_recs, key=lambda r: (0 if r["urgent"] else 1, -r["mtime"])):
        for img in rec["image_names"]:
            label = img if isinstance(img, str) else repr(img)
            rec["order"].append(label)
            path, size, err = _load_event_image(img, rec["hex"], rec["prefix"], images_dir)
            if err:
                rec["notes"][label] = f"[image rejected: {label}: {err}]"
                print(f"⚠️ [input_streams] image rejected ({label}): {err}")
                continue
            if used + size > budget:
                rec["notes"][label] = f"[image omitted: {label}: per-turn image size budget reached]"
                print(f"⚠️ [input_streams] image omitted ({label}): per-turn image budget "
                      f"{budget:,} bytes would be exceeded")
                continue
            try:
                uri = _to_data_uri(path)
            except OSError as e:
                rec["notes"][label] = f"[image rejected: {label}: unreadable]"
                print(f"⚠️ [input_streams] image unreadable ({label}): {e}")
                continue
            used += size
            rec["uris"][label] = uri
            rec["notes"][label] = f"[image attached: {label}]"

    # Pass 3: render text. Hedge once at the top of each file, then one
    # labeled fenced block per input group (subdir).
    for context_name, (suffix, title) in CONTEXT_OUT_SUFFIXES.items():
        groups = records.get(context_name)
        if not groups:
            continue
        parts = [CONTEXT_OUT_HEADER, ""]
        file_count = 0
        ctx_images = []
        for group in sorted(groups):
            # Removed input title in each header as it was causing issues
            # fence = f"{title} FOR: {group.upper()}"
            fence = f"{title}"
            block = [f"--- BEGIN {fence} ---"]
            for rec in sorted(groups[group], key=lambda r: r["mtime"]):
                file_count += 1
                text = render_event(rec["contents"].rstrip("\n"))
                if rec["notes"]:
                    text += "\n" + "\n".join(rec["notes"][n] for n in rec["order"])
                    # Image order == marker order (display order), so the
                    # model can map markers to the attached images.
                    ctx_images.extend(rec["uris"][n] for n in rec["order"] if n in rec["uris"])
                block.append(text)
            block.append(f"--- END {fence} ---")
            parts.extend(block + [""])
        if file_count == 0:
            continue
        images_out[context_name] = ctx_images
        out_path = os.path.join(context_out_dir, f"{context_name}_{channel_token}_{RUN_ID}.txt")
        with open(out_path, "x", encoding="utf-8") as f:
            f.write("\n".join(parts))
        # print(f"context_out: wrote {context_out_dir}/{context_name}_{channel_token}_{RUN_ID}.txt ({len(groups)} groups, {file_count} files)")
    return images_out


def _enforce_total_bytes(context_out_dir, errors_dir, channel_token):
    """Size gate on the turn's two context output files.

    If the combined size of context_keep_*.txt + context_temp_*.txt exceeds
    state.INPUT_STREAM_MAX_TOTAL_BYTES, print a console error with the
    total and per-file sizes, move both files to the errors/ archive, and
    return True (violation — caller must no-op both chunks).
    """
    from . import state

    keep_path = os.path.join(context_out_dir, f"{CONTEXT_KEEP_DIR}_{channel_token}_{RUN_ID}.txt")
    temp_path = os.path.join(context_out_dir, f"{CONTEXT_TEMP_DIR}_{channel_token}_{RUN_ID}.txt")

    sizes = []
    for path in (keep_path, temp_path):
        try:
            sizes.append((path, os.path.getsize(path)))
        except OSError:
            sizes.append((path, None))

    present = [(p, s) for p, s in sizes if s is not None]
    total = sum(s for _, s in present)
    limit = state.INPUT_STREAM_MAX_TOTAL_BYTES
    if not present or total <= limit:
        return False

    detail = ", ".join(
        f"{os.path.basename(p)}={s:,} bytes" if s is not None else f"{os.path.basename(p)}=missing"
        for p, s in sizes
    )
    print(f"🚫 [input_streams] total context size violation: {total:,} bytes "
          f"exceeds INPUT_STREAM_MAX_TOTAL_BYTES ({limit:,} bytes) [{detail}]")

    os.makedirs(errors_dir, exist_ok=True)
    for path, _ in present:
        try:
            shutil.move(path, os.path.join(errors_dir, os.path.basename(path)))
        except OSError as e:
            print(f"🚫 [input_streams] could not move {os.path.basename(path)} "
                  f"to errors/: {e}")
    return True


# Serializes process_input_stream(): the whole body — through the final
# context_out file reads — runs under this lock, so only one call may
# execute at a time on the bot's event loop and one channel's
# reset_dir() can never wipe another call's not-yet-read output files.
# Per-process only — the standalone CLI run is a separate process.
_PROCESS_LOCK = asyncio.Lock()


async def process_input_stream(companion_name, channel_name, default_input_channel=None):
    """Per-turn entry point for the prompt paths (main.py / idle.py).

    Coroutine: the entire body (through the final file reads) runs under
    a module-level asyncio.Lock, so only one call may execute at a time
    per process. Callers must await it; the standalone main() wraps it
    in asyncio.run().

    Does everything the standalone main() did — reset the per-companion
    output dirs, scan input/<companion>/ subdirs for event files, promote
    the channel-eligible recent ones into the keep/temp context dirs,
    and build the two context_out files — then enforces the combined
    byte-size cap.

    Args:
        companion_name: the calling channel's active companion ("default"
            for the base companion). Overridden by the module-level
            COMPANION_NAME global when that is set (non-None).
        channel_name: the calling channel's name (guild:::channel or
            dm:::user). An event file is processed only when its
            "channel" tag is missing/empty, matches this channel, or is
            "<default>" and this channel is the default input channel.
            Overridden by TARGET_CHANNEL when that is set (non-None).
            Also sanitized into the filename token naming this call's
            two context_out files (guild:::channel -> guild-channel).
        default_input_channel: the companion's default input channel
            (the _global default_input_channel channel setting), or
            None. Destination for "<default>"-tagged events. Overridden
            by DEFAULT_INPUT_CHANNEL when that is set (non-None).

    Returns:
        (keep_text, temp_text, keep_images, temp_images): the contents of
        context_keep_<channel>_<RUN_ID>.txt and
        context_temp_<channel>_<RUN_ID>.txt ("<channel>" = sanitized
        channel key, e.g. guild:::channel -> guild-channel), plus the
        validated event images for each as lists of base64 data URIs
        (bounded by INPUT_STREAM_MAX_IMAGE_BYTES across both lists).
        ("", "", [], []) when nothing was produced, the input dir is
        missing, or the combined text size violated the cap — in which
        case the text files have been moved to errors/ and the caller
        should continue with all chunks no-op'd). Images are
        NEVER persisted: keep_images/temp_images are ephemeral payload
        content only (keep text is saved by the caller; the pixels are not).
    """
    async with _PROCESS_LOCK:
        if COMPANION_NAME is not None:
            companion_name = COMPANION_NAME
        if TARGET_CHANNEL is not None:
            channel_name = TARGET_CHANNEL
        if DEFAULT_INPUT_CHANNEL is not None:
            default_input_channel = DEFAULT_INPUT_CHANNEL

        channel_token = _channel_token(channel_name)

        input_dir = os.path.join(INPUT_ROOT, companion_name)
        if not os.path.isdir(input_dir):
            return "", "", [], []

        processed_dir, skipped_dir, context_out_dir, errors_dir = _dirs_for(companion_name)
        reset_dir(processed_dir)
        reset_dir(skipped_dir)
        reset_dir(context_out_dir)
        # errors/ is deliberately NOT reset — quarantined/oversized payloads are
        # preserved there for inspection. Ensure it exists so quarantine moves
        # (and _enforce_total_bytes) can always land in it.
        os.makedirs(errors_dir, exist_ok=True)

        subdirs = find_registry_subdirs(input_dir)
        for subdir in subdirs:
            process_subdir(subdir, channel_name, default_input_channel,
                           processed_dir, skipped_dir, errors_dir)

        images_out = build_context_output(processed_dir, context_out_dir, channel_token)

        if _enforce_total_bytes(context_out_dir, errors_dir, channel_token):
            # Text violation: drop the images too (they live under
            # processed_dir and are wiped on the next call; never moved to
            # errors/, which is never cleaned).
            return "", "", [], []

        keep_text = read_file(os.path.join(context_out_dir, f"{CONTEXT_KEEP_DIR}_{channel_token}_{RUN_ID}.txt")) or ""
        temp_text = read_file(os.path.join(context_out_dir, f"{CONTEXT_TEMP_DIR}_{channel_token}_{RUN_ID}.txt")) or ""
        return (keep_text, temp_text,
                images_out.get(CONTEXT_KEEP_DIR, []) if keep_text else [],
                images_out.get(CONTEXT_TEMP_DIR, []) if temp_text else [])


# ============================================
# URGENT INPUT TICK
# Every URGENT_SCAN_SECONDS: find events with "wake": "urgent", resolve each
# one's channel (and "<default>" via !defaultInputChannel, else
# !defaultChannel), and prompt the companion there with URGENT_PROMPT via
# idle._run_idle_prompt — which itself calls process_input_stream for that
# companion + channel, consuming the eligible events.
# ============================================
_urgent_fired = {}      # (companion, subdir, filename) -> mtime already prompted for
_urgent_alerted = set()  # console-alert keys already printed (deduped)
_urgent_cycle_alerts = set()
_urgent_retry_after = {}  # (companion, channel) -> epoch seconds


def _urgent_alert(key, message):
    """Print a console alert once per condition; cleared when it stops recurring."""
    _urgent_cycle_alerts.add(key)
    if key not in _urgent_alerted:
        _urgent_alerted.add(key)
        print(message)


def scan_urgent(companion_name):
    """Scan input/<companion>/ for urgent events.

    Returns (by_channel, empty_channel):
      by_channel:    {normalized channel tag: [(subdir_label, filename, mtime)]}
      empty_channel: {subdir_label: [filename]}  (urgent events with channel "")
    Unparseable files are ignored here (process_subdir handles quarantine).
    """
    by_channel, empty_channel = {}, {}
    input_dir = os.path.join(INPUT_ROOT, companion_name)
    if not os.path.isdir(input_dir):
        return by_channel, empty_channel
    for subdir in find_registry_subdirs(input_dir):
        label = os.path.basename(subdir)
        for name, mtime in get_event_files(subdir):
            channel, wake = get_event_meta(subdir, name, mtime)
            if channel == UNPARSEABLE_CHANNEL or wake != URGENT_WAKE:
                continue
            tag = _norm_channel(channel)
            if not tag:
                empty_channel.setdefault(label, []).append(name)
            else:
                by_channel.setdefault(tag, []).append((label, name, mtime))
    return by_channel, empty_channel


# ============================================
# BACKLOG PRUNER
# Runs from the urgent tick (every URGENT_SCAN_SECONDS) for each companion.
# Agents can produce events faster than turns consume them; when an agent
# dir holds more than PRUNE_MULTIPLIER x its max_recent_entries events, the
# OLDEST are deleted down to exactly that many (one pool: channel tags are
# not considered). Urgent events are never pruned. Runs under _PROCESS_LOCK
# so it can never overlap a harvest (process_input_stream) — this is the
# only deleter of unconsumed events/images.
# ============================================
PRUNE_MULTIPLIER = 5


def _prune_subdir(subdir):
    try:
        with open(os.path.join(subdir, REGISTRY_FILE), encoding="utf-8") as f:
            max_recent = int(json.load(f)["max_recent_entries"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    if max_recent < 1:
        return 0
    limit = max_recent * PRUNE_MULTIPLIER
    files = get_event_files(subdir)
    if len(files) <= limit:
        return 0
    # Oldest first. Urgent events are exempt (and still count toward the
    # total, so non-urgent ones are trimmed to make room).
    files.sort(key=lambda item: item[1])
    excess = len(files) - limit
    deleted = 0
    for name, mtime in files:
        if deleted >= excess:
            break
        if get_event_meta(subdir, name, mtime)[1] == URGENT_WAKE:
            continue
        hex_id = name[6:38]
        try:
            os.unlink(os.path.join(subdir, name))  # event first, then images
        except OSError:
            continue  # gone or locked: retry on a later pass
        deleted += 1
        try:
            for other in os.listdir(subdir):
                m = IMAGE_RE.fullmatch(other)
                if m and m.group(1) == hex_id:
                    try:
                        os.unlink(os.path.join(subdir, other))
                    except OSError:
                        pass  # orphan sweep removes it later
        except OSError:
            pass
    return deleted


def _prune_companion(companion):
    input_dir = os.path.join(INPUT_ROOT, companion)
    if not os.path.isdir(input_dir):
        return []
    results = []
    for subdir in find_registry_subdirs(input_dir):
        n = _prune_subdir(subdir)
        if n:
            results.append((os.path.basename(subdir), n))
    return results


async def prune_input_backlog(companion):
    async with _PROCESS_LOCK:
        results = await asyncio.to_thread(_prune_companion, companion)
    for label, n in results:
        print(f"🧹 [input_streams] pruned {n} old event(s) from input/{companion}/{label}")


async def _urgent_scan_companion(companion, idle, state):
    from .database import get_db, get_channel_setting, get_channel_companion

    try:
        await prune_input_backlog(companion)
    except Exception as e:
        print(f"⚠️ [input_streams] backlog prune failed for '{companion}': {e}")

    by_channel, empty_channel = await asyncio.to_thread(scan_urgent, companion)

    for label, names in sorted(empty_channel.items()):
        _urgent_alert(
            ("empty", companion, label, tuple(sorted(names))),
            f"⚠️ [input_streams] input/{companion}/{label}: {len(names)} urgent "
            f"event(s) have an empty channel — urgent events cannot have empty "
            f"channels (set \"channel\" to \"{DEFAULT_CHANNEL_TAG}\" or a channel key)")

    # Drop fired-markers for files that no longer exist as urgent events.
    live = {(companion, label, name, mtime)
            for items in by_channel.values() for label, name, mtime in items}
    for key in [k for k, m in _urgent_fired.items()
                if k[0] == companion and (k[0], k[1], k[2], m) not in live]:
        del _urgent_fired[key]

    if not by_channel:
        return

    db = get_db(companion)
    default_input = get_channel_setting(db, "_global", "default_input_channel")
    default_chan = get_channel_setting(db, "_global", "default_channel")

    # target channel key -> {"override": <default-resolved target or None>, "files": [...]}
    targets = {}
    default_tag = _norm_channel(DEFAULT_CHANNEL_TAG)
    for tag, items in by_channel.items():
        pending = [it for it in items
                   if _urgent_fired.get((companion, it[0], it[1])) != it[2]]
        if not pending:
            continue
        is_default = (tag == default_tag)
        if is_default:
            target = _norm_channel(default_input) or _norm_channel(default_chan)
            if not target:
                _urgent_alert(
                    ("nodefault", companion),
                    f"🚨 [input_streams] {companion}: {len(pending)} urgent event(s) "
                    f"tagged {DEFAULT_CHANNEL_TAG} but neither !defaultInputChannel "
                    f"nor !defaultChannel is set — not processing")
                continue
        else:
            target = tag
            if ":::" not in target:
                hint = (f" — did you mean \"{DEFAULT_CHANNEL_TAG}\"?"
                        if target == "default" else "")
                _urgent_alert(
                    ("badchan", companion, target),
                    f"🚨 [input_streams] {companion}: urgent event(s) have invalid "
                    f"channel '{target}' (expected guild:::channel or "
                    f"{DEFAULT_CHANNEL_TAG}){hint} — not processing")
                continue
        slot = targets.setdefault(target, {"override": None, "files": []})
        if is_default:
            slot["override"] = target
        slot["files"].extend(pending)

    for target, slot in targets.items():
        owner = get_channel_companion(target)
        if owner != companion:
            _urgent_alert(
                ("owner", companion, target),
                f"🚨 [input_streams] {companion}: urgent event(s) target '{target}', "
                f"which is owned by '{owner}' — not processing")
            continue
        if get_channel_setting(db, target, "inputs_enabled", "1") == "0":
            _urgent_alert(
                ("noinputs", companion, target),
                f"🚨 [input_streams] {companion}: urgent event(s) for '{target}' but "
                f"inputs are disabled there (!noInputs) — not processing")
            continue
        if time.time() < _urgent_retry_after.get((companion, target), 0):
            continue
        if target in state.ON_MESSAGE_IN_FLIGHT or state.LIVE_VOICE_SESSION is not None:
            continue  # busy: retry next tick (a live turn will harvest them anyway)

        names = ", ".join(sorted({f"{l}/{n}" for l, n, _ in slot["files"]}))
        print(f"🚨 [input_streams] urgent input for '{companion}' in '{target}' "
              f"({len(slot['files'])} event(s): {names}) — prompting")
        try:
            result = await idle._run_idle_prompt(
                target, URGENT_PROMPT, URGENT_LOG_LABEL,
                companion_name=companion, save_prompt=True,
                default_input_channel_override=slot["override"])
        except Exception as e:
            result = None
            reason = f"{type(e).__name__}: {e}"
        else:
            reason = getattr(result, "reason", "") or "unknown error"
        if result is None or getattr(result, "ok", True) is False:
            _urgent_retry_after[(companion, target)] = time.time() + URGENT_RETRY_SECONDS
            print(f"⚠️ [input_streams] urgent prompt for '{companion}' in '{target}' "
                  f"failed: {reason} — retrying in {URGENT_RETRY_SECONDS}s")
            continue
        _urgent_retry_after.pop((companion, target), None)
        for label, name, mtime in slot["files"]:
            _urgent_fired[(companion, label, name)] = mtime


@tasks.loop(seconds=URGENT_SCAN_SECONDS)
async def urgent_input_tick_task():
    import traceback
    from . import idle, state
    _urgent_cycle_alerts.clear()
    try:
        for companion in idle.discover_companions():
            try:
                await _urgent_scan_companion(companion, idle, state)
            except Exception as e:
                print(f"⚠️ urgent_input_tick failed for '{companion}': {e}")
                traceback.print_exc()
    except Exception as e:
        print(f"⚠️ urgent_input_tick failed: {e}")
        traceback.print_exc()
    # Forget alerts whose condition did not recur this cycle, so they can fire again.
    _urgent_alerted.intersection_update(_urgent_cycle_alerts)


@urgent_input_tick_task.before_loop
async def _urgent_before_loop():
    # Wait until idle.init() has provided the Discord client (set in on_ready)
    # so _run_idle_prompt can resolve channels.
    from . import idle
    while idle._client is None:
        await asyncio.sleep(1)


def main(argv):
    companion = argv[1] if len(argv) > 1 else "default"
    channel = argv[2] if len(argv) > 2 else ""
    default_input_channel = argv[3] if len(argv) > 3 else None
    start = time.perf_counter()
    if not os.path.isdir(os.path.join(INPUT_ROOT, companion)):
        sys.exit(f"error: input directory not found: {os.path.join(INPUT_ROOT, companion)}")

    keep_text, temp_text, keep_images, temp_images = asyncio.run(
        process_input_stream(companion, channel, default_input_channel))
    elapsed = time.perf_counter() - start
    print(f"input companion: {companion}  channel: {channel or '(none)'}")
    print(f"default input channel: {default_input_channel or '(none)'}")
    print(f"keep_text: {len(keep_text):,} bytes  temp_text: {len(temp_text):,} bytes")
    print(f"keep_images: {len(keep_images)} ({sum(len(u) for u in keep_images):,} data-URI chars)  "
          f"temp_images: {len(temp_images)} ({sum(len(u) for u in temp_images):,} data-URI chars)")
    print(f"elapsed time: {elapsed:.6f} seconds")


if __name__ == "__main__":
    main(sys.argv)
