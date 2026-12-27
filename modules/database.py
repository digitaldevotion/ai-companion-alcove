# ============================================
# Alcove — database.py
# SQLite persistence layer
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from .utils import estimate_tokens, local_now, db_timestamp_to_bot_local, format_clock_stamp


# Registry to track which channel is mapped to which companion
_registry_db = None


def get_registry_db():
    global _registry_db
    if _registry_db is not None:
        return _registry_db
    Path("databases").mkdir(exist_ok=True)
    # check_same_thread=False: this connection is created in the main thread
    # but the boot vector-init daemon thread (and asyncio.to_thread callers)
    # also read from it via get_channel_companion. SQLite's C library is
    # thread-safe in serialized mode; the flag just removes Python's
    # thread-affinity guard. timeout=5.0 sets a busy timeout so concurrent
    # access waits instead of raising SQLITE_BUSY.
    _registry_db = sqlite3.connect("databases/registry.db", check_same_thread=False, timeout=5.0)
    try:
        _registry_db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    _registry_db.execute("""
        CREATE TABLE IF NOT EXISTS channel_registry (
            channel TEXT PRIMARY KEY,
            companion TEXT NOT NULL
        )
    """)
    _registry_db.execute("""
        CREATE TABLE IF NOT EXISTS registry_channel_settings (
            channel TEXT NOT NULL,
            param   TEXT NOT NULL,
            value   TEXT,
            PRIMARY KEY (channel, param)
        )
    """)
    _registry_db.execute("""
        CREATE TABLE IF NOT EXISTS registry_global_vars (
            param     TEXT PRIMARY KEY,
            value     TEXT,
            timestamp TEXT
        )
    """)
    _registry_db.commit()
    return _registry_db


def companion_datafiles_dir(name):
    """Resolve a companion's companion_datafiles directory (or None)."""
    base = Path(__file__).parent.parent / "companion_datafiles"
    d = base / name
    return d if d.is_dir() and d.name.lower() != "secondaries" else None


def companion_exists(name):
    """True if the companion exists in companion_datafiles (ignoring secondaries)."""
    if not name:
        return False
    name = name.strip().lower()
    if name == "default":
        return True
    return companion_datafiles_dir(name) is not None


def get_channel_companion(channel_name):
    try:
        conn = get_registry_db()
        cursor = conn.cursor()
        cursor.execute("SELECT companion FROM channel_registry WHERE channel = ?", (channel_name,))
        row = cursor.fetchone()
        companion = row[0] if row else "default"
        # Stale registry entry (companion no longer in companion_datafiles):
        # fall back to default rather than activating a dead name.
        return companion if companion_exists(companion) else "default"
    except Exception as e:
        print(f"⚠️ Error reading companion registry: {e}")
        return "default"


def set_channel_companion(channel_name, companion_name):
    try:
        conn = get_registry_db()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO channel_registry (channel, companion)
            VALUES (?, ?)
            ON CONFLICT(channel) DO UPDATE SET companion = excluded.companion
        """, (channel_name, companion_name))
        conn.commit()
    except Exception as e:
        print(f"⚠️ Error updating companion registry: {e}")


# Cached connections: companion_name -> sqlite3.Connection
_db_connections = {}

# Tables a live companion DB is expected to have. _is_stub_db requires ALL of
# them to be missing or empty before judging the file a disposable stub —
# judging by `messages` alone destroyed anchors/settings/crontab when history
# had been cleared (e.g. via !clear) while a legacy file existed alongside.
_COMPANION_TABLES = ("messages", "anchored_memories", "channel_settings",
                     "global_vars", "crontab")


_SQLITE_SIDECARS = ("-wal", "-shm")


def _is_stub_db(path):
    # Return True only if *path* is PROVABLY a disposable stub: a 0-byte file,
    # or a readable SQLite database in which every known table is absent or
    # has zero rows. Used to detect a prior failed migration that left an empty
    # DB at the canonical path alongside a legacy file.
    #
    # Anything we cannot positively verify is treated as NOT a stub — a locked
    # database (another connection/process holds it), an unreadable file, a
    # corrupt or non-SQLite file, a permissions problem. The caller deletes
    # (quarantines) a stub, so a wrong "True" destroys real history, whereas a
    # wrong "False" merely skips an automatic migration and prints a warning
    # asking the user to resolve it by hand. Any real data in ANY table also
    # means "not a stub".
    try:
        if path.stat().st_size == 0:
            return True
    except OSError:
        return False
    conn = None
    try:
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing_tables = {row[0] for row in cursor.fetchall()}
        for table in _COMPANION_TABLES:
            if table not in existing_tables:
                continue  # absent table contributes "empty"
            cursor.execute(f"SELECT COUNT(*) FROM {table}")
            if cursor.fetchone()[0] > 0:
                return False
        return True
    except sqlite3.Error:
        # Locked ("database is locked"), unable to open, corrupt, not a
        # database... we cannot prove it is empty, so do not call it a stub.
        return False
    finally:
        if conn is not None:
            conn.close()


def _quarantine_db_files(db_path):
    # Move a database file AND its -wal/-shm sidecars aside (never delete),
    # renaming each to "<name>.stub-<timestamp>". Unlinking only the main file
    # would leave an orphaned WAL next to the path, which SQLite would later try
    # to replay into a brand-new database at that location.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for suffix in ("",) + _SQLITE_SIDECARS:
        src = Path(str(db_path) + suffix)
        if src.exists():
            try:
                os.rename(src, Path(str(src) + f".stub-{stamp}"))
            except OSError as e:
                print(f"⚠️ Could not move stub database file {src}: {e}")
                return False
    return True


def _migrate_legacy_db(old_db_path, db_path):
    # Move the legacy companion_data.db into the default companion directory.
    # Tries os.rename first, falls back to copy+unlink for cross-filesystem
    # moves. Returns True on success, False on failure (legacy file is left
    # in place so the caller can fall back to opening it directly).
    #
    # SQLite WAL mode keeps recent commits in "<db>-wal" until a checkpoint.
    # Moving only the main file would leave those commits behind (lost, and the
    # orphaned WAL could later be replayed into an unrelated database). So we
    # (1) force a checkpoint to fold the WAL into the main file, then (2) move
    # the main file together with any sidecar that still exists.
    print("🚚 Moving legacy SQLite history database into default compartment folder...")
    db_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        _c = sqlite3.connect(str(old_db_path), timeout=5.0)
        try:
            _c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            _c.close()
    except sqlite3.Error as e:
        print(f"⚠️ Could not checkpoint legacy database before migrating ({e}); "
              f"moving its WAL/SHM files along with it")

    pairs = [(Path(old_db_path), Path(db_path))]
    for suffix in _SQLITE_SIDECARS:
        sc = Path(str(old_db_path) + suffix)
        if sc.exists():
            pairs.append((sc, Path(str(db_path) + suffix)))

    moved = []
    try:
        for src, dst in pairs:
            os.rename(src, dst)
            moved.append((src, dst))
        print("✅ Database migration completed successfully.")
        return True
    except OSError:
        for src, dst in reversed(moved):          # undo a partial rename
            try:
                os.rename(dst, src)
            except OSError:
                pass

    copied = []
    try:
        for src, dst in pairs:
            shutil.copy2(src, dst)
            copied.append(dst)
        for src, _dst in pairs:
            os.unlink(src)
        print("✅ Database migration completed (via copy).")
        return True
    except Exception as e:
        for dst in copied:                        # remove partial copies; originals intact
            try:
                os.unlink(dst)
            except OSError:
                pass
        print(f"❌ Database file migration failed: {e}")
        print(f"   Legacy file remains at: {old_db_path}")
        return False


def init_database(companion_name="default"):
    if companion_name:
        companion_name = companion_name.strip().lower()
    else:
        companion_name = "default"
    databases_dir = Path("databases")
    databases_dir.mkdir(exist_ok=True)

    companion_dir = databases_dir / companion_name
    companion_dir.mkdir(parents=True, exist_ok=True)

    # Also make sure the companion's lowercase directory exists under input/ —
    # but only for companions that actually exist in companion_datafiles
    # (ignoring the secondaries folder). This runs lazily via get_db() for every
    # companion the first time it is activated — covering startup (default),
    # !switchCompanion, and internal switchover when a channel is messaged that
    # maps to a different companion.
    Path("input").mkdir(exist_ok=True)
    if companion_exists(companion_name):
        (Path("input") / companion_name).mkdir(parents=True, exist_ok=True)

    db_path = companion_dir / "companion_data.db"

    # --- Seamless Migration ---
    # If a legacy databases/companion_data.db exists, move it into
    # databases/default/companion_data.db. Handles three scenarios:
    #   1. Fresh migration (db_path doesn't exist yet)
    #   2. Retry after prior failed migration (db_path is an empty stub)
    #   3. Both exist with real data (warn, don't touch either)
    open_path = db_path
    if companion_name == "default":
        old_db_path = databases_dir / "companion_data.db"
        if old_db_path.exists():
            if not db_path.exists() or _is_stub_db(db_path):
                if db_path.exists():
                    # Quarantine (rename) rather than delete, sidecars included.
                    if not _quarantine_db_files(db_path):
                        print(f"⚠️ Could not set aside stub database at {db_path}; "
                              f"legacy file at {old_db_path} was NOT migrated.")
                        open_path = db_path
                        old_db_path = None
                if old_db_path is not None and not _migrate_legacy_db(old_db_path, db_path):
                    open_path = old_db_path
            else:
                print(f"⚠️ Legacy database found at {old_db_path}")
                print(f"   alongside existing {db_path} (which has data).")
                print(f"   The legacy file was NOT migrated. If your history is missing,")
                print(f"   stop the bot and move the legacy file into place manually.")

    db = sqlite3.connect(str(open_path), check_same_thread=False, timeout=5.0)
    # WAL lets readers and writers proceed concurrently instead of blocking on
    # the busy timeout when cron/idle/background threads touch the same DB as
    # the event loop. Idempotent; journal_mode persists per database file.
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError as _wal_err:
        print(f"⚠️ Could not enable WAL mode on {open_path}: {_wal_err}")
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            channel TEXT NOT NULL,
            role TEXT NOT NULL,
            name TEXT,
            content TEXT NOT NULL
        )
    """)
    # id is the rowid, so this index also orders each channel's messages by id.
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS anchored_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT 'global',
            content TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS channel_settings (
            channel TEXT NOT NULL,
            param TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (channel, param)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS global_vars (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            param TEXT NOT NULL UNIQUE,
            value TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS crontab (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type  TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'active',
            "when"      TEXT NOT NULL,
            prompt      TEXT NOT NULL,
            channel     TEXT NOT NULL,
            last_fired  TEXT,
            created_at  TEXT NOT NULL,
            fail_count  INTEGER NOT NULL DEFAULT 0
        )
    """)
    # Migration: add fail_count column to existing crontab tables.
    cursor.execute("PRAGMA table_info(crontab)")
    existing_cols = {row[1] for row in cursor.fetchall()}
    if "fail_count" not in existing_cols:
        cursor.execute("ALTER TABLE crontab ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0")
        print("📦 Migrated crontab table: added fail_count column")
    db.commit()
    return db


def get_db(companion_name="default"):
    """
    Returns the sqlite connection context for a specific companion.
    Normalizes connections dynamically on-the-fly.
    """
    if not companion_name:
        companion_name = "default"

    # Normalize name
    normalized = companion_name.strip().lower()
    if normalized not in _db_connections:
        _db_connections[normalized] = init_database(companion_name)
    return _db_connections[normalized]


# Throttle state for touch_channel: (id(conn), channel) -> last-write time
# (time.monotonic). The staleness granularity that matters is days, so one
# write per TOUCH_THROTTLE_SECONDS per channel is plenty and keeps the
# heartbeat off the hot path for busy channels.
_touch_throttle = {}
TOUCH_THROTTLE_SECONDS = 15 * 60

LAST_TOUCHED_PARAM = "last_touched"


def touch_channel(db, channel):
    # Record recent activity for a channel key so prune_orphan_channels can
    # distinguish "quiet" from "dead" — commands (!help etc.) are never saved
    # to history, so without this a command-only channel looks maximally
    # stale. Throttled in-process; never raises so it is safe on hot paths
    # (on_message, save_message). Timestamp convention matches save_message:
    # naive host-local ISO, which is what the prune cutoff compares against.
    try:
        now_mono = time.monotonic()
        throttle_key = (id(db), channel)
        last = _touch_throttle.get(throttle_key)
        if last is not None and (now_mono - last) < TOUCH_THROTTLE_SECONDS:
            return False
        cursor = db.cursor()
        cursor.execute(
            "INSERT INTO channel_settings (channel, param, value) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(channel, param) DO UPDATE SET value = excluded.value",
            (channel, LAST_TOUCHED_PARAM, datetime.now().isoformat()),
        )
        db.commit()
        _touch_throttle[throttle_key] = now_mono
        return True
    except Exception as e:
        print(f"⚠️ touch_channel failed for {channel}: {e}")
        return False


def save_message(db, channel, role, content, name=None):
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO messages (timestamp, channel, role, name, content) "
        "VALUES (?, ?, ?, ?, ?)",
        (datetime.now().isoformat(), channel, role, name, content)
    )
    db.commit()
    # A persisted message IS activity: piggyback the prune heartbeat here so
    # every save path (text turns, live-voice transcripts, system markers)
    # keeps its channel alive without each caller having to remember to.
    touch_channel(db, channel)
    # Return the new row's id so callers can scope subsequent history reads
    # to messages that existed *before* this one (see get_recent_messages'
    # before_id param). This prevents the just-saved turn from appearing
    # twice in an LLM payload that also appends it explicitly.
    return cursor.lastrowid


_BAKED_STAMP_RE = re.compile(r"^\d{1,2}:\d{2} [AP]M [A-Za-z]+ [A-Za-z]+ \d{1,2}, \d{4}:")


def get_max_message_id(db, channel):
    """Id of the newest row saved for the channel (None if there are none)."""
    row = db.execute("SELECT MAX(id) FROM messages WHERE channel = ?", (channel,)).fetchone()
    return row[0] if row else None


def _strip_baked_prefix(content, name):
    """Remove a legacy '<time> <day> <date>:<name>: ' prefix baked into the
    content of social-mode context-only rows (main.py saved them that way
    before the loader rendered speaker labels itself). The row's own
    timestamp column carries the time, and the loader adds the name label, so
    leaving the prefix in would double both. Only strips when the prefix is
    followed by the row's own speaker label, so ordinary messages that merely
    start with a time are untouched."""
    if not name or not content:
        return content
    m = _BAKED_STAMP_RE.match(content)
    if not m:
        return content
    rest = content[m.end():]
    label = f"{name}: "
    if rest.startswith(label):
        return rest[len(label):]
    return content


def _history_gap_minutes():
    try:
        import config as _config
        return float(getattr(_config, "HISTORY_GAP_MARKER_MINUTES", 30))
    except Exception:
        return 30.0


def get_recent_messages(db, channel, before_id=None, *, token_budget=None, channel_key=None,
                        after_id=None, exclude_ids=()):
    """Return chronological history strictly before before_id (or through the latest row).

    With a budget, read newest first and keep the contiguous suffix that fits.
    Without a budget, return the full history without estimating its size.

    Row rendering:
      - user rows:   "<name>: <content>" (legacy baked-in time/name prefixes
                     from social-mode context rows are stripped first).
      - system rows: role "system" (platform notices such as the voice
                     "[Your previous response was interrupted…]" markers are
                     NOT the companion's speech and must not be replayed as
                     assistant turns). provider.py demotes mid-conversation
                     system messages to labeled user turns when sending.
      - anything else: assistant.

    Time awareness: the live turn carries the only per-message timestamp. To
    keep the model oriented without paying ~15 tokens on every row, a user
    row that follows a quiet gap of config.HISTORY_GAP_MARKER_MINUTES or more
    (0 disables), and the oldest user row in the loaded window, get a
    "[<time>]" line from the row's own timestamp column.
    """
    query = "SELECT role, name, content, timestamp FROM messages WHERE channel = ?"
    params = [channel]
    if before_id is not None:
        query += " AND id < ?"
        params.append(before_id)
    if after_id is not None:
        query += " AND id > ?"
        params.append(after_id)
    for _xid in exclude_ids:
        if _xid is not None:
            query += " AND id != ?"
            params.append(_xid)
    query += " ORDER BY id DESC" if token_budget is not None else " ORDER BY id"
    cursor = db.execute(query, params)
    messages = []
    stamps = []  # parallel to messages: raw row timestamp strings
    try:
        for role, name, content, ts in cursor:
            if role == "user":
                body = _strip_baked_prefix(content, name)
                message = {"role": "user", "content": f"{name}: {body}"}
            elif role == "system":
                message = {"role": "system", "content": f"{content}"}
            else:
                message = {"role": "assistant", "content": f"{content}"}
            if token_budget is not None:
                cost = estimate_tokens(message["content"], channel_key=channel_key)
                if cost > token_budget:
                    break
                token_budget -= cost
            messages.append(message)
            stamps.append(ts)
    finally:
        cursor.close()
    if token_budget is not None:
        messages.reverse()
        stamps.reverse()
    _add_gap_markers(messages, stamps)
    return messages


def _add_gap_markers(messages, stamps):
    gap_minutes = _history_gap_minutes()
    if gap_minutes <= 0 or not messages:
        return
    prev_dt = None
    for i, (message, ts) in enumerate(zip(messages, stamps)):
        try:
            cur_dt = datetime.fromisoformat(ts)
        except (TypeError, ValueError):
            prev_dt = None
            continue
        gap_before = (prev_dt is None
                      or (cur_dt - prev_dt).total_seconds() >= gap_minutes * 60)
        prev_dt = cur_dt
        if message["role"] != "user" or not gap_before:
            continue
        # Skip rows where the time itself is the content-less platform noise
        # (tool results / input streams are user rows named "system").
        if message["content"].startswith("system: "):
            continue
        local_dt = db_timestamp_to_bot_local(ts)
        if local_dt is None:
            continue
        message["content"] = f"[{format_clock_stamp(local_dt)}]\n{message['content']}"


def get_registry_channel_setting(channel, param, default=None):
    # Cross-companion per-channel setting stored in registry.db.
    conn = get_registry_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT value FROM registry_channel_settings WHERE channel = ? AND param = ?",
        (channel, param)
    )
    row = cursor.fetchone()
    return row[0] if row else default


def set_registry_channel_setting(channel, param, value):
    conn = get_registry_db()
    conn.execute(
        "INSERT INTO registry_channel_settings (channel, param, value) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(channel, param) DO UPDATE SET value = excluded.value",
        (channel, param, value)
    )
    conn.commit()


def clear_registry_channel_setting(channel, param):
    conn = get_registry_db()
    conn.execute(
        "DELETE FROM registry_channel_settings WHERE channel = ? AND param = ?",
        (channel, param)
    )
    conn.commit()
    return conn.total_changes > 0


def get_registry_global_var(param):
    conn = get_registry_db()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM registry_global_vars WHERE param = ?", (param,))
    row = cursor.fetchone()
    return row[0] if row else None


def set_registry_global_var(param, value):
    conn = get_registry_db()
    conn.execute(
        "INSERT INTO registry_global_vars (timestamp, param, value) VALUES (?, ?, ?) "
        "ON CONFLICT(param) DO UPDATE SET "
        "value = excluded.value, timestamp = excluded.timestamp",
        (datetime.now().isoformat(), param, value)
    )
    conn.commit()


def delete_registry_global_var(param):
    conn = get_registry_db()
    conn.execute("DELETE FROM registry_global_vars WHERE param = ?", (param,))
    conn.commit()
    return conn.total_changes > 0


# --- social_mode (cross-companion; stored in registry.db) ---

def is_social_mode(channel_name):
    return get_registry_channel_setting(channel_name, "social_mode", "0") == "1"


def set_social_mode(channel_name):
    set_registry_channel_setting(channel_name, "social_mode", "1")


def clear_social_mode(channel_name):
    clear_registry_channel_setting(channel_name, "social_mode")


# --- auto mode (per channel, registry.db; hidden command — NOT in !help) ---
# Social-mode only: re-rolls a flat chance to answer another bot's message
# every few seconds (see idle.auto_mode_tick_task). "auto_mode_delay" is the
# optional centre of the re-roll delay in seconds (+/- AUTO_DELAY_JITTER).

def is_auto_mode(channel_name):
    return get_registry_channel_setting(channel_name, "auto_mode", "0") == "1"


def get_auto_mode_delay(channel_name):
    """The channel's custom re-roll delay in seconds, or None for the default."""
    raw = get_registry_channel_setting(channel_name, "auto_mode_delay", None)
    try:
        return float(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def set_auto_mode(channel_name, delay=None):
    set_registry_channel_setting(channel_name, "auto_mode", "1")
    if delay is None:
        clear_registry_channel_setting(channel_name, "auto_mode_delay")
    else:
        set_registry_channel_setting(channel_name, "auto_mode_delay", str(delay))


def clear_auto_mode(channel_name):
    clear_registry_channel_setting(channel_name, "auto_mode")
    clear_registry_channel_setting(channel_name, "auto_mode_delay")


def delete_recent_context_row(db, channel, name, content, scan=15):
    """Delete the newest of the last `scan` rows that is this exact user row.

    Used when a message that was saved as plain context is about to be
    answered after all: the normal path saves it again (marked, and in its
    right place), so the earlier copy must go. Returns True if one was deleted.
    """
    rows = db.execute(
        "SELECT id, role, name, content FROM messages WHERE channel = ? ORDER BY id DESC LIMIT ?",
        (channel, scan)).fetchall()
    for row_id, role, row_name, row_content in rows:
        if role == "user" and row_name == name and row_content == content:
            db.execute("DELETE FROM messages WHERE id = ?", (row_id,))
            db.commit()
            return True
    return False


def get_social_mode_focus(guild_name):
    return get_registry_global_var(f"social_mode_focus::{guild_name}")


def set_social_mode_focus(guild_name, channel_name):
    set_registry_global_var(f"social_mode_focus::{guild_name}", channel_name)


def clear_social_mode_focus(guild_name):
    delete_registry_global_var(f"social_mode_focus::{guild_name}")


# --- autonomy pause (cross-companion; stored in registry.db) ---
# Global !pause / !resume flag (hidden commands — deliberately not in !help).
# While set, cron.cron_tick_task (user-defined scheduled tasks) and
# idle.idle_action_tick_task (idle actions, idle notes, dream timers,
# random thoughts) skip their ticks entirely, for EVERY companion.

def is_autonomy_paused():
    return get_registry_global_var("autonomy_paused") == "1"


def set_autonomy_paused():
    set_registry_global_var("autonomy_paused", "1")


def clear_autonomy_paused():
    delete_registry_global_var("autonomy_paused")


def get_anchored_memories(db, channel_name):
    # Return anchored memories as (id, content) tuples for the prompt:
    # globals first, then channel-specific. The ID is included so the
    # prompt can render real anchor IDs — those are what tools like
    # deleteGlobalAnchor reference.
    cursor = db.cursor()
    cursor.execute(
        "SELECT id, content FROM anchored_memories "
        "WHERE channel = 'global' ORDER BY id"
    )
    global_memories = [(row[0], row[1]) for row in cursor.fetchall()]
    cursor.execute(
        "SELECT id, content FROM anchored_memories "
        "WHERE channel = ? ORDER BY id",
        (channel_name,)
    )
    channel_memories = [(row[0], row[1]) for row in cursor.fetchall()]
    return global_memories + channel_memories


def get_anchored_memory(db, memory_id):
    # Return the content of a single anchored memory by id, or None if no
    # such row exists. Used for surfacing the old/new text of a memory when
    # manageAnchor adds, updates, or removes it.
    cursor = db.cursor()
    cursor.execute("SELECT content FROM anchored_memories WHERE id = ?", (memory_id,))
    row = cursor.fetchone()
    return row[0] if row else None


def add_anchored_memory(db, channel, content):
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO anchored_memories (timestamp, channel, content) VALUES (?, ?, ?)",
        (datetime.now().isoformat(), channel, content)
    )
    db.commit()


def remove_anchored_memory(db, memory_id):
    cursor = db.cursor()
    cursor.execute("DELETE FROM anchored_memories WHERE id = ?", (memory_id,))
    db.commit()
    return cursor.rowcount > 0


def update_anchored_memory(db, memory_id, content):
    # Replace an existing anchored memory's content and refresh its timestamp.
    # Returns True if a row with that id existed and was updated; False otherwise.
    cursor = db.cursor()
    cursor.execute(
        "UPDATE anchored_memories SET content = ?, timestamp = ? WHERE id = ?",
        (content, datetime.now().isoformat(), memory_id)
    )
    db.commit()
    return cursor.rowcount > 0


def list_anchored_memories(db, channel_name):
    # List memories for display: globals first, then channel-specific.
    cursor = db.cursor()
    cursor.execute(
        "SELECT id, channel, content FROM anchored_memories "
        "WHERE channel IN ('global', ?) ORDER BY "
        "CASE WHEN channel = 'global' THEN 0 ELSE 1 END, id",
        (channel_name,)
    )
    return cursor.fetchall()


def rename_channel(db, old_name, new_name):
    cursor = db.cursor()

    cursor.execute(
        "SELECT COUNT(*) FROM messages WHERE channel = ?",
        (old_name,)
    )
    if cursor.fetchone()[0] == 0:
        return {"messages": 0, "settings": 0, "anchors": 0, "crontab": 0}

    cursor.execute(
        "DELETE FROM channel_settings WHERE channel = ?",
        (new_name,)
    )
    cursor.execute(
        "DELETE FROM anchored_memories WHERE channel = ? AND channel != 'global'",
        (new_name,)
    )

    cursor.execute(
        "UPDATE channel_settings SET channel = ? WHERE channel = ?",
        (new_name, old_name)
    )
    settings_count = cursor.rowcount

    cursor.execute(
        "UPDATE anchored_memories SET channel = ? WHERE channel = ? AND channel != 'global'",
        (new_name, old_name)
    )
    anchors_count = cursor.rowcount

    cursor.execute(
        "UPDATE messages SET channel = ? WHERE channel = ?",
        (new_name, old_name)
    )
    messages_count = cursor.rowcount

    # Scheduled tasks must follow their channel, or they keep firing prompts
    # addressed to the old (now nonexistent) channel name.
    cursor.execute(
        'UPDATE crontab SET channel = ? WHERE channel = ?',
        (new_name, old_name)
    )
    crontab_count = cursor.rowcount

    db.commit()

    try:
        conn = get_registry_db()
        conn.execute(
            "UPDATE channel_registry SET channel = ? WHERE channel = ?",
            (new_name, old_name)
        )
        conn.commit()
    except Exception:
        pass

    return {"messages": messages_count, "settings": settings_count,
            "anchors": anchors_count, "crontab": crontab_count}


def prune_orphan_channels(db, live_channel_names, min_age_days=None):
    # Delete rows from messages, channel_settings, anchored_memories, and
    # crontab for any channel NOT in the provided iterable of live channel
    # names, but only when the key looks genuinely dead. Activity is judged
    # in two branches:
    #   • Keys WITH saved conversation (messages or anchored memories):
    #     eligible only when the newest message/anchor is older than
    #     `min_age_days` AND the `last_touched` heartbeat is missing or
    #     equally stale — a fresh heartbeat vetoes the purge, since touches
    #     only come from real Discord traffic and prove the key is still
    #     alive even if every saved message predates the cutoff.
    #   • Keys with NO conversation at all (e.g. command-only channels —
    #     commands are never written to history): eligible only when their
    #     `last_touched` heartbeat is missing or older than `min_age_days`.
    #     The heartbeat is refreshed on every on_message event and every
    #     save_message call (see touch_channel), so a live channel that
    #     merely hasn't chatted stays safe.
    # This guards against accidental deletion if the bot temporarily can't
    # see a channel due to a Discord service issue.
    #
    # The 'global' row in anchored_memories is always preserved.
    # If live_channel_names is empty, returns (0, 0, 0, 0) without deleting.
    # Returns a tuple: (messages_removed, settings_removed, anchors_removed,
    # crontab_removed).
    live_list = list(live_channel_names)
    if not live_list:
        return (0, 0, 0, 0)

    if min_age_days is None:
        try:
            import config as _config
            min_age_days = getattr(_config, "PRUNE_MIN_AGE_DAYS", 180)
        except Exception:
            min_age_days = 180

    cursor = db.cursor()

    # Find the set of channels that exist in ANY of the four tables
    # but are not in the live list.
    placeholders = ",".join("?" * len(live_list))
    cursor.execute(
        f"""
        SELECT DISTINCT channel FROM (
            SELECT channel FROM messages
            UNION
            SELECT channel FROM channel_settings
            UNION
            SELECT channel FROM anchored_memories WHERE channel != 'global'
            UNION
            SELECT channel FROM crontab
        )
        WHERE channel NOT IN ({placeholders})
        """,
        live_list,
    )
    orphan_candidates = [row[0] for row in cursor.fetchall()]
    if not orphan_candidates:
        return (0, 0, 0, 0)

    # Compute the cutoff — only channels with no activity newer than this
    # are eligible for deletion.
    cutoff_iso = (datetime.now() - timedelta(days=min_age_days)).isoformat()

    # Filter to dead keys. A fresh last_touched heartbeat vetoes the purge
    # in BOTH branches — touches only originate from real traffic (on_message
    # / save_message), so recent activity always proves a key is alive. For
    # zero-conversation keys the heartbeat is the ONLY signal, and a missing
    # one does NOT rescue the key: touch_channel runs before the prune task's
    # first fire after boot, so any key still untouched by then was untouched
    # in reality too.
    safe_to_delete = []
    for ch in orphan_candidates:
        cursor.execute(
            "SELECT MAX(timestamp) FROM messages WHERE channel = ?",
            (ch,),
        )
        newest_msg = cursor.fetchone()[0]
        cursor.execute(
            "SELECT MAX(timestamp) FROM anchored_memories WHERE channel = ?",
            (ch,),
        )
        newest_anchor = cursor.fetchone()[0]
        cursor.execute(
            "SELECT value FROM channel_settings WHERE channel = ? AND param = ?",
            (ch, LAST_TOUCHED_PARAM),
        )
        row = cursor.fetchone()
        last_touched = row[0] if row else None

        if newest_msg is not None or newest_anchor is not None:
            newest = max(t for t in (newest_msg, newest_anchor) if t is not None)
            history_stale = newest < cutoff_iso
            touched_recently = last_touched is not None and last_touched >= cutoff_iso
            if history_stale and not touched_recently:
                safe_to_delete.append(ch)
        else:
            if last_touched is None or last_touched < cutoff_iso:
                safe_to_delete.append(ch)

    if not safe_to_delete:
        return (0, 0, 0, 0)

    del_placeholders = ",".join("?" * len(safe_to_delete))

    with db:
        cursor.execute(
            f"DELETE FROM messages WHERE channel IN ({del_placeholders})",
            safe_to_delete,
        )
        msg_removed = cursor.rowcount

        cursor.execute(
            f"DELETE FROM channel_settings WHERE channel IN ({del_placeholders})",
            safe_to_delete,
        )
        settings_removed = cursor.rowcount

        cursor.execute(
            f"DELETE FROM anchored_memories WHERE channel != 'global' AND channel IN ({del_placeholders})",
            safe_to_delete,
        )
        anchors_removed = cursor.rowcount

        # Tasks for deleted channels would fire forever into nonexistent
        # channels, racking up fail_count with no way to recover.
        cursor.execute(
            f"DELETE FROM crontab WHERE channel IN ({del_placeholders})",
            safe_to_delete,
        )
        crontab_removed = cursor.rowcount

    print(f"🧹 prune_orphan_channels: purged {len(safe_to_delete)} orphaned "
          f"channel key(s): {safe_to_delete}")

    return (msg_removed, settings_removed, anchors_removed, crontab_removed)


def get_message_count(db):
    cursor = db.cursor()
    cursor.execute("SELECT COUNT(*) FROM messages")
    return cursor.fetchone()[0]


def get_channel_setting(db, channel, param, default=None):
    # Get a per-channel setting. Returns default if not set.
    cursor = db.cursor()
    cursor.execute(
        "SELECT value FROM channel_settings WHERE channel = ? AND param = ?",
        (channel, param)
    )
    row = cursor.fetchone()
    return row[0] if row else default


def set_channel_setting(db, channel, param, value):
    # Set a per-channel setting (upsert).
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO channel_settings (channel, param, value) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(channel, param) DO UPDATE SET value = excluded.value",
        (channel, param, value)
    )
    db.commit()


def clear_channel_setting(db, channel, param):
    # Remove a per-channel setting (revert to default).
    cursor = db.cursor()
    cursor.execute(
        "DELETE FROM channel_settings WHERE channel = ? AND param = ?",
        (channel, param)
    )
    db.commit()
    return cursor.rowcount > 0


def get_global_var(db, param):
    # Get a global variable by param name. Returns None if not set.
    cursor = db.cursor()
    cursor.execute("SELECT value FROM global_vars WHERE param = ?", (param,))
    row = cursor.fetchone()
    return row[0] if row else None


def set_global_var(db, param, value):
    # Upsert a global variable by param name.
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO global_vars (timestamp, param, value) VALUES (?, ?, ?) "
        "ON CONFLICT(param) DO UPDATE SET "
        "value = excluded.value, timestamp = excluded.timestamp",
        (datetime.now().isoformat(), param, value)
    )
    db.commit()


def delete_global_var(db, param):
    # Remove a global variable by param name. Returns True if deleted.
    cursor = db.cursor()
    cursor.execute("DELETE FROM global_vars WHERE param = ?", (param,))
    db.commit()
    return cursor.rowcount > 0


def list_global_vars(db, param_prefix=None):
    # List global variables. If param_prefix is given, only matching params.
    cursor = db.cursor()
    if param_prefix:
        cursor.execute(
            "SELECT param, value FROM global_vars WHERE param LIKE ? ORDER BY param",
            (f"{param_prefix}%",)
        )
    else:
        cursor.execute("SELECT param, value FROM global_vars ORDER BY param")
    return cursor.fetchall()


def list_channel_settings_by_prefix(db, channel, prefix):
    # List (param, value) pairs for a channel whose param starts with the prefix.
    cursor = db.cursor()
    cursor.execute(
        "SELECT param, value FROM channel_settings "
        "WHERE channel = ? AND param LIKE ? ORDER BY param",
        (channel, f"{prefix}%"),
    )
    return cursor.fetchall()


def reset_channel_settings(db, channel):
    cursor = db.cursor()
    cursor.execute("DELETE FROM channel_settings WHERE channel = ?", (channel,))
    db.commit()
    return cursor.rowcount


def reset_all_channel_settings(db, param=None):
    # Clear settings across all channels.
    # If param is given, only clear that param. Otherwise clear everything.
    # Returns number of rows deleted.
    cursor = db.cursor()
    if param:
        cursor.execute("DELETE FROM channel_settings WHERE param = ?", (param,))
    else:
        cursor.execute("DELETE FROM channel_settings")
    db.commit()
    return cursor.rowcount


# ============================================
# CRONTAB — scheduled prompt entries
# Each companion DB has its own crontab table.
#   event_type: 'recurring' (when = 5-field cron string)
#               'once'      (when = local-naive ISO datetime)
#   status:     'active' (default) | 'disabled'
#   last_fired: ISO timestamp of last execution (recurring catch-up, once retry)
# ============================================

def _bot_local_now_iso():
    # Bot-local naive ISO timestamp using the same convention as
    # cron._local_now_naive: local wall time from utils.local_now()
    # (server timezone when TIMEZONE_OFFSET is "local", else UTC + fixed
    # offset). Seeding last_fired/created_at with a DIFFERENT clock than
    # the cron loop's (e.g. raw host wall clock on a fixed-offset config)
    # made recurring jobs skip slots (or fire immediately) — including
    # every DST season on fixed-offset hosts.
    return local_now().replace(tzinfo=None).isoformat()


def add_crontab_entry(db, event_type, when, prompt, channel, status="active"):
    now_ts = _bot_local_now_iso()
    # For recurring jobs, seed last_fired with the creation timestamp so the
    # cron loop's "newer than last_fired" gate doesn't treat the most recent
    # already-elapsed cron slot as due on the first tick. Once jobs keep
    # last_fired NULL so _check_once still fires when their time arrives.
    last_fired = now_ts if event_type == "recurring" else None
    cursor = db.cursor()
    cursor.execute(
        'INSERT INTO crontab (event_type, status, "when", prompt, channel, created_at, last_fired) '
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event_type, status, when, prompt, channel, now_ts, last_fired),
    )
    db.commit()
    return cursor.lastrowid


def update_crontab_entry(db, entry_id, **fields):
    allowed = {"event_type", "status", "when", "prompt", "channel", "fail_count", "last_fired"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    assignments = ", ".join(f'"{k}" = ?' for k in updates.keys())
    params = list(updates.values()) + [entry_id]
    cursor = db.cursor()
    cursor.execute(
        f'UPDATE crontab SET {assignments} WHERE id = ?',
        params,
    )
    db.commit()
    return cursor.rowcount > 0


def delete_crontab_entry(db, entry_id):
    cursor = db.cursor()
    cursor.execute("DELETE FROM crontab WHERE id = ?", (entry_id,))
    db.commit()
    return cursor.rowcount > 0


def get_crontab_entry(db, entry_id):
    cursor = db.cursor()
    cursor.execute("SELECT * FROM crontab WHERE id = ?", (entry_id,))
    row = cursor.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cursor.description]
    return dict(zip(cols, row))


def list_crontab_entries(db, status="active"):
    cursor = db.cursor()
    if status is None:
        cursor.execute("SELECT * FROM crontab ORDER BY id")
    else:
        cursor.execute("SELECT * FROM crontab WHERE status = ? ORDER BY id", (status,))
    rows = cursor.fetchall()
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


def set_crontab_last_fired(db, entry_id, iso_ts):
    cursor = db.cursor()
    cursor.execute(
        "UPDATE crontab SET last_fired = ? WHERE id = ?",
        (iso_ts, entry_id),
    )
    db.commit()
    return cursor.rowcount > 0


def increment_crontab_fail_count(db, entry_id):
    """Increment fail_count for a crontab entry. Returns the new count."""
    cursor = db.cursor()
    cursor.execute(
        'UPDATE crontab SET fail_count = fail_count + 1 WHERE id = ?',
        (entry_id,),
    )
    db.commit()
    cursor.execute('SELECT fail_count FROM crontab WHERE id = ?', (entry_id,))
    row = cursor.fetchone()
    return row[0] if row else 0


def reset_crontab_fail_count(db, entry_id):
    """Reset fail_count to 0 after a successful fire or when re-enabling a task."""
    cursor = db.cursor()
    cursor.execute(
        'UPDATE crontab SET fail_count = 0 WHERE id = ?',
        (entry_id,),
    )
    db.commit()
    return cursor.rowcount > 0
