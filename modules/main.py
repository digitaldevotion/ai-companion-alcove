# ============================================
# Alcove — main.py
# Core bot logic and message handling
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================ 
if __package__ is None or __package__ == "":
    import sys
    print("Error: main.py must be run as a package module, not as a script.")
    print("Use: python -m modules.main")
    print("Or launch via: python modules/alcove.py")
    sys.exit(1)

import os
import sys
import re

if os.name == "nt":
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

if __name__ == "__main__" and sys.stdout is not None and not sys.stdout.isatty():
    sys.stdout.reconfigure(line_buffering=True)

import discord
import aiohttp
import asyncio
import io
import random
import subprocess
import traceback
import time
import os
from collections import defaultdict
from datetime import datetime
from . import provider
from . import idle
from . import purge
from . import cron
from . import state
from .commands import handle_command
from .companions import ensure_all_companion_structures
from .llm_prompt_builder import (
    build_llm_main_prompt, build_trimmed_history_for_payload,
    compose_full_messages, apply_reminder_to_user_turn,
    retrim_history_for_tool_round,
    SystemBlockOversizedError,
    CurrentTurnTooLargeError, check_current_turn_fits,
    PayloadCannotFitError, _context_overflow_user_message,
)
from .utils import safe_send, safe_send_chunked, strip_leading_bot_mention, build_channel_key, local_now, build_voice_mode_tag, resolve_mentions, build_context_text, ReplyRef, reply_kwargs, PausableTyping
from .database import (
    save_message, get_message_count,
    get_channel_setting, set_channel_setting, clear_channel_setting,
    list_channel_settings_by_prefix,
    get_db, get_channel_companion, touch_channel,
    get_recent_messages, get_max_message_id, delete_recent_context_row,
)
from .context import (
    resolve_channel_context, check_gating,
    forget_bot_message_if_other_author, track_bot_message, collect_continuations,
    wait_for_others_to_stop_typing, arm_auto_reroll, bot_reply_wait,
)
from .attachments import build_input_stream_content, resolve_attachment_source, process_attachments, build_combined_content, build_multimodal_user_content, url_to_data_uri
from .search import inject_search_context
from .prompt_sections import begin, end, item
from . import input_streams
from .input_streams import process_input_stream
from .llm_loop import run_llm_loop
from .history import save_history, flush_pending_saves
from .voice_tts_handler import handle_tts
from .voice import text_to_speech, ElevenLabsError
from .voice_utils import TTSTypingIndicator
import config

# Load opus for pycord voice support
if not discord.opus.is_loaded():
    import sys
    if sys.platform == "darwin":
        # Homebrew: Apple Silicon vs Intel
        for path in ["/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib"]:
            if os.path.isfile(path):
                discord.opus.load_opus(path)
                break
    elif sys.platform == "win32":
        import ctypes.util
        # Check winlib subdirectory for opus DLL
        script_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.dirname(script_dir)
        winlib_dirs = [
            os.path.join(project_root, "utils", "winlib"),
            os.path.join(project_root, "winlib"),
        ]
        local_opus = None
        for name in ["opus.dll", "libopus.dll", "libopus-0.dll"]:
            for winlib_dir in winlib_dirs:
                candidate = os.path.join(winlib_dir, name)
                if os.path.isfile(candidate):
                    local_opus = candidate
                    break
            if local_opus:
                break
        if local_opus:
            discord.opus.load_opus(local_opus)
        else:
            opus_path = ctypes.util.find_library("opus")
            if opus_path:
                discord.opus.load_opus(opus_path)
            else:
                print("Warning: libopus not found. Voice features will not work.")
                print("Download opus.dll and place it in the same folder as main.py.")
    else:
        discord.opus.load_opus("libopus.so.0")

# --- MUTABLE GLOBALS (moved to state.py) ---
# MEMORY_ENABLED, LIVE_JOURNAL_PROMPT, DYNAMIC_CONTEXT_FILE_LOCATIONS,
# SEARCH_REFERENCES_MODE, SEARCH_REFERENCES_CHUNK_SIZE,
# IDLE_NOTE_TRIGGER_*, LIVEVOICE_*, _reference_image_msg_by_channel,
# _bot_cooldown_by_channel, SOCIAL_MODE_COOLDOWN_MAX — all live in state.py now.

# ============================================
# DISCORD BOT
# ============================================
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)
db = get_db("default")

# Boot sweep: ensure every registered companion has its full
# companion_datafiles/<name>/ folder structure (1_* through 6_*) BEFORE the
# on_ready vector-store init scans them. default is always created first.
ensure_all_companion_structures()

# Throttle consecutive <react> directives, scoped per channel.
_consecutive_reacts_by_channel = defaultdict(int)

# Arrival high-water mark: channel_name -> (seq, ts). Stamped synchronously
# (no awaits between read and write) at on_message time — before the
# response-delay sleep — by every gate-passing, non-command message
# (image/voice/bot/regen included; gated-out messages and pure !commands
# never stamp). The post-pause decision block compares against this to see
# newer in-flight messages, which the pending-turn flag alone can never
# observe (a newer handler still inside its random pause hasn't set any
# flag yet). main.py-local: no other module reads or writes it.
_arrival_hwm_by_channel = {}

# ============================================
# ENGINE GLOBALS (not user-configurable)
# Internal engine constants that may be promoted to config.py later.
# ============================================

# Embedding model / pooling / chunking for the ChromaDB vector store are NOT
# configured here any more: they live in the INDEX RECIPE at the top of
# modules/vectors.py (_INDEX_RECIPE_* constants). The recipe is stamped into
# each collection and compared on every init; any change to it triggers an
# automatic wipe-and-rebuild of the affected store. The model files are
# downloaded by utils/install_deps.py to ~/.cache/chroma/onnx_models/bge-m3/.

# Context-limit cache tuning. _resolve_context_limit (context.py) persists
# the per-channel computed context limit so idle/voice/non-message paths can
# reuse it without a network lookup. This constant governs that cache:
#   - TTL: how long a persisted row may live before a fresh provider lookup
#     is forced (catches provider-side context-window changes).
# When a persisted row is missing/stale and the caller opts out of network
# lookups (auto_context=False, i.e. idle/voice ticks), the resolver returns
# MAX_CONTEXT_TOKENS — the same value the interactive path falls back to
# when a provider lookup fails. If MAX exceeds the model's true context
# window, the downstream API 400 is caught and surfaced (console + Discord)
# by the error-handling layer in idle.py / llm_loop.py / provider.py.
CONTEXT_LIMIT_REFRESH_TTL_SECONDS = 7 * 24 * 3600  # re-lookup after 7 days

# ============================================
# TEST / EXPERIMENTAL GLOBALS
# These will eventually be promoted to config.py once finalized.
# ============================================

# Bot-to-bot reply delays (15-30s, +15-30s per further exchange) and the
# exchange cap live in state.py: BOT_REPLY_DELAY_MIN/MAX/CAP,
# BOT_TO_BOT_MAX_EXCHANGES, BOT_CHAIN_IDLE_RESET_SECONDS.

# Social mode typing wait (SOCIAL_TYPING_*) lives in state.py; see
# context.wait_for_others_to_stop_typing.

GROUPCHAT_TURN_DELAY_MIN = 1
GROUPCHAT_TURN_DELAY_MAX = 4

# Track who is typing in which channel: channel_id -> {user_id: timestamp}.
# Moved to state.py as state._active_typers so idle.py can read it without a
# circular import.

# Interjected replies: when DIRECT_REPLIES_ONLY is on, the bot may still
# randomly respond to non-addressed messages. 1-in-INTERJECTED_REPLIES_ODDS
# chance per qualifying message (uses round(ODDS/2) as the target).
INTERJECTED_REPLIES = True
INTERJECTED_REPLIES_ODDS = 5 

# Social-mode mentions: chance the bot prepends a real Discord @mention
# of the author it's replying to, so they get an actual ping (the native
# reply reference links but doesn't notify). Applies to all interactive
# social replies — direct mentions, replies-to-bot, and interjections.
# 1-in-SOCIAL_MODE_MENTION_ODDS chance per reply (uses round(ODDS/2) as
# the target).
SOCIAL_MODE_MENTION_ODDS = 4

# Social-mode auto-reply: when the bot is the lone counterpart of a human
# sender — no other account (human, bot or webhook) has posted in the channel
# within the last N minutes and the message isn't aimed at anyone else — it
# answers without needing an @mention or direct reply. Any third-party
# message restarts the quiet period, after which only the usual rules
# (mention / reply / interjection) apply. 0 or None disables.
SOCIAL_AUTO_REPLY_QUIET_MINUTES = 30
state.SOCIAL_AUTO_REPLY_QUIET_MINUTES = SOCIAL_AUTO_REPLY_QUIET_MINUTES or 0

# ============================================
# RANDOM THOUGHTS (experimental)
# After a user-driven LLM response, an idle timer (random_thought_minutes_since_response)
# is reset to 0. Every minute it increments by +1 while > -1. When it enters the
# trigger window (RANDOM_THOUGHT_TRIGGER_MIN_MINUTES..MAX_MINUTES), exactly one roll
# of random.randint(1, RANDOM_THOUGHT_MAX_ROLL) is made; success is
# round(RANDOM_THOUGHT_MAX_ROLL / 2). On a miss (or if the channel is busy with an
# in-flight on_message, a live voice session, or active typing), the timer is set to
# -1 and re-armed only on the next user-driven LLM response. On a hit, the bot is
# prompted to seamlessly continue its last response with a brief (<RANDOM_THOUGHT_MAX_WORDS
# word) random thought / stroke of genius / moment of inspiration, after which the
# timer is also set to -1 (NOT reset to 0).
# Defaults are mirrored into state.py (state.RANDOM_THOUGHTS_*) so idle.py can read
# them without a circular import.
# ============================================
RANDOM_THOUGHTS_ENABLED = True
RANDOM_THOUGHT_MAX_ROLL = 6
RANDOM_THOUGHT_MAX_WORDS = 200
RANDOM_THOUGHT_TRIGGER_MIN_MINUTES = 2
RANDOM_THOUGHT_TRIGGER_MAX_MINUTES = 5

state.RANDOM_THOUGHTS_ENABLED = RANDOM_THOUGHTS_ENABLED
state.RANDOM_THOUGHT_MAX_ROLL = RANDOM_THOUGHT_MAX_ROLL
state.RANDOM_THOUGHT_MAX_WORDS = RANDOM_THOUGHT_MAX_WORDS
state.RANDOM_THOUGHT_TRIGGER_MIN_MINUTES = RANDOM_THOUGHT_TRIGGER_MIN_MINUTES
state.RANDOM_THOUGHT_TRIGGER_MAX_MINUTES = RANDOM_THOUGHT_TRIGGER_MAX_MINUTES

# ============================================
# TYPING-DEFER / BURST-CONSOLIDATION (experimental)
# Discord has no typing-stopped event — typing entries just age out after
# 10s (state._is_anyone_typing) — and rapid paste-bursts emit no
# TYPING_START events at all, so mid-burst messages can be falsely
# processed (or, on a stale indicator, falsely dropped). Post-pause, every
# text-only turn first checks the arrival high-water mark
# (_arrival_hwm_by_channel): a newer message means this turn is superseded
# — the newer handler's inference sees it in its history load. Survivors
# defer when someone is typing OR the previous message arrived within
# TYPING_DEFER_BURST_SECONDS (ongoing burst), then re-check after
# TYPING_DEFER_RECHECK_SECONDS (typing cleared AND still newest AND not
# consumed by another inference) and process if clear — consolidating a
# burst into one reply.
# ============================================
TYPING_DEFER_BURST_SECONDS = 2
TYPING_DEFER_RECHECK_SECONDS = 4

# ============================================
# MAIN GLOBALS
# These will eventually be promoted to config.py once finalized.
# (Moved to state.py: SEARCH_REFERENCES_MODE, SEARCH_REFERENCES_CHUNK_SIZE,
#  IDLE_NOTE_TRIGGER_*, LIVEVOICE_*)
# ============================================

# Vector store boot init is fired from on_ready (below) on a daemon thread
# so the bot connects to Discord first and stays responsive to prompts while
# the (potentially long) embedding run proceeds. The heavy ONNX model load +
# per-chunk inference runs in a SUBPROCESS (own GIL) inside
# vectors.init_vector_store, so the main process's asyncio event loop is
# never blocked. search.inject_search_context checks state.SEARCH_INITIALIZING
# and skips the search step until the build completes.


# ============================================
# SKILLS CONTEXT LOADER
# Scans the project-root skills/ directory for skill.md (or SKILL.MD) files,
# extracts the leading YAML front-matter block (delimited by --- lines),
# appends each file's absolute path, and concatenates all of them into one
# string stored in state.SKILLS_CONTEXT. This is read by llm_prompt_builder.py at
# build_llm_main_prompt time and injected INTO the Tool Definitions block
# (merged there so marked system blocks stay within Anthropic's 4-breakpoint
# cache_control cap). Re-invoked periodically by idle's
# auto_discover_paths_task so newly added/edited skills are picked up
# without a bot restart.
# ============================================
_SKILLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep + "skills"


def _load_skills_context(warn_on_malformed=True):
    """(Re)scan skills/ for skill.md files and populate state.SKILLS_CONTEXT.

    Args:
        warn_on_malformed: When True (boot call), print a one-line warning for
            each skill.md that is missing valid YAML front matter. When False
            (periodic refresh call), skip such files silently.
    """
    import pathlib

    skills_root = pathlib.Path(_SKILLS_DIR)
    if not skills_root.is_dir():
        state.SKILLS_CONTEXT = ""
        return

    # Recursively find skill.md / SKILL.MD (case-insensitive basename match).
    skill_files = sorted(
        p for p in skills_root.rglob("*")
        if p.is_file() and not p.name.startswith(".") and p.name.lower() == "skill.md"
    )

    parts = []
    for path in skill_files:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            if warn_on_malformed:
                print(f"⚠️ Could not read skill file (skipping): {path} — {e}")
            continue

        # Extract leading YAML front matter: file must start with a line that
        # is exactly "---" (trailing whitespace tolerated), and there must be a
        # subsequent line that is exactly "---" closing the block.
        lines = text.splitlines()
        yaml_body = None
        if lines and lines[0].rstrip() == "---":
            for j in range(1, len(lines)):
                if lines[j].rstrip() == "---":
                    yaml_body = "\n".join(lines[1:j])
                    break

        if yaml_body is None:
            if warn_on_malformed:
                print(f"⚠️ Skipping skill file (no YAML front matter): {path}")
            continue

        abs_path = str(path.resolve())
        i = len(parts) + 1
        entry = f"\n\n{item(f'Skill {i}')}\n{yaml_body.strip()}\nFile: {abs_path}\n"
        parts.append(entry)

    if not parts:
        state.SKILLS_CONTEXT = ""
        return

    skills_context = (
        f"\n\n{begin('SKILL DEFINITIONS')}\n"
        "- The following are installed skills. Each entry shows the skill's YAML description "
        "followed by the absolute path to its full instruction file.\n"
        "- When a user request matches a skill's description, load that skill's full "
        "instructions using the <readSkill> tool with the file's path in the body:\n"
        "    <readSkill>\n"
        "    /absolute/path/to/skill.md\n"
        "    </readSkill>\n"
        "  Then follow the instructions in the loaded file to fulfill the user's request.\n"
        "- Skills are not available in autonomous contexts (idle/dream/note).\n"
        + "".join(parts)
        + f"\n{end('SKILL DEFINITIONS')}\n"
    )
    state.SKILLS_CONTEXT = skills_context


# Load skills at boot (warn on malformed; subsequent refresh calls won't warn)
_load_skills_context(warn_on_malformed=True)


# ============================================
# INPUT START SCRIPTS LAUNCHER
# At process start ONLY, scan input/<companion>/start.py and one level deeper
# (input/<companion>/<subdir>/start.py — e.g. input/default/weather/start.py)
# and launch each via the modules/input_watchdog.py supervisor subprocess.
# The watchdog (not this process) owns the child lifecycle: it runs the script
# with cwd set to the script's own directory, redirects its output to a
# timestamped log in the project's logs/ directory (logs/input_<companion>_
# [<agent>_]<timestamp>.log — swept daily by modules/purge.py), takes an
# OS-managed exclusive lock on <script dir>/start.lock to suppress
# duplicates across !restart (os.execv keeps this process's pid), and kills
# the script if this process dies — including via SIGKILL or console-close
# — via os.getppid() polling. Popen is fire-and-forget: on_ready returns
# immediately and the bot stays responsive.
# ============================================
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _launch_input_start_scripts():
    import pathlib
    from datetime import datetime as _dt
    input_dir = pathlib.Path(_PROJECT_ROOT) / "input"
    watchdog = pathlib.Path(_PROJECT_ROOT) / "modules" / "input_watchdog.py"
    if not input_dir.is_dir() or not watchdog.is_file():
        return

    start_scripts = []
    # Level 1: input/<companion>/start.py
    for comp_dir in sorted(input_dir.iterdir()):
        if not comp_dir.is_dir() or comp_dir.name.startswith("."):
            continue
        if (comp_dir / "start.py").is_file():
            start_scripts.append((comp_dir / "start.py").resolve())
        # Level 2: input/<companion>/<subdir>/start.py
        for sub_dir in sorted(comp_dir.iterdir()):
            if not sub_dir.is_dir() or sub_dir.name.startswith("."):
                continue
            if (sub_dir / "start.py").is_file():
                start_scripts.append((sub_dir / "start.py").resolve())

    if not start_scripts:
        print("🔎 No input start.py scripts found (scanned input/<companion>/ and one subdir level)")
        return

    # Per-run log files live in logs/ so the daily purge can sweep them by
    # age (LOG_RETENTION_DAYS) like every other log. Name shape:
    #   input_<companion>_<timestamp>.log              (level-1 scripts)
    #   input_<companion>_<agent>_<timestamp>.log      (input agents)
    logs_dir = pathlib.Path(_PROJECT_ROOT) / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"⚠️ Could not create logs dir ({e}) — input script logs disabled")
        logs_dir = None
    stamp = _dt.now().strftime("%Y%m%d_%H%M%S")

    print(f"🔎 Found {len(start_scripts)} input start.py script(s)")
    for script_path in start_scripts:
        print(f"🚀 Attempting to start input script: {script_path}")
        if logs_dir is None:
            continue
        try:
            rel_parts = script_path.relative_to(input_dir).parts
            stem = "_".join(rel_parts[:-1])  # <companion> or <companion>_<agent>
            log_path = logs_dir / f"input_{stem}_{stamp}.log"
        except ValueError:
            log_path = logs_dir / f"input_{stamp}.log"
        try:
            subprocess.Popen(
                [sys.executable, "-u", str(watchdog), sys.executable,
                 str(script_path), str(log_path.resolve())],
                stdout=None, stderr=None,  # watchdog's own console lines pass through
            )
        except Exception as e:
            print(f"⚠️ Failed to launch input script watchdog for {script_path}: {e}")


@client.event
async def on_ready():
    print(f"✨ {client.user} is online!")
    print(f"📡 Provider: {provider.provider_name()} | Default model: {config.CURRENT_TEXT_MODEL}")
    print(f"🧠 {get_message_count(db)} messages in memory")

    # Provide Discord client and default DB to the idle module
    idle.init(client, db)
    # Client for the daily purge's orphan-channel discovery
    purge.init(client)

    # Kick off the vector store build in the background (daemon thread).
    # The actual ONNX embedding work runs in a subprocess (own GIL), so
    # this thread mostly just waits on subprocess.run — light work that
    # won't block the event loop. SEARCH_INITIALIZING gates search until done.
    import threading as _threading
    # Sentinel lives on on_ready itself — on_ready re-fires after every
    # gateway reconnect, and a flag set on a nested function object was
    # recreated (and reset) on each firing, respawning the init thread.
    if not getattr(on_ready, "_vector_init_started", False):
        on_ready._vector_init_started = True
        def _boot_vector_init():
            idle.init_vector_store(db, state.SEARCH_REFERENCES_MODE, state.SEARCH_REFERENCES_CHUNK_SIZE)
        _threading.Thread(target=_boot_vector_init, daemon=True, name="vector-init-boot").start()

    if not purge.daily_purge_task.is_running():
        purge.daily_purge_task.start()
        print("🧹 Daily purge task scheduled for 00:05 "
              f"(orphan channels: {getattr(config, 'PRUNE_MIN_AGE_DAYS', 180)}d, "
              f"videos: {getattr(config, 'VIDEO_RETENTION_DAYS', 7)}d, "
              f"images: {getattr(config, 'IMAGE_RETENTION_DAYS', 7)}d, "
              f"diag: {getattr(config, 'DIAG_RETENTION_DAYS', 7)}d, "
              f"events: {getattr(config, 'EVENT_RETENTION_DAYS', 7)}d, "
              f"logs: {getattr(config, 'LOG_RETENTION_DAYS', 15)}d)")
    if not idle.idle_action_tick_task.is_running():
        idle.idle_action_tick_task.start()
        print(f"⏳ Idle action tick task started (idle: {config.IDLE_ACTION_TRIGGER_MINUTES} min, dream: {config.DREAM_STATE_TRIGGER_MINUTES} min)")
    if not idle.auto_discover_paths_task.is_running():
        idle.auto_discover_paths_task.start()
        print("🔎 Auto-discovery task started (every 30 min)")
    if not idle.heartbeat_task.is_running():
        idle.heartbeat_task.start()

    state.auto_dispatch = on_message
    if not idle.auto_mode_tick_task.is_running():
        idle.auto_mode_tick_task.start()

    if not idle.bot_cooldown_tick_task.is_running():
        idle.bot_cooldown_tick_task.start()
        print("🤖 Bot cooldown tick task started (every 1 min)")

    if not cron.cron_tick_task.is_running():
        cron.cron_tick_task.start()
        print("⏰ Cron tick task started (every 1 min)")

    if not input_streams.urgent_input_tick_task.is_running():
        input_streams.urgent_input_tick_task.start()
        print(f"🚨 Urgent input tick task started (every {input_streams.URGENT_SCAN_SECONDS}s)")

    if not (config.AUTHORIZED_HUMAN_DISCORD_USERNAME or "").strip():
        print("⚠️ AUTHORIZED_HUMAN_DISCORD_USERNAME is blank: the bot replies to everyone in "
              "non-social channels and anyone can run ! commands. Set it in config.py to "
              "restrict those channels to one user.")

    print()
    print("=" * 52)
    print("   Alcove is ready and listening for messages!")
    print("=" * 52)
    print()

    # Launch input/<companion>/[subdir/]start.py watchers AFTER the ready
    # banner. Process start ONLY (sentinel: never respawn on reconnect);
    # watchdog subprocesses handle duplicates across !restart via lock.
    if not getattr(on_ready, "_input_scripts_started", False):
        on_ready._input_scripts_started = True
        print()
        try:
            _launch_input_start_scripts()
        except Exception as _is_err:
            print(f"⚠️ Input start-script launch failed: {_is_err}")
        print()

@client.event
async def on_disconnect():
    print(f"🔌 Discord gateway disconnected at {datetime.now():%H:%M:%S}")

@client.event
async def on_resumed():
    print(f"🔌 Discord gateway reconnected at {datetime.now():%H:%M:%S}")

@client.event
async def on_typing(channel, user, when):
    if user == client.user:
        return
    state.note_typing(channel.id, user.id, when.timestamp(), user.bot)

@client.event
async def on_message(message):
    print(f"[{datetime.now():%H:%M:%S.%f}]")
    # Who spoke last in each channel (our own messages included) — the auto-mode
    # re-roll only fires while the last speaker is not us.
    state._last_message_by_channel_id[message.channel.id] = (
        message.id, message.author.id, message.author == client.user)
    state._last_message_obj_by_channel_id[message.channel.id] = message
    if message.author == client.user:
        return

    state.clear_typing(message.channel.id, message.author.id)

    # Activity heartbeat: mark this channel as alive so the daily orphan
    # prune can tell "quiet" from "deleted". Deliberately placed before
    # context resolution and gating — commands, gated-out messages, and
    # other-bot chatter all count as activity. DM keys are skipped (the
    # prune task protects dm:::% keys on its own). Never allowed to break
    # message dispatch.
    if message.guild is not None:
        try:
            _hb_key = build_channel_key(message.guild.name.lower(), str(message.channel))
            touch_channel(get_db(get_channel_companion(_hb_key)), _hb_key)
        except Exception as _hb_err:
            print(f"⚠️ activity heartbeat failed for {message.channel}: {_hb_err}")

    ctx = await resolve_channel_context(message, config.AUTHORIZED_HUMAN_DISCORD_USERNAME, state.MEMORY_ENABLED, state.SEARCH_REFERENCES_MODE)
    if ctx is None:
        return

    # A message from anyone else ends any multi-part bot message in progress.
    forget_bot_message_if_other_author(ctx.channel_name, message.author.id)

    # Detect whether this message arrived in the active live-voice session's
    # text channel. When true, the reply is delivered as a voice reply (TTS
    # + attached .mp3 + playback through the live session's voice client),
    # the response-delay sleep is skipped, and the voice model/provider lock
    # is used — mirroring a spoken live-voice utterance reply.
    _live = state.LIVE_VOICE_SESSION
    _is_live_channel = (_live is not None and _live.is_active()
                        and _live.text_channel is not None
                        and _live.text_channel.id == message.channel.id)

    try:
      # Registered inside the try so the finally-discard below can never be
      # skipped by an exception here — a leaked key permanently disarms
      # idle random thoughts for the channel.
      state.ON_MESSAGE_IN_FLIGHT.add(ctx.channel_name)
      # Strip a leading @mention of this bot so that mention-prefixed
      # commands (e.g. "@lani !help") dispatch like a bare "!help". The
      # gate (check_gating) performs the same stripping independently.
      content = strip_leading_bot_mention(message.content.strip(), client.user.id)
      cmd = content.lower()

      gate = await check_gating(message, ctx, client, config.AUTHORIZED_HUMAN_DISCORD_USERNAME,
                                interjected_replies=INTERJECTED_REPLIES,
                                interjected_replies_odds=INTERJECTED_REPLIES_ODDS,
                                auto_reply_quiet_minutes=SOCIAL_AUTO_REPLY_QUIET_MINUTES)

      # Multi-part bot messages: Discord splits a >2000-char reply into several
      # messages, which would otherwise each trigger their own reply (via the
      # interjection roll or a stray reference). Parts after the first are
      # folded into the first part's turn (if it is being answered) or saved as
      # plain context (if it was only overheard) — never answered on their own.
      if ctx.social_mode and (message.author.bot or message.webhook_id is not None):
          _cont = track_bot_message(message, ctx.channel_name, gate)
          if _cont is not None:
              print(f"🧩 [{ctx.channel_name}] Message from {message.author.display_name} is a "
                    f"continuation of a multi-part message — "
                    f"{'merging into the pending reply' if _cont == 'absorbed' else 'saved as context'}")
              if _cont == "context":
                  try:
                      _ctx_text = build_context_text(message, client)
                      if _ctx_text:
                          save_message(ctx.db, ctx.channel_name, "user",
                                       _ctx_text, message.author.display_name)
                  except Exception as _e:
                      print(f"⚠️ Failed to save continuation part for context: {_e}")
                  # Auto mode: the re-roll answers the channel's latest message,
                  # so a split message must keep one scheduled.
                  arm_auto_reroll(ctx, message)
              return

      if not gate.allowed:
          if gate.save_context:
              try:
                  # Plain content only: the loader renders the speaker label
                  # and (after quiet gaps) the time from the row's own name /
                  # timestamp columns, so baking them in doubled both.
                  # Mentions are resolved to names and attachments/embeds
                  # tagged; messages with nothing meaningful are not saved.
                  _ctx_text = build_context_text(message, client)
                  if _ctx_text:
                      save_message(ctx.db, ctx.channel_name, "user",
                                   _ctx_text,
                                   message.author.display_name)
              except Exception as _e:
                  print(f"⚠️ Failed to save dropped message for context: {_e}")
              # Auto mode: a message (human or bot) we didn't answer is re-rolled later.
              if not cmd.startswith("!"):
                  arm_auto_reroll(ctx, message)
          return

      # This message is being answered (or at least processed) now: any re-roll
      # scheduled for an older bot message is moot, and must not fire a second
      # reply while this turn is still waiting or composing. If this turn is
      # dropped later it schedules a new one.
      state._auto_pending.pop(ctx.channel_name, None)

      # Auto-mode re-roll: this message was saved as plain context when it was
      # first passed over. The normal path saves it again (marked, in its
      # proper place), so remove the earlier copy.
      if message.id in state._auto_forced and not cmd.startswith("!"):
          try:
              delete_recent_context_row(ctx.db, ctx.channel_name, message.author.display_name,
                                        build_context_text(message, client))
          except Exception as _e:
              print(f"⚠️ Failed to remove earlier context copy before auto re-roll: {_e}")

      if ctx.social_mode:
          print(f"social_mode: {ctx.channel_name}, current exchanges: "
                f"{state._bot_cooldown_by_channel[ctx.channel_name]}/{state.SOCIAL_MODE_COOLDOWN_MAX}"
                + (" (auto-reply: lone counterpart)" if gate.auto_reply else "")
                + (" (auto mode)" if ctx.auto_mode and message.author.bot else "")
                + (" (re-roll)" if message.id in state._auto_forced else "")
                + (" (interjection)" if gate.interjected and not ctx.auto_mode else ""))

      try:
          dynamic_rows = list_channel_settings_by_prefix(ctx.db, ctx.channel_name, "dynamic_file_")
          for param, path in dynamic_rows:
              if not os.path.isfile(path):
                  await message.channel.send(
                      f"*⚠️ Error: Dynamically loaded file `{os.path.basename(path)}` ("
                      f"`{path}`) was not found on the filesystem and has been unloaded.*"
                  )
                  clear_channel_setting(ctx.db, ctx.channel_name, param)
                  cache = state.DYNAMIC_CONTEXT_FILE_LOCATIONS.get(ctx.channel_name)
                  if cache and path in cache:
                      cache.remove(path)
      except Exception as e:
          print(f"⚠️ Error checking channel dynamic files: {e}")

      _regen_mode = False
      _regen_save_user = True
      _carry_prior_attachments = False
      _reply_reference = None

      if cmd.startswith("!"):
          handled = await handle_command(message, content, ctx, client)
          if isinstance(handled, dict) and handled.get("action") == "regen":
              content = handled["prompt"]
              _regen_mode = True
              _regen_save_user = handled.get("save_user_prompt", True)
              _carry_prior_attachments = handled.get("carry_prior_attachments", False)
          elif isinstance(handled, dict) and handled.get("action") == "execute":
              content = handled["prompt"]
              _regen_mode = True
              _regen_save_user = True
          elif isinstance(handled, dict) and handled.get("action") == "reply_last":
              # !reply in social mode: respond to the existing last user turn
              # in history (already saved by gating) and post the response as
              # a Discord reply to the message above the command. Reuse the
              # regen machinery (no new user save, no new user turn appended).
              _regen_mode = True
              _regen_save_user = False
              _reply_reference = handled.get("reply_reference")
          elif handled:
              return

      pending_saves = []
      _cont_parts = []
      _tts_text = None
      _tts_voice_id = None
      llm_result = None

      # Arrival high-water mark: stamp synchronously (no awaits between the
      # read and the write) BEFORE the response-delay sleep, so any message
      # arriving during our pause is visible to our post-pause supersede
      # check — and vice versa. Every message that will run inference
      # stamps (regen/execute/reply_last fall through here too); gated
      # messages and pure !commands returned earlier and never stamp.
      _prior_hwm = _arrival_hwm_by_channel.get(ctx.channel_name)
      _my_arrival_seq = (_prior_hwm[0] if _prior_hwm is not None else 0) + 1
      _my_arrival_time = time.time()
      _arrival_hwm_by_channel[ctx.channel_name] = (_my_arrival_seq, _my_arrival_time)

      try:
        _is_voice_msg = getattr(message.flags, 'is_voice_message', False)

        if message.author.bot:
            # Bot-to-bot backoff (any channel): the first reply of a chain
            # waits 15-30s and every further exchange adds another 15-30s
            # (state.bot_reply_delay), so unattended loops slow down on their
            # own well before the hard stop (BOT_TO_BOT_MAX_EXCHANGES). The
            # chain count does not decay minute by minute (see state.py).
            # In auto mode the wait is capped at the channel's auto-mode delay
            # (context.bot_reply_wait); a re-roll skips it: that delay was the wait.
            if message.id not in state._auto_forced:
                _btb = state.bot_chain_count(ctx.channel_name)
                _bot_delay = bot_reply_wait(ctx, _btb)
                print(f"🐢 [{ctx.channel_name}] Exchange #{_btb + 1}: waiting "
                      f"{_bot_delay:.0f}s before answering {message.author.display_name}")
                await asyncio.sleep(_bot_delay)
        elif not _is_voice_msg and not _is_live_channel and config.MAX_RESPONSE_SECONDS > 0 and config.MAX_RESPONSE_SECONDS >= config.MIN_RESPONSE_SECONDS:
            await asyncio.sleep(random.uniform(config.MIN_RESPONSE_SECONDS, config.MAX_RESPONSE_SECONDS))

        # Social mode: don't talk over a human who is typing. Runs after the
        # delay (which is when a person is most likely to start typing) and
        # before any inference. Explicit commands and voice are exempt.
        _typing_timed_out = False
        if ctx.social_mode and not _regen_mode and not _is_live_channel and not _is_voice_msg:
            _typing_timed_out = not await wait_for_others_to_stop_typing(
                message.channel.id, ctx.channel_name)

        if message.author.bot:
            # Collect any further parts of this (multi-part) message that
            # arrived during the delay, waiting briefly if one is still
            # landing, then close the queue so later stragglers become context.
            if ctx.social_mode:
                _cont_parts = await collect_continuations(message.id)
                if _cont_parts:
                    print(f"🧩 [{ctx.channel_name}] Merged {len(_cont_parts)} continuation part(s) "
                          f"from {message.author.display_name} into one turn")

            # The gate ran BEFORE the delay. Re-check now whether this reply
            # is still wanted; if not, keep the message as context, hand back
            # the arrival high-water mark (same as the other abort paths), and
            # stay quiet.
            if not _regen_mode:
                _stale_reason = None
                _hwm_cur = _arrival_hwm_by_channel.get(ctx.channel_name)
                if ctx.social_mode and ctx.channel_name in state._auto_suspended:
                    _stale_reason = "stopped by !stop"
                elif ctx.social_mode and state._last_human_msg_ts_by_channel.get(ctx.channel_name, 0) > _my_arrival_time:
                    _stale_reason = "a human spoke during the delay"
                elif (state.bot_chain_count(ctx.channel_name) >= state.BOT_TO_BOT_MAX_EXCHANGES
                        and not ctx.auto_mode):
                    _stale_reason = "bot-to-bot chain cap reached during the delay"
                elif _typing_timed_out:
                    _stale_reason = "a human was still typing"
                elif ctx.social_mode and _hwm_cur is not None and _hwm_cur[0] != _my_arrival_seq:
                    # A newer message arrived while we waited; its handler
                    # sees this one in history, so it will do the answering.
                    _stale_reason = "superseded by a newer message"
                if _stale_reason:
                    print(f"⏭️ [{ctx.channel_name}] Message from {message.author.display_name} "
                          f"dropped — {_stale_reason}")
                    try:
                        _ctx_text = "\n".join(t for t in (
                            [build_context_text(message, client)]
                            + [build_context_text(p, client) for p in _cont_parts]) if t)
                        if _ctx_text:
                            save_message(ctx.db, ctx.channel_name, "user",
                                         _ctx_text, message.author.display_name)
                    except Exception as _e:
                        print(f"⚠️ Failed to save stale message for context: {_e}")
                    arm_auto_reroll(ctx, message)
                    _hwm_now = _arrival_hwm_by_channel.get(ctx.channel_name)
                    if _hwm_now is not None and _hwm_now[0] == _my_arrival_seq:
                        if _prior_hwm is not None:
                            _arrival_hwm_by_channel[ctx.channel_name] = _prior_hwm
                        else:
                            _arrival_hwm_by_channel.pop(ctx.channel_name, None)
                    return

        has_image_or_voice = _is_voice_msg or any(
            a.content_type and (a.content_type.startswith("image/") or a.content_type.startswith("audio/"))
            for a in message.attachments
        )

        # Regen media anchor: the Discord message ID of the most recent
        # media-bearing user turn in this channel, written at save time.
        # resolve_attachment_source fetches this exact message when a regen
        # needs to re-attach media — never a history scan.
        _media_discord_msg_id = get_channel_setting(
            ctx.db, ctx.channel_name, "last_media_discord_msg_id", None)
        attachment_source, _carried_prior = await resolve_attachment_source(
            message, _carry_prior_attachments, _media_discord_msg_id)
        # Oversized-attachment guard: judge the current turn (system block +
        # message text + every attachment's reported size) against the model's
        # context limit as if ALL history were scrolled out. If it cannot fit,
        # report to console + channel and abort BEFORE downloading anything,
        # saving anything, or calling the model — instead of silently
        # truncating the user's content later. The system block built here is
        # reused for the real prompt below.
        _pre_main_block = None
        if attachment_source.attachments:
            _pre_main_block, _ = build_llm_main_prompt(
                ctx.db, ctx.channel_name, memory_enabled=ctx.effective_memory,
                anchors_enabled=ctx.effective_anchors, social_mode=ctx.social_mode,
                companion_name=ctx.active_companion)
            try:
                check_current_turn_fits(
                    _pre_main_block, content, attachment_source.attachments,
                    ctx.current_context_limit, channel_key=ctx.channel_name,
                    is_voice_message=_is_voice_msg,
                    skip_text_attachments=_carried_prior,
                )
            except CurrentTurnTooLargeError as _too_big:
                print(f"🚫 [{ctx.channel_name}] {_too_big}")
                try:
                    await safe_send_chunked(message.channel, _too_big.format_user_message())
                except Exception:
                    pass
                # We stamped the arrival high-water mark above but will never
                # run inference — hand it back so an older in-flight message
                # is not falsely treated as superseded by this aborted one.
                _hwm_now = _arrival_hwm_by_channel.get(ctx.channel_name)
                if _hwm_now is not None and _hwm_now[0] == _my_arrival_seq:
                    if _prior_hwm is not None:
                        _arrival_hwm_by_channel[ctx.channel_name] = _prior_hwm
                    else:
                        _arrival_hwm_by_channel.pop(ctx.channel_name, None)
                return
        att_result = await process_attachments(
            attachment_source, message, carried_prior=_carried_prior)
        if att_result.should_return:
            return
        if ctx.social_mode and not _regen_mode:
            # Show the model names instead of raw <@id> tokens (the leading
            # mention of this bot was already stripped above).
            content = resolve_mentions(content, message, client)
        if _cont_parts:
            # Re-join the parts of a split message into the single turn it was.
            content = "\n".join(t for t in (
                [content] + [build_context_text(p, client) for p in _cont_parts]) if t)
        combined_content = build_combined_content(content, att_result.voice_transcription, att_result.text_attachment_content)

        # Voice message with nothing usable (STT failed/empty, no caption or
        # other content): don't run inference on bare history. The user was
        # already notified by process_attachments. Hand back the arrival
        # high-water mark (same as the oversized-attachment guard above).
        if (att_result.is_voice_message and not combined_content
                and not (att_result.image_attachments or att_result.audio_attachments
                         or att_result.video_attachments)):
            print(f"⚠️ [{ctx.channel_name}] voice message produced no usable transcript — skipping inference")
            _hwm_now = _arrival_hwm_by_channel.get(ctx.channel_name)
            if _hwm_now is not None and _hwm_now[0] == _my_arrival_seq:
                if _prior_hwm is not None:
                    _arrival_hwm_by_channel[ctx.channel_name] = _prior_hwm
                else:
                    _arrival_hwm_by_channel.pop(ctx.channel_name, None)
            return

        # --- Accumulate-until-activation mode (live voice text/image path) ---
        # When LIVE_VOICE_SEND_PHRASE is set and this message arrived in the
        # active live-voice text channel, suppress inference until a message
        # contains the phrase. Non-trigger messages are saved to DB as normal
        # user turns and return early; trigger messages strip the phrase and
        # fall through to the normal inference path below. When the phrase
        # is unset, this block is skipped entirely (existing behavior).
        if _is_live_channel and state.LIVEVOICE_SEND_PHRASE:
            _phrase_re = re.compile(r"\b" + re.escape(state.LIVEVOICE_SEND_PHRASE) + r"\b", re.IGNORECASE)
            if _phrase_re.search(combined_content):
                # Trigger — strip the phrase and proceed to inference.
                combined_content = re.sub(r"\s+", " ", _phrase_re.sub("", combined_content)).strip()
                print(f"[livevoice] SEND PHRASE triggered (text/image) "
                      f"stripped='{combined_content}'")
                # Fall through to normal inference path below (with stripped
                # combined_content). If combined_content is now empty, the
                # guards at the save/append below skip the empty turn.
            else:
                # No trigger — accumulate as a normal user turn, no inference.
                if has_image_or_voice:
                    _tags = []
                    if att_result.image_attachments:
                        _tags.append("[image]")
                    if att_result.audio_attachments:
                        _tags.append("[audio]")
                    _save_txt = (f"{combined_content} {' '.join(_tags)}"
                                 if combined_content else " ".join(_tags))
                else:
                    _save_txt = combined_content
                save_message(ctx.db, ctx.channel_name, "user",
                             _save_txt, message.author.display_name)
                if has_image_or_voice and _tags:
                    set_channel_setting(ctx.db, ctx.channel_name,
                                        "last_media_discord_msg_id",
                                        str(attachment_source.id))
                # Eagerly fetch image data URIs so they're available as visual
                # content when the trigger fires. Without this, accumulated
                # images would exist only as [image] text tags in DB history
                # and the model would never see them. Capped FIFO per channel
                # to bound memory/context cost.
                if att_result.image_attachments:
                    try:
                        _fetched = await asyncio.gather(
                            *[url_to_data_uri(a.url) for a in att_result.image_attachments],
                            return_exceptions=True,
                        )
                        _good = [u for u in _fetched if isinstance(u, str)]
                        if _good:
                            _acc = state._accumulated_images_by_channel[ctx.channel_name]
                            _acc.extend(_good)
                            _cap = state.LIVEVOICE_ACCUMULATED_IMAGES_MAX
                            if len(_acc) > _cap:
                                del _acc[:len(_acc) - _cap]
                                print(f"[livevoice] accumulated images capped to "
                                      f"{_cap} (FIFO drop) for {ctx.channel_name}")
                    except Exception as e:
                        print(f"⚠️ [livevoice] failed to accumulate images: {e}")
                # Reset idle watchdog so accumulation counts as activity
                # (parity with spoken utterances and the inference path below).
                _live._last_interaction_ts = time.time()
                return

        # Tracks the row id of the current user turn when it is saved to the
        # DB before prompt assembly (text path). Pass to build_trimmed_history
        # so the history load excludes rows with id >= this one — i.e. the
        # current turn itself (avoiding a duplicate with the append below)
        # and any message that arrived concurrently afterwards (preserving
        # correct ordering: each turn sees the conversation as-of its arrival).
        _latest_user_msg_id = None

        # In social mode, surface an `@[you]` marker to the LLM (and to saved
        # DB history) when the gate determined this user turn was addressed to
        # us directly. Without this, strip_leading_bot_mention would erase the
        # leading <@BOT_ID> token from the text the model sees, and the model
        # could misclassify the turn as overheard context (per the
        # _SOCIAL_MODE_INDICATOR rule #5) and decline to respond — see the
        # "@bot how are you today" silent-drop bug.
        # Interjected turns (random roll let an unaddressed message through)
        # get `@[interject]` instead, so the model knows it was handed an
        # optional floor rather than a direct request. Auto-replied turns
        # (we are the sender's lone counterpart) use `@[you]`.
        if ctx.social_mode and gate.addressed_to_bot and combined_content:
            _marked_content = f"@[you] {combined_content}"
        elif ctx.social_mode and gate.interjected and combined_content:
            _marked_content = f"@[interject] {combined_content}"
        else:
            _marked_content = combined_content

        # INPUT_KEEP_DATA / INPUT_TEMP_DATA: harvest the per-turn input
        # stream (input/<companion>/) ONCE, here — before the user-turn
        # save below and before history assembly, so the keep text can be
        # persisted ahead of the history load (its row id then sorts
        # under the before_id cutoff, landing it in this turn's payload
        # AND every future load). The temp text is stashed for the
        # ephemeral append later in the typing() block. Empty strings
        # (no events / no input dir / size violation) no-op both chunks;
        # on a size violation the files were already moved to errors/.
        # !noInputs channels skip the harvest entirely; eligible events
        # are channel-filtered inside process_input_stream, with the
        # companion's default input channel resolving <default> tags.
        if get_channel_setting(ctx.db, ctx.channel_name, "inputs_enabled", "1") != "0":
            _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = await process_input_stream(
                ctx.active_companion, ctx.channel_name,
                get_channel_setting(ctx.db, "_global", "default_input_channel"))
        else:
            _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = "", "", [], []
        if _input_keep_data:
            save_message(ctx.db, ctx.channel_name, "user", _input_keep_data, "system")

        # B9: video attachments are NOT part of has_image_or_voice (that flag also
        # drives the live-voice accumulate path), but a video turn is saved by the
        # multimodal block below — so the plain-text early save must skip it too,
        # otherwise a text+video message was stored twice.
        _has_any_media = has_image_or_voice or bool(att_result.video_attachments)
        if not _has_any_media and combined_content:
            if not (_regen_mode and not _regen_save_user):
                if not (_regen_mode and (att_result.image_attachments or att_result.audio_attachments or att_result.video_attachments)):
                    _latest_user_msg_id = save_message(ctx.db, ctx.channel_name, "user", _marked_content, message.author.display_name)
            if not _regen_mode and (not ctx.social_mode or gate.auto_reply):
                # (Social mode skips burst handling because several authors
                # may each deserve their own reply — except auto-reply turns,
                # which by definition involve a single human counterpart, so
                # a rapid burst from them is consolidated into one reply.)
                # Unconditional post-pause supersede gate — checked no matter
                # what, typing or not. If any message stamped the arrival
                # HWM after ours, that message's inference will see this
                # turn in its history load (we saved above), so this handler
                # is permanently superseded.
                _cur_hwm = _arrival_hwm_by_channel.get(ctx.channel_name)
                if _cur_hwm is None or _cur_hwm[0] != _my_arrival_seq:
                    print(f"⏭️ [{ctx.channel_name}] Message from {message.author.display_name} "
                          f"dropped — superseded by a newer message")
                    return
                # Newest arrival: take ownership of the pending-turn flag.
                # The overwrite is deliberate — an older deferred handler
                # that owned the flag before we arrived aborts at its own
                # recheck via its HWM gate. Without the overwrite, both
                # would orphan the burst.
                state.NEEDS_INFERENCE[ctx.channel_name] = _latest_user_msg_id
                _typing_now = state._is_anyone_typing(message.channel.id, time.time())
                _burst = (_prior_hwm is not None
                          and (time.time() - _prior_hwm[1]) < TYPING_DEFER_BURST_SECONDS)
                if _typing_now or _burst:
                    _reason = "typing detected" if _typing_now else "channel burst"
                    print(f"⏳ [{ctx.channel_name}] {_reason} — deferring decision for "
                          f"{TYPING_DEFER_RECHECK_SECONDS}s (pending turn id={_latest_user_msg_id})")
                    await asyncio.sleep(TYPING_DEFER_RECHECK_SECONDS)
                    if state._is_anyone_typing(message.channel.id, time.time()):
                        print(f"⏭️ [{ctx.channel_name}] Message from {message.author.display_name} "
                              f"dropped — still typing after defer")
                        return
                    _cur_hwm = _arrival_hwm_by_channel.get(ctx.channel_name)
                    if _cur_hwm is None or _cur_hwm[0] != _my_arrival_seq:
                        print(f"⏭️ [{ctx.channel_name}] Message from {message.author.display_name} "
                              f"dropped — superseded by a newer message during defer")
                        return
                    if state.NEEDS_INFERENCE.get(ctx.channel_name) != _latest_user_msg_id:
                        print(f"⏭️ [{ctx.channel_name}] Message from {message.author.display_name} "
                              f"dropped — pending turn consumed by another inference")
                        return
                    print(f"✅ [{ctx.channel_name}] Conditions cleared after defer — processing pending message")

        # Commit point: consume the pending-turn flag synchronously adjacent
        # to the decision above (no awaits between). This handler's inference
        # reads channel history and therefore subsumes any unprocessed turn(s).
        state.NEEDS_INFERENCE.pop(ctx.channel_name, None)
        # Our own "typing…" indicator. Its start time decides which bots yield
        # to us (state._is_other_typing); the pre-send check switches it off
        # while we are held back for someone else.
        _own_typing = PausableTyping(message.channel)
        async with _own_typing:

          # Reuse the block built for the oversized-attachment guard when there
          # was one (same inputs, moments apart); otherwise build it now.
          main_block = _pre_main_block if _pre_main_block is not None else build_llm_main_prompt(
              ctx.db, ctx.channel_name, memory_enabled=ctx.effective_memory,
              anchors_enabled=ctx.effective_anchors, social_mode=ctx.social_mode,
              companion_name=ctx.active_companion)[0]
          history = build_trimmed_history_for_payload(
              ctx.db, ctx.channel_name, main_block, context_limit=ctx.current_context_limit,
              channel_key=ctx.channel_name, model=ctx.current_text_model,
              before_id=_latest_user_msg_id,
          )
          _history_end_idx = len(history)
          full_messages = compose_full_messages(main_block, history)
          # What the model has seen: the history above stops before our own
          # saved turn (text path) or runs to the newest row (media path,
          # where the turn is saved later). Rows past this id that aren't
          # ours arrived while we were preparing the reply.
          _trigger_row_id = _latest_user_msg_id
          _unseen_after_id = (_latest_user_msg_id if _latest_user_msg_id is not None
                              else get_max_message_id(ctx.db, ctx.channel_name))

          # Inject accumulated images (accumulate-until-activation mode) as a
          # separate user message BEFORE the trigger turn, so the model sees
          # them in chronological order. Popped (consumed once) so subsequent
          # triggers don't re-send the same batch. No-op outside accumulate mode
          # or when no images were accumulated.
          _acc_imgs = state._accumulated_images_by_channel.pop(ctx.channel_name, [])
          if _acc_imgs:
              _blocks = [{"type": "text", "text":
                  "[The following images were shared earlier in this session, "
                  "in chronological order. They correspond to the [image] tags "
                  "in the conversation history above.]"}]
              for _uri in _acc_imgs:
                  _blocks.append({"type": "image_url", "image_url": {"url": _uri}})
              full_messages.append({"role": "user", "content": _blocks})

          now = local_now()
          day_name = now.strftime("%A")
          time_str = now.strftime("%I:%M %p").lstrip("0")
          date_str = now.strftime("%B %d, %Y")
          _mode_tag = build_voice_mode_tag(
              "live" if _is_live_channel
              else "ptt" if att_result.is_voice_message
              else None,
              channel_key=ctx.channel_name, db=ctx.db)

          # INPUT_TEMP_DATA: raw data harvested by process_input_stream()
          # earlier in this turn (before history assembly), appended as its
          # own user turn AS-IS — the context_out file is already a finished
          # prompt section (hedge line + per-group labeled fences built by
          # build_context_output), so no wrapper is applied here. NEVER
          # persisted to the messages table — it exists in this request's
          # payload only; future turns re-read just the model's inference of
          # it from saved history (same lifecycle semantics as the search
          # block below). No-op when the input stream produced nothing.
          if _input_temp_data or _input_keep_images or _input_temp_images:
              # Images (keep + temp) are ephemeral payload content only — never persisted.
              full_messages.append({
                  "role": "user", "content": build_input_stream_content(
                      _input_temp_data, [*_input_keep_images, *_input_temp_images])
              })

          # !reply has no text of its own ("!reply"), so search on the message
          # being replied to instead.
          _search_text = combined_content
          if _reply_reference is not None:
              _search_text = build_context_text(_reply_reference, client) or combined_content
          full_messages = await inject_search_context(full_messages, _search_text, ctx, state.SEARCH_REFERENCES_MODE)

          _user_turn_idx = len(full_messages)

          if _regen_mode and not _regen_save_user:
              if _reply_reference is not None:
                  # !reply: the target message sits in history as an UNMARKED
                  # (overheard) turn, which the social-mode prompt tells the
                  # model not to answer. Say explicitly, for this request only
                  # (never saved), which message to answer and that it counts
                  # as addressed to us.
                  _target_name = _reply_reference.author.display_name
                  _target_text = (build_context_text(_reply_reference, client) or "")[:1500]
                  full_messages.append({
                      "role": "user",
                      "content": (f"({time_str} {day_name} {date_str}){_mode_tag}:system: [The channel owner "
                                  f"used !reply. Reply directly to this message from {_target_name} and treat "
                                  f"it as addressed to you (`@[you]`): \"{_target_text}\"]")
                  })
          else:
              if att_result.image_attachments or att_result.audio_attachments or att_result.video_attachments:
                  user_content, image_data_uris, video_urls, save_text = await build_multimodal_user_content(
                      att_result, _marked_content, message.author.display_name,
                      time_str, day_name, date_str, mode_tag=_mode_tag,
                  )
                  # Store only a POINTER to the media-bearing message — not
                  # the base64 payloads. The <createimage>/<createvideo
                  # use="reference"> handlers refetch this message on demand
                  # (fresh signed CDN URLs) via attachments.resolve_reference_media,
                  # so nothing sizeable stays resident between turns.
                  # attachment_source is the live message (or the prior media
                  # message on a regen), so the pointer always targets where
                  # the media actually lives.
                  if att_result.image_attachments:
                      state._reference_image_msg_by_channel[ctx.channel_name] = (
                          attachment_source.channel.id, attachment_source.id)
                  if att_result.video_attachments:
                      state._reference_video_msg_by_channel[ctx.channel_name] = (
                          attachment_source.channel.id, attachment_source.id)
                  full_messages.append({
                      "role": "user", "content": user_content
                  })
                  _trigger_row_id = save_message(
                      ctx.db, ctx.channel_name, "user",
                      save_text,
                      message.author.display_name
                  )
                  # Record the regen media anchor for this channel: the
                  # exact Discord message that carried this turn's media.
                  # attachment_source is the live message on normal turns and
                  # the fetched prior message on media-carrying regens — so
                  # the anchor always points at where the media actually
                  # lives, never at the !regen command itself.
                  set_channel_setting(
                      ctx.db, ctx.channel_name,
                      "last_media_discord_msg_id", str(attachment_source.id),
                  )
              else:
                  if combined_content:
                      if att_result.is_voice_message:
                          # Push-to-talk: the clip was transcribed to text, so no
                          # attachment reaches the multimodal branch above and the
                          # early text save is skipped for voice messages — persist
                          # the transcript here (plain, same as the text path).
                          # History was already loaded above, so this row can't
                          # duplicate into the current payload.
                          save_message(ctx.db, ctx.channel_name, "user",
                                       _marked_content, message.author.display_name)
                      full_messages.append({
                          "role": "user",
                          "content": f"({time_str} {day_name} {date_str}){_mode_tag}:{message.author.display_name}: {_marked_content}"
                      })

          # !reminder: every n turns, prefix the periodic reminder onto the
          # user turn appended above (payload only — the DB row is saved from
          # separate text). Regens (!regen/!reply/!execute) neither count nor
          # inject, and neither does a turn with no user message.
          if not _regen_mode and len(full_messages) > _user_turn_idx:
              apply_reminder_to_user_turn(full_messages, _user_turn_idx, ctx.db, ctx.channel_name)

          # Pre-flight context enforcement. build_trimmed_history_for_payload
          # sized the history budget BEFORE the current user turn, search
          # context, INPUT_TEMP_DATA, and accumulated images were appended —
          # none of which were budgeted — and estimator drift can push even
          # the trimmed history past the endpoint's real limit. Re-trim the
          # FINAL assembled payload (FIFO over DB history; ephemeral-content
          # clipping safety net). If even that cannot fit the payload, the
          # retrim raises PayloadCannotFitError rather than truncating the
          # user's own content — handled below with a visible error.
          _pre_flight_idx = _history_end_idx
          _history_end_idx = retrim_history_for_tool_round(
              full_messages, _history_end_idx, ctx.current_context_limit,
              ctx.channel_name, ctx.current_text_model,
          )
          if _history_end_idx < _pre_flight_idx:
              print(f"✂️ [{ctx.channel_name}] Pre-flight context trim: dropped "
                    f"{_pre_flight_idx - _history_end_idx} history message(s) to fit "
                    f"the {ctx.current_context_limit:,}-token limit")

          # Reset idle counters only now that we are committed to a genuine LLM
          # response. (Pure !commands, gated/dropped messages, and "someone is
          # typing" drops return earlier and intentionally do NOT reset.)
          idle.reset_idle_counters_for_companion(ctx.active_companion, source="user_message")

          # Which message the reply should be a native Discord reply to. !reply
          # targets the message above the command (so another bot that only
          # answers direct replies picks it up); social/direct-replies mode
          # targets the triggering message, except auto-replied 1:1 turns.
          # A one-shot ReplyRef is shared by every send path (text flushed
          # ahead of a directive, tool-round text, the final text) so the
          # FIRST text actually posted carries it — not just the last send.
          if _reply_reference is not None:
              _ref_target = _reply_reference
          elif (config.DIRECT_REPLIES_ONLY or ctx.social_mode) and not gate.auto_reply:
              _ref_target = message
          else:
              _ref_target = None
          _reply_ref = ReplyRef(_ref_target)

          # Social mode: one more typing check after the model has answered,
          # right before anything is sent (someone may have started typing,
          # or posted, while we were generating). See llm_loop.run_llm_loop.
          _presend_check = None
          if ctx.social_mode and not _regen_mode and not _is_live_channel and not att_result.is_voice_message:
              async def _presend_check(can_regen):
                  if message.author.bot:
                      await asyncio.sleep(random.uniform(state.BOT_PRESEND_JITTER_MIN,
                                                         state.BOT_PRESEND_JITTER_MAX))
                  _quiet = await wait_for_others_to_stop_typing(
                      message.channel.id, ctx.channel_name, typing_ctl=_own_typing)
                  _new_rows = get_recent_messages(
                      ctx.db, ctx.channel_name, after_id=_unseen_after_id,
                      exclude_ids=(_trigger_row_id,))
                  if message.author.bot:
                      # A reply to a bot is optional: step aside rather than
                      # talk over anyone or answer a conversation that moved on.
                      if ctx.channel_name in state._auto_suspended:
                          return ("drop", "stopped by !stop", None)
                      if not _quiet:
                          return ("drop", "someone was still typing", None)
                      if state._last_human_msg_ts_by_channel.get(ctx.channel_name, 0) > _my_arrival_time:
                          return ("drop", "a human spoke while I was composing", None)
                      if (state.bot_chain_count(ctx.channel_name) >= state.BOT_TO_BOT_MAX_EXCHANGES
                              and not ctx.auto_mode):
                          return ("drop", "bot-to-bot chain cap reached", None)
                      if _new_rows:
                          return ("drop", "new messages arrived while I was composing", None)
                      return ("send", "", None)
                  # A human is waiting: always answer, but write the reply
                  # again (once) if the conversation moved while we composed it.
                  if _new_rows and can_regen:
                      _now = local_now()
                      _digest = "\n".join(r["content"] for r in _new_rows)[:3000]
                      return ("regen", "", {
                          "role": "user",
                          "content": (f"({_now.strftime('%I:%M %p').lstrip('0')} {_now.strftime('%A')} "
                                      f"{_now.strftime('%B %d, %Y')}):system: [New messages arrived in the "
                                      f"channel while you were preparing your reply. Take them into account "
                                      f"and write your reply again, still answering the turn that triggered "
                                      f"this one. Do not mention this note.\n{_digest}]")
                      })
                  return ("send", "", None)

          llm_result = await run_llm_loop(
              full_messages, ctx, message, (att_result.is_voice_message or _is_live_channel),
              state._reference_image_msg_by_channel, _consecutive_reacts_by_channel, client,
              history_end_idx=_history_end_idx,
              reference_video_msgs_by_channel=state._reference_video_msg_by_channel,
              reply_ref=_reply_ref,
              presend_check=_presend_check,
          )

          if llm_result.dropped_reason:
              print(f"⏭️ [{ctx.channel_name}] Reply to {message.author.display_name} dropped before "
                    f"sending — {llm_result.dropped_reason} (message kept as context)")
              arm_auto_reroll(ctx, message)
              _hwm_now = _arrival_hwm_by_channel.get(ctx.channel_name)
              if _hwm_now is not None and _hwm_now[0] == _my_arrival_seq:
                  if _prior_hwm is not None:
                      _arrival_hwm_by_channel[ctx.channel_name] = _prior_hwm
                  else:
                      _arrival_hwm_by_channel.pop(ctx.channel_name, None)
              return

          # The cooldown and bot-to-bot counters only meter bot-triggered
          # replies; human conversation never counts against them.
          if message.author.bot:
              state.bot_chain_bump(ctx.channel_name)
              if ctx.social_mode:
                  state._bot_cooldown_by_channel[ctx.channel_name] += 1

          pending_saves = llm_result.pending_saves

          save_history(pending_saves, llm_result.response_text, ctx.db, ctx.channel_name)

          # Occasional social-mode @mention: sometimes prepend a real mention
          # of the triggering author so they get an actual ping. Mutates
          # display_text only — saved history uses response_text, so the
          # token never reaches the DB. Skips command paths (!regen/!reply/
          # !execute -> _regen_mode), tool-round replies (display_text is
          # empty; their text was already sent from llm_loop), and
          # live-voice channels (TTS would speak the raw token). Bot authors
          # are included deliberately — the ping triggers the other bot,
          # backstopped by BOT_TO_BOT_MAX_EXCHANGES.
          if (ctx.social_mode
                  and not _regen_mode
                  and not gate.auto_reply
                  and not _is_live_channel
                  and llm_result.display_text
                  and random.randint(1, SOCIAL_MODE_MENTION_ODDS) == round(SOCIAL_MODE_MENTION_ODDS / 2)):
              llm_result.display_text = f"<@{message.author.id}> " + llm_result.display_text

          # Uses the reference only if no earlier send already consumed it.
          await safe_send_chunked(message.channel, llm_result.display_text, **reply_kwargs(_reply_ref))

          _tts_text = llm_result.tts_text
          _tts_voice_id = llm_result.tts_voice_id

          # Fire the anchored-memory review AFTER the main response has been
          # saved to the DB, so the review turns are appended in correct
          # chronological order (main assistant turn first, then the review
          # prompt/response). This fires for every successful journal write —
          # !updateJournal, organic <autojournal>/<permjournal> in chat, etc.
          if llm_result.had_journal_write:
              from .anchor_review import run_anchor_review
              await run_anchor_review(
                  ctx, message.channel,
                  prior_response_text=llm_result.response_text,
                  send_func=safe_send,
              )

      except discord.errors.DiscordServerError as e:
          print(f"⚠️ Discord server error: {e}")
          try:
              await message.channel.send(
                  "*⚠️ Discord is having issues right now (503). Your message was received but I couldn't respond. Please try again in a moment.*"
              )
          except Exception:
              pass
      except aiohttp.ClientError as e:
          print(f"⚠️ Network error: {e}")
          try:
              await message.channel.send(
                  "*⚠️ A network error occurred while processing your message. Please try again in a moment.*"
              )
          except Exception:
              pass
      except SystemBlockOversizedError as e:
          print(f"🚫 [{ctx.channel_name}] {e}")
          try:
              await safe_send_chunked(message.channel, e.format_user_message())
          except Exception:
              pass
      except PayloadCannotFitError:
          # The assembled payload (system + current turn + any injected
          # context) exceeds the window even after trimming all history and
          # all clippable ephemeral content. Nothing was sent and nothing
          # further is saved — visible failure instead of truncating the
          # user's own content.
          print(f"🚫 [{ctx.channel_name}] Assembled payload cannot fit the model's "
                f"context window even after trimming.")
          try:
              await safe_send_chunked(message.channel, _context_overflow_user_message())
          except Exception:
              pass
      except Exception as e:
          print(f"⚠️ Unexpected error in message handler: {e}")
          traceback.print_exc()
          try:
              await message.channel.send(
                  "*⚠️ Something went wrong while processing your message. Please try again.*"
              )
          except Exception:
              pass
      finally:
          flush_pending_saves(pending_saves, ctx.db, ctx.channel_name)

      if (llm_result is not None and _is_live_channel
              and _live is not None and _live.is_active()):
          # Q2: deliver the reply as a voice reply through the active live
          # session. The text reply was already posted above (display_text +
          # per-round tool output via run_llm_loop); here we add the TTS
          # transcript, the .mp3 attachment, and playback through the live
          # session's voice client — mirroring a spoken live-voice reply.
          # Also reset the idle-timeout watchdog so a text/image exchange
          # counts as activity (parity with spoken utterances, which reset
          # it in _on_utterance_ready_threadsafe).
          _live._last_interaction_ts = time.time()
          _lv_tts_text = ("\n\n".join(llm_result.voice_text_parts)
                           if llm_result.voice_text_parts
                           else llm_result.display_text)
          if _lv_tts_text:
              # The text reply was already posted above; show a "typing..."
              # indicator in the channel while the TTS audio downloads and
              # converts, turning off the moment playback starts.
              async with TTSTypingIndicator(message.channel) as _lv_typing:
                  try:
                      _audio = await text_to_speech(_lv_tts_text, voice_id=llm_result.tts_voice_id, model=ctx.current_tts_model)
                  except ElevenLabsError as _e:
                      print(f"⚠️ [livevoice] Voice TTS failed: {_e.detail or _e}")

                      try:
                          await message.channel.send(f"*🎙️ Voice unavailable: {_e.friendly}.*")
                      except Exception:
                          pass
                  else:
                      if _audio:
                          try:
                              _file = discord.File(io.BytesIO(_audio), filename="response.mp3")
                              await message.channel.send(file=_file)
                          except Exception as _e:
                              print(f"⚠️ [livevoice] TTS mp3 upload failed: {_e}")
                          # Reset before playback so only a barge-in during THIS
                          # reply's audio is attributed to it.
                          _live._was_interrupted = False
                          await _live.play_audio_bytes(_audio, on_play_start=_lv_typing.stop)
                          if _live._was_interrupted:
                              # User spoke over this reply's audio (sink stopped
                              # the player). Consume the flag and record it so the
                              # model knows the audio may not have been fully heard
                              # (parity with the spoken path's interrupted marker).
                              _live._was_interrupted = False
                              try:
                                  _now = local_now()
                                  _ts = (f"{_now.strftime('%I:%M %p').lstrip('0')} "
                                         f"{_now.strftime('%A')} {_now.strftime('%B %d, %Y')}")
                                  save_message(
                                      ctx.db, ctx.channel_name, "system",
                                      f"{_ts}: [Your previous response was interrupted during voice "
                                      "playback — the user began speaking before you finished. "
                                      "The user may not have heard the full response.]")
                              except Exception as _e:
                                  print(f"⚠️ [livevoice] failed to save interrupted marker: {_e}")
      else:
          await handle_tts(_tts_text, _tts_voice_id, message, tts_model=ctx.current_tts_model)
    finally:
      state._continuations_by_root.pop(message.id, None)
      state.ON_MESSAGE_IN_FLIGHT.discard(ctx.channel_name)

# ============================================
# START
# ============================================
if __name__ == "__main__":
    if not config.DISCORD_TOKEN or not provider._api_key():
        print(f"Add DISCORD_TOKEN and your {provider.provider_name()} API key!")
    else:
        client.run(config.DISCORD_TOKEN)
