# ============================================
# Alcove — state.py
# Shared mutable runtime state extracted from main.py to break
# circular imports between main ↔ idle and main ↔ commands.
# This module must NOT import any other alcove module.
# ============================================

import random
import threading
import time
from collections import defaultdict

import config

# --- Config-derived defaults (some mutable at runtime) ---

MEMORY_ENABLED = config.MEMORY_ENABLED

LIVE_JOURNAL_PROMPT = config.LIVE_JOURNAL_PROMPT
LIVE_JOURNAL_PERM_PROMPT = config.LIVE_JOURNAL_PERM_PROMPT

SEARCH_REFERENCES_MODE = 2  # 1 = semantic expansion, 2 = vector search (ChromaDB)
SEARCH_REFERENCES_CHUNK_SIZE = 2000  # chars per chunk for vector search embedding

# Hard cap on the combined byte size of the input-stream context output
# files (context_temp_*.txt + context_keep_*.txt) per turn, enforced by
# input_streams.process_input_stream. On violation the files are moved
# to the errors/ archive and both chunks no-op for that turn.
INPUT_STREAM_MAX_TOTAL_BYTES = config.INPUT_STREAM_MAX_TOTAL_BYTES

# Raw-byte budget for all input-stream images across all events in one turn
# (see input_streams.build_context_output). Over-budget images are omitted;
# their event text is still delivered. Older config.py files may lack this
# key, so fall back to the default.
INPUT_STREAM_MAX_IMAGE_BYTES = getattr(config, "INPUT_STREAM_MAX_IMAGE_BYTES", 8 * 1024 * 1024)

IDLE_NOTE_TRIGGER_MIN_MINUTES = 0
IDLE_NOTE_TRIGGER_ALLOW_HOUR_START = 8
IDLE_NOTE_TRIGGER_ALLOW_HOUR_STOP = 22
IDLE_NOTE_TRIGGER_PROMPT = (
    "Time passes. If you would like, you can write me a little random love note "
    "and slip it into our default chat. What do you want to say? Write the love "
    "note as your response here."
)

LIVEVOICE_SILENCE_MS = 1500
LIVEVOICE_IDLE_TIMEOUT_MIN = 30
LIVEVOICE_SINGLE_USER = True
# Inactivity timeout for push-to-talk (!join) voice mode. Mirrors
# LIVEVOICE_IDLE_TIMEOUT_MIN above, which governs live voice mode. After this
# many minutes without a successful TTS playback (i.e. no voice replies), the
# bot auto-disconnects from the voice channel.
LIVEVOICE_INACTIVITY_TIMEOUT_MIN = 30
LIVEVOICE_SEND_PHRASE = getattr(config, "LIVE_VOICE_SEND_PHRASE", "")
LIVEVOICE_MIN_UTTERANCE_MS = getattr(config, "LIVE_VOICE_MIN_UTTERANCE_MS", 1000)

# --- Random Thoughts feature (experimental; see main.py experimental section) ---
# Defaults live here so both main.py and idle.py can read them without a circular
# import. main.py's experimental block sets these at import time.
RANDOM_THOUGHTS_ENABLED = True
RANDOM_THOUGHT_MAX_ROLL = 6
RANDOM_THOUGHT_MAX_WORDS = 200
RANDOM_THOUGHT_TRIGGER_MIN_MINUTES = 2
RANDOM_THOUGHT_TRIGGER_MAX_MINUTES = 5

# --- Runtime state ---

# Per-channel list of user-loaded "speciality" text files (via !load).
DYNAMIC_CONTEXT_FILE_LOCATIONS = {}

# Per-channel pointer to the last image-bearing Discord message,
# (channel_id, message_id). <createimage use="reference"> refetches this
# message ON DEMAND and re-downloads its image attachments as fresh data
# URIs (attachments.resolve_reference_media) — instead of keeping the base64
# payloads resident in RAM for the process lifetime. In-memory only (does not
# survive a restart, by design); replaced by each new image-bearing turn;
# popped by !clear; rekeyed by !channelRename.
_reference_image_msg_by_channel = {}

# Same, for the last video-bearing message: <createvideo use="reference">
# refetches it and passes each video attachment's FRESH signed CDN URL to the
# generation provider. Discord re-signs attachment URLs on every fetch, so
# the pointer never goes stale the way a stored (expiring) URL would.
_reference_video_msg_by_channel = {}

# Per-channel accumulated image data URIs (accumulate-until-activation mode).
# Eagerly fetched when a non-trigger image message arrives during accumulation;
# injected as visual content into the trigger message's prompt so the model
# can see all images shared during the session, not just the trigger's batch.
# Capped at LIVEVOICE_ACCUMULATED_IMAGES_MAX per channel (FIFO drop) to bound
# memory and context-window cost.
LIVEVOICE_ACCUMULATED_IMAGES_MAX = 5
_accumulated_images_by_channel = defaultdict(list)

# Per-channel turn counter for the !reminder feature. In-memory only (resets
# on restart; the reminder interval/text themselves are persisted channel
# settings). See llm_prompt_builder.apply_reminder_to_user_turn.
_reminder_counter_by_channel = defaultdict(int)

# Per-channel bot cooldown counter (social mode feature).
# After SOCIAL_MODE_COOLDOWN_MAX consecutive bot-authored responses, further
# bot messages are dropped (context still saved) until the counter decays
# (bot_cooldown_tick_task decrements by 2 every minute).
SOCIAL_MODE_COOLDOWN_MAX = 10
_bot_cooldown_by_channel = defaultdict(int)

# Per-channel consecutive bot-to-bot reply counter (any channel).
# Incremented when our bot replies to a bot; reset to 0 on any human message,
# or lazily after BOT_CHAIN_IDLE_RESET_SECONDS of silence in the chain (see
# bot_chain_count). It does NOT decay minute by minute: a steady back-and-forth
# at ~1 exchange/minute used to cancel the decay and keep the count near zero,
# so the delays never grew and the cap was never reached. After
# BOT_TO_BOT_MAX_EXCHANGES replies, further bot-to-bot messages are dropped
# (context still saved) until a human intervenes or the chain goes idle.
BOT_TO_BOT_MAX_EXCHANGES = 5
BOT_CHAIN_IDLE_RESET_SECONDS = 900
_bot_to_bot_counter_by_channel = defaultdict(int)
_bot_to_bot_last_ts_by_channel = {}

# Delay before answering a message written by another bot. The first reply of
# a back-and-forth waits BOT_REPLY_DELAY_MIN..MAX seconds; each further reply
# in the same chain adds another random MIN..MAX on top (so exchange n waits
# the sum of n draws), bounded by BOT_REPLY_DELAY_CAP as a backstop.
BOT_REPLY_DELAY_MIN = 15
BOT_REPLY_DELAY_MAX = 30
BOT_REPLY_DELAY_CAP = 300

# Social mode only. Odds that an unaddressed message written by a BOT gets an
# interjected reply (1 in N); humans use main.INTERJECTED_REPLIES_ODDS. Unlike
# the human odds this is not halved when the message addresses someone else.
BOT_INTERJECT_ODDS = 2

# Social mode only. Chance of answering a bot-written message, indexed by the
# number of bot-to-bot replies already made in the chain (exchange 1 = 100%,
# 2 = 50%, ...). Applies to addressed messages and interjections alike (the
# two rolls multiply). BOT_TO_BOT_MAX_EXCHANGES remains the hard stop.
BOT_REPLY_CHANCE_BY_EXCHANGE = (1.0, 0.5, 0.25, 0.125, 0.0625)


def bot_reply_chance(chain_count):
    """Probability of replying to a bot as the chain_count+1'th exchange."""
    if chain_count < 0:
        return 1.0
    if chain_count >= len(BOT_REPLY_CHANCE_BY_EXCHANGE):
        return 0.0
    return BOT_REPLY_CHANCE_BY_EXCHANGE[chain_count]


def bot_chain_count(channel_name):
    """Consecutive bot-to-bot replies in this channel, applying the idle reset."""
    last = _bot_to_bot_last_ts_by_channel.get(channel_name)
    if last is not None and time.time() - last > BOT_CHAIN_IDLE_RESET_SECONDS:
        bot_chain_reset(channel_name)
    return _bot_to_bot_counter_by_channel.get(channel_name, 0)


def bot_chain_bump(channel_name):
    """Record one more bot-to-bot reply."""
    bot_chain_count(channel_name)  # apply idle reset first
    _bot_to_bot_counter_by_channel[channel_name] += 1
    _bot_to_bot_last_ts_by_channel[channel_name] = time.time()


def bot_chain_reset(channel_name):
    _bot_to_bot_counter_by_channel.pop(channel_name, None)
    _bot_to_bot_last_ts_by_channel.pop(channel_name, None)


def bot_reply_delay(chain_count):
    """Seconds to wait before replying to a bot, given prior exchanges."""
    total = sum(random.uniform(BOT_REPLY_DELAY_MIN, BOT_REPLY_DELAY_MAX)
                for _ in range(chain_count + 1))
    return min(total, BOT_REPLY_DELAY_CAP)

# Per-channel epoch time of the most recent human message seen by the gate in
# a social-mode channel. A bot-to-bot reply that finishes its delay and finds
# a newer human message than its own arrival is stale and gets dropped.
_last_human_msg_ts_by_channel = {}

# Multi-part message coalescing (social mode). Discord splits any bot reply
# over 2000 chars into several separate messages, and the receiver sees each
# part as an independent message. A message is treated as a CONTINUATION of the
# previous one when it is from the same bot/webhook, arrives within
# CONTINUATION_MAX_GAP_SECONDS, and the previous part was at least
# CONTINUATION_MIN_PREV_CHARS long (splitters break near the size limit, so
# short messages are never merged). Works for any bot, not just Alcove.
CONTINUATION_MIN_PREV_CHARS = 1000
CONTINUATION_MAX_GAP_SECONDS = 8
# Before replying, wait until no new part has arrived for SETTLE seconds
# (bounded by MAX_EXTRA) so a slowly-posting bot isn't answered mid-message.
CONTINUATION_SETTLE_SECONDS = 1.5
CONTINUATION_SETTLE_MAX_EXTRA_SECONDS = 6

# channel -> record of the latest message the gate saw from a bot/webhook:
# {author_id, root_id, ts (discord created_at epoch), length, fate}.
# fate is "processed" (the root part is being answered) or "context" (it was
# only saved as overheard context). Dropped as soon as anyone else speaks.
_last_bot_msg_by_channel = {}

# --- !autoMode / !stop (social mode only; hidden commands) ---
# While a channel is in auto mode, a bot message gets one flat roll
# (AUTO_REROLL_CHANCE) instead of the exchange schedule, and the 5-exchange
# cap is off. A bot message that did not get a reply is re-rolled every
# AUTO_DEFAULT_DELAY seconds (or the channel's delay +/- AUTO_DELAY_JITTER)
# for as long as it is still the last message in the channel.
AUTO_REROLL_CHANCE = 0.5
AUTO_DEFAULT_DELAY = (55, 65)
AUTO_DELAY_JITTER = 5
AUTO_DELAY_FLOOR = 5
AUTO_TICK_SECONDS = 5
# channel_name -> {"message": discord.Message, "next_at": epoch} (in memory only)
_auto_pending = {}
# message ids currently being re-dispatched by the re-roll (the roll was won
# already; the gate must not roll again or apply the exchange cap)
_auto_forced = set()
# Channels where !stop is in effect: no reply to bots until the next human
# prompt (lifted in context.check_gating). Not persisted: a restart clears it.
_auto_suspended = set()
# channel.id -> (message id, author id, author is US). Updated for EVERY
# message seen, including our own, so the re-roll can tell whether we spoke
# last. The matching message object (the one a re-roll answers, human or bot)
# is kept in _last_message_obj_by_channel_id.
_last_message_by_channel_id = {}
_last_message_obj_by_channel_id = {}
# Set by main.py: coroutine that runs a message through the normal on_message
# pipeline. Lets idle.py trigger a reply without importing main.
auto_dispatch = None

# root message id -> {"parts": [Message, ...], "closed": bool, "last_ts": monotonic}
# Continuation parts absorbed into an in-flight reply; drained and closed by
# the root's handler after its backoff delay.
_continuations_by_root = {}

# Quiet-window minutes for the social-mode lone-counterpart auto-reply.
# Mirrored from main.SOCIAL_AUTO_REPLY_QUIET_MINUTES (0 = disabled) so
# commands.py can describe the behavior without importing main.
SOCIAL_AUTO_REPLY_QUIET_MINUTES = 0

# Active LiveVoiceSession (set by commands.py on !joinLive, cleared on !leave).
LIVE_VOICE_SESSION = None

# Last channel that had an interaction (set by llm_loop.py and idle.py).
LAST_INTERACTION_CHANNEL = None

# Per-channel flag: True iff the most recent user-driven assistant reply
# in this channel was spoken via TTS (i.e. the user sent a voice message
# and the bot was connected to a voice channel at reply time). Read by
# idle._run_random_thought_prompt to decide whether to also speak the
# random-thought follow-up via TTS.
LAST_REPLY_WAS_VOICE_BY_CHANNEL = {}

# --- Typing detection (shared between main.py and idle.py to avoid a circular import) ---
# channel_id -> {user_id: timestamp (seconds since epoch)}.
_active_typers = {}

def _is_anyone_typing(channel_id, current_time):
    """Prune stale typers (>10s old) and return True if anyone is still typing in the channel."""
    if channel_id not in _active_typers:
        return False
    _active_typers[channel_id] = {
        uid: ts for uid, ts in _active_typers[channel_id].items()
        if current_time - ts < 10
    }
    return len(_active_typers[channel_id]) > 0

# Social mode: before answering (and again just before sending), wait for others
# (humans and bots) to stop typing. Polls every
# SOCIAL_TYPING_POLL_SECONDS for up to SOCIAL_TYPING_MAX_WAIT_SECONDS; typing
# must stay absent for SOCIAL_TYPING_QUIET_POLLS consecutive polls (Discord's
# typing signal flickers between its ~8-10s re-sends). On timeout, replies to
# bots are dropped (the chain pauses) while replies to humans go ahead.
SOCIAL_TYPING_POLL_SECONDS = 2
SOCIAL_TYPING_MAX_WAIT_SECONDS = 45
SOCIAL_TYPING_QUIET_POLLS = 2

# Typing of BOTS counts too (so two bots take turns instead of talking over
# each other). ids of typers known to be bots are recorded by note_typing.
# To keep two bots that are both generating from waiting on each other
# forever, a bot yields only to bots whose typing began BEFORE its own
# (_typing_streak_start); humans are always waited for.
_bot_typer_ids = set()
_typing_streak_start = {}  # channel_id -> {user_id: when the current typing streak began}

# Extra random wait (seconds) before the final pre-send typing check of a
# reply to a BOT, so two bots finishing at the same moment don't both see
# "nobody typing".
BOT_PRESEND_JITTER_MIN = 1
BOT_PRESEND_JITTER_MAX = 3


def note_typing(channel_id, user_id, ts, is_bot):
    """Record a typing event (called from on_typing)."""
    typers = _active_typers.setdefault(channel_id, {})
    prev = typers.get(user_id)
    if prev is None or ts - prev >= 10:
        _typing_streak_start.setdefault(channel_id, {})[user_id] = ts
    typers[user_id] = ts
    if is_bot:
        _bot_typer_ids.add(user_id)


def clear_typing(channel_id, user_id):
    """A user posted a message: they are no longer typing."""
    if channel_id in _active_typers:
        _active_typers[channel_id].pop(user_id, None)
    if channel_id in _typing_streak_start:
        _typing_streak_start[channel_id].pop(user_id, None)


def _is_other_typing(channel_id, current_time, yield_before=None):
    """True if anyone else typed in the channel within the last 10s.

    yield_before: epoch time at which OUR own typing indicator started, or
    None if it hasn't. Bots whose current typing streak began at or after
    that moment are ignored (they will wait for us instead).
    """
    typers = _active_typers.get(channel_id)
    if not typers:
        return False
    starts = _typing_streak_start.get(channel_id, {})
    for uid, ts in typers.items():
        if current_time - ts >= 10:
            continue
        if (yield_before is not None and uid in _bot_typer_ids
                and starts.get(uid, ts) >= yield_before):
            continue
        return True
    return False

# --- on_message in-flight tracking (shared between main.py and idle.py) ---
# Set of channel keys with an on_message handler currently being processed.
# Used by idle.py's random-thought trigger to avoid interrupting an in-progress response.
ON_MESSAGE_IN_FLIGHT = set()

# --- Pending-turn inference flag (shared between main.py and idle.py) ---
# channel_key -> row id of the newest saved-but-unprocessed user turn.
# SET by main.on_message after saving a text-only turn AND passing the
# arrival-HWM supersede gate (so only the newest in-flight message ever
# holds it). A deferred handler may run
# inference only if the flag still equals its own row id. Every chat
# inference that reads channel history pops the flag at its start — it
# consumes the pending turn, because its history load includes it (no
# before_id cutoff, or a cutoff above the pending row's id). Pop sites:
# main.py (before its typing()/inference stretch — covers text/image/voice/
# regen/social), idle._run_idle_prompt (dream/idle action/note/cron),
# idle._run_random_thought_prompt, the live-voice utterance handler, and
# anchor_review.run_anchor_review. commands.py runs no chat inference.
NEEDS_INFERENCE = {}

# --- Skills context (populated by main._load_skills_context at boot + refresh) ---
# Concatenated YAML front-matter bodies of skills/*/skill.md files, each
# followed by the file's absolute path, wrapped in START/END markers. Read
# by prompt.build_llm_main_prompt and injected INTO the Tool Definitions
# block (merged there so marked system blocks stay within Anthropic's
# 4-breakpoint cap). Empty string when no skills are present (the section
# is omitted entirely in that case).
SKILLS_CONTEXT = ""

# --- Vector store initialization state (shared across main/idle/commands/search/vectors) ---
# True while the ChromaDB vector store is being (re)built (embedding in
# progress). Read by search.inject_search_context to skip the search step
# so the bot stays responsive to prompts while embeddings run in the
# background. Set/cleared by vectors.init_vector_store under
# _vector_init_lock. The lock serializes inits across the boot thread,
# !switchCompanion, auto_discover_paths_task, and search.py's dynamic
# companion-mismatch reload so two inits never overlap (which would
# corrupt ChromaDB state). threading is stdlib, so importing it here
# does not violate state.py's "must not import any other alcove module"
# rule.
SEARCH_INITIALIZING = False
_vector_init_lock = threading.Lock()
