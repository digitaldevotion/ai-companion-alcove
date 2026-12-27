# ============================================
# Alcove — idle.py
# Background tasks and idle prompts
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import asyncio
import contextlib
from dataclasses import dataclass
import aiohttp
import random
import re
import time
import traceback
from pathlib import Path

import discord.ext.tasks as tasks

from .tool_rounds import ToolRounds
from . import state
from .companions import (
    get_companion_resolved_locations, get_locations_for_companion,
)
from .llm_prompt_builder import (
    _is_error_response,
    _is_context_overflow_error,
    _context_overflow_user_message,
    SystemBlockOversizedError,
    attempt_context_recovery,
    PayloadCannotFitError,
    build_llm_main_prompt, build_trimmed_history_for_payload,
    compose_full_messages,
    get_ai_response, get_image_response, get_video_response,
    retrim_history_for_tool_round,
)
from .attachments import build_input_stream_content
from .directives import parse_directives, process_response
from .utils import safe_send, safe_send_chunked, parse_channel_key, HTTP_PIN, local_now
from .context import resolve_channel_context_by_key, auto_reroll_delay
from .input_streams import process_input_stream
from .database import (
    save_message, get_channel_setting,
    get_db, get_channel_companion, companion_exists,
    get_global_var, set_global_var,
    is_autonomy_paused, is_social_mode, is_auto_mode,
)
import config


# ============================================
# MUTABLE STATE
# Last interaction channel is now in state.py (state.LAST_INTERACTION_CHANNEL).
# Live voice session is now in state.py (state.LIVE_VOICE_SESSION).
# ============================================

# Diagnostic-logging throttle state (module-local, per companion).
#  _idle_block_log_state: companion -> last "reached threshold but did not fire"
#    reason string, so we log it once per state change instead of every minute.
#  _idle_prev_counters: companion -> (last_seen_counters_dict, stale_tick_count)
#    used to warn when a counter stops progressing unexpectedly.
_idle_block_log_state = {}
_idle_prev_counters = {}


# ============================================
# COMPANION DISCOVERY
# ============================================
def discover_companions():
    databases_dir = Path("databases")
    if not databases_dir.is_dir():
        return ["default"]
    companions = []
    for p in databases_dir.iterdir():
        # Only companions that actually exist in companion_datafiles
        # (ignoring the secondaries folder); otherwise get_db() would
        # re-materialize stale input/<name>/ dirs on every boot.
        if p.is_dir() and p.name != "registry" and companion_exists(p.name):
            companions.append(p.name.lower())
    return companions if companions else ["default"]


# ============================================
# PER-COMPANION IDLE COUNTERS
# ============================================
_COUNTER_KEYS = (
    "idle_action_minutes_since_idle",
    "dream_state_minutes_since_idle",
    "idle_note_minutes_since_idle",
)


def _get_idle_counters(db):
    return {k: int(get_global_var(db, k) or 0) for k in _COUNTER_KEYS}


def _increment_idle_counters(db):
    for k in _COUNTER_KEYS:
        cur = int(get_global_var(db, k) or 0)
        set_global_var(db, k, str(cur + 1))


def _reset_idle_counters(db):
    for k in _COUNTER_KEYS:
        set_global_var(db, k, "0")


def _is_hour_in_window(hour, start, stop):
    if start <= stop:
        return start <= hour < stop
    return hour >= start or hour < stop


def reset_idle_counters_for_companion(companion_name, source="unknown"):
    db = get_db(companion_name)
    # Snapshot prior values so we only log resets that actually clear progress.
    try:
        prior = _get_idle_counters(db)
        had_progress = any(v > 0 for v in prior.values())
    except Exception:
        prior = None
        had_progress = True
    _reset_idle_counters(db)
    # Once reset, clear any "blocked at threshold" log state so the next block
    # is reported fresh.
    _idle_block_log_state.pop(companion_name, None)
    if had_progress:
        if prior:
            print(f"🔄 idle counters reset for '{companion_name}' (source={source}) "
                  f"[idle={prior['idle_action_minutes_since_idle']}, "
                  f"dream={prior['dream_state_minutes_since_idle']}, "
                  f"note={prior['idle_note_minutes_since_idle']}]")
        else:
            print(f"🔄 idle counters reset for '{companion_name}' (source={source})")


def _update_block_state(companion_name, block_key, block_msg):
    """Log a 'reached threshold but did not fire' reason once per state change.

    block_key is a stable identifier for the block reason (NOT the full message,
    which contains minute counts that change every tick). We only print when the
    key changes, so a persistent block (e.g. waiting hours for the dream window)
    logs exactly once. Passing block_key=None clears any prior block state.
    """
    prev = _idle_block_log_state.get(companion_name)
    if block_key is None:
        if prev is not None:
            _idle_block_log_state.pop(companion_name, None)
        return
    if prev != block_key:
        _idle_block_log_state[companion_name] = block_key
        if block_msg:
            print(block_msg)


def _check_stuck_counter(companion_name, channel_key, counters):
    """Warn (once per stuck-state entry) if a counter stops progressing.

    The tick increments counters every minute, so a value that is unchanged from
    the previous tick (and > 5) signals the loop/persistence is not advancing as
    expected. Suppressed while something active legitimately explains it.
    """
    primary = max(counters["idle_action_minutes_since_idle"],
                  counters["dream_state_minutes_since_idle"])
    prev_val, warned = _idle_prev_counters.get(companion_name, (None, False))
    if prev_val is not None and primary == prev_val and primary > 5:
        busy = (channel_key in state.ON_MESSAGE_IN_FLIGHT
                or state.LIVE_VOICE_SESSION is not None)
        if not busy and not warned:
            print(f"⚠️ idle_action_tick: counter for '{companion_name}' stuck at "
                  f"{primary} across consecutive ticks (not progressing) — the tick "
                  f"loop or this companion's default_channel may be broken.")
            warned = True
    else:
        warned = False
    _idle_prev_counters[companion_name] = (primary, warned)


# ============================================
# RANDOM THOUGHT COUNTER
# Separate from the _COUNTER_KEYS group above because:
#  - it uses a -1 sentinel (disabled / not-yet-armed),
#  - it only increments while > -1,
#  - it resets to 0 after USER-DRIVEN LLM responses (not at message intake,
#    and not after spontaneous idle/dream/note responses).
# ============================================
_RANDOM_THOUGHT_COUNTER_KEY = "random_thought_minutes_since_response"


def _get_random_thought_counter(db):
    val = get_global_var(db, _RANDOM_THOUGHT_COUNTER_KEY)
    if val is None:
        return -1
    try:
        return int(val)
    except (TypeError, ValueError):
        return -1


def _reset_random_thought_counter(db):
    """Re-arm: start counting from 0 (called after a user-driven LLM response)."""
    set_global_var(db, _RANDOM_THOUGHT_COUNTER_KEY, "0")


def _disable_random_thought_counter(db):
    """Disarm: set to -1 until the next user-driven LLM response re-arms it."""
    set_global_var(db, _RANDOM_THOUGHT_COUNTER_KEY, "-1")


# ============================================
# REFERENCES — set by init() from main.py
# ============================================
_client = None
_default_db = None


def init(client, default_db):
    """Called from on_ready to provide the Discord client and default DB."""
    global _client, _default_db
    _client = client
    _default_db = default_db


def init_vector_store(db, search_mode=None, chunk_size=None):
    """Initialize the vector store at boot. Called from main.py module level."""
    if search_mode is None:
        search_mode = state.SEARCH_REFERENCES_MODE
    if chunk_size is None:
        chunk_size = state.SEARCH_REFERENCES_CHUNK_SIZE
    if search_mode == 2:
        try:
            from . import vectors
            print("🔎 vectors: boot init requested — loading default companion reference locations...")
            default_paths = get_companion_resolved_locations(db, "_global")
            vectors.init_vector_store(
                default_paths["SEARCH_REFERENCE_LOCATIONS"],
                chunk_size=chunk_size,
                companion_name="default"
            )
            print("🔎 Vector search initialized for 'default' (ChromaDB)")
        except Exception as e:
            print(f"⚠️ Vector search init failed: {e}")
            print("   Falling back to semantic expansion mode")
            state.SEARCH_REFERENCES_MODE = 1


# ============================================
# CHANNEL RESOLVER
# ============================================
async def _resolve_channel_by_key(channel_key):
    guild_part, chan_part = parse_channel_key(channel_key)
    if guild_part is None:
        return None

    if guild_part == "dm":
        for guild in _client.guilds:
            for member in guild.members:
                if member.name.lower() == chan_part:
                    return await member.create_dm()
        return None

    for guild in _client.guilds:
        if guild.name.lower() != guild_part:
            continue
        for ch in guild.text_channels:
            if ch.name.lower() == chan_part:
                return ch
        for ch in list(guild.voice_channels) + list(guild.stage_channels):
            if ch.name.lower() == chan_part:
                return ch
        for th in guild.threads:
            if th.name.lower() == chan_part:
                return th
    return None


# ============================================
# AUTONOMOUS-TURN MARKERS
# Saved (as user/"system" rows, like tool results) immediately before the
# reply of an engine-triggered turn whose own prompt is not persisted, so the
# stored conversation shows what the following assistant turn is.
# ============================================
_AUTONOMOUS_MARKERS = {
    "dream_tick": (
        "[Alcove Notice: Dream. The user was away and you fell asleep. What follows is "
        "your own dream — imagery and invention, not events that happened with the user "
        "or in real life. Do not treat anything in it as shared memory or as fact. Do not repeat this notice.]"
    ),
    "idle_action_tick": (
        "[Alcove Notice: Idle time. The user was away and you spent the time on your own. "
        "What follows is an imaginative narrative of that time — invented activities and "
        "people, not events the user took part in or confirmed. Do not treat it as shared "
        "memory or as fact. Do not repeat this notice.]"
    ),
    "idle_note_tick": (
        "[Alcove Notice: Idle note. The user was away and you chose to leave them a note. "
        "What follows is that note. Do not repeat this notice.]"
    ),
}


# ============================================
# IDLE PROMPT RUNNER
# ============================================
@dataclass
class IdleRunResult:
    """Outcome of _run_idle_prompt (see its docstring)."""
    ok: bool
    reason: str = ""
    retryable: bool = False


@contextlib.asynccontextmanager
async def _typing_best_effort(channel, log_label, channel_key):
    """Show Discord's "typing..." in `channel` for the duration of the block.

    Best-effort: a failure to start it (missing permissions, API hiccup) is
    logged and the block still runs. No-op when `channel` is None.
    """
    async with contextlib.AsyncExitStack() as stack:
        if channel is not None:
            try:
                await stack.enter_async_context(channel.typing())
            except Exception as e:
                print(f"⚠️ {log_label}: could not start typing indicator in "
                      f"'{channel_key}': {e}")
        yield


async def _run_idle_prompt(channel_key, prompt_text, log_label, companion_name=None,
                          notify_errors=True, save_prompt=False,
                          default_input_channel_override=None):
    """Run one autonomous prompt (see _run_idle_prompt_inner) with the Discord
    "typing..." indicator shown in the target channel for the whole run, so it
    is visible that the companion is working. Typing is best-effort: a failure
    to start it (permissions, API hiccup) never blocks or fails the run."""
    target_channel = await _resolve_channel_by_key(channel_key)
    async with _typing_best_effort(target_channel, log_label, channel_key):
        return await _run_idle_prompt_inner(
            channel_key, prompt_text, log_label, companion_name=companion_name,
            notify_errors=notify_errors, save_prompt=save_prompt,
            default_input_channel_override=default_input_channel_override,
            _target_channel=target_channel)


async def _run_idle_prompt_inner(channel_key, prompt_text, log_label, companion_name=None,
                                 notify_errors=True, save_prompt=False,
                                 default_input_channel_override=None,
                                 _target_channel=None):
    """Run one autonomous prompt (idle / dream / note / cron task) in a channel.

    Returns an IdleRunResult. `ok` is False only when the run FAILED BEFORE ANY
    SIDE EFFECT could happen (channel unresolved, system block too large,
    context overflow that self-heal couldn't fix, or the first model reply was
    an error). Failures in later tool rounds still report ok=True, because
    retrying the whole prompt would repeat side effects that already ran.
    `retryable` tells schedulers (cron) whether trying again could help.

    notify_errors: when True (idle/dream/note ticks) failures are reported to
    the channel as before. cron passes False and posts ONE notice itself once its
    retry budget is spent, instead of one raw error per attempt.

    save_prompt: when True (cron tasks), the prompt is persisted to the
    messages table as a `user` row (name="system") BEFORE the LLM call, so
    history records prompt → response in chronological order and future turns
    see what triggered this one. Engine tick prompts (dream / idle action /
    idle note) pass False (the default) — their recurring boilerplate would
    bloat history without adding information. Accepted tradeoff: a run that
    fails after the save leaves the prompt row without a response, and a cron
    retry of an already-saved prompt duplicates the row (low harm).

    default_input_channel_override: when set, replaces the companion's
    _global default_input_channel setting for THIS run's input-stream harvest
    only (used by the urgent-input tick so "<default>"-tagged events resolve
    via the !defaultChannel fallback). Normal turns leave it None.

    _target_channel: already-resolved channel from the _run_idle_prompt wrapper
    (avoids a second resolve); resolved here when None.
    """
    target_channel = _target_channel or await _resolve_channel_by_key(channel_key)
    if target_channel is None:
        print(f"⚠️ {log_label}: could not resolve channel '{channel_key}'")
        return IdleRunResult(False, f"could not resolve channel '{channel_key}'", True)
    # Consume the pending-turn flag: this inference runs over full channel
    # history and therefore subsumes any unprocessed turn(s).
    state.NEEDS_INFERENCE.pop(channel_key, None)

    effective_memory = bool(getattr(config, "MEMORY_ENABLED", True))
    ctx = await resolve_channel_context_by_key(
        channel_key, effective_memory, state.SEARCH_REFERENCES_MODE,
        companion_name=companion_name,
    )

    # Autonomous contexts (idle/dream/note) block `runcmd` for host safety —
    # the companion must not run arbitrary shell commands while no user is
    # present to approve. Tasks (task#/task_once#, via cron.py) are
    # user-configured and keep `runcmd` enabled. The flag is threaded into
    # build_llm_main_prompt (hides run_cmd.md from the tool spec) and
    # process_response (executor refuses any hallucinated <runcmd>).
    _block_runcmd = log_label in ("dream_tick", "idle_action_tick", "idle_note_tick",
                                  "urgent_input_tick")

    # DESIGN NOTE — idle / dream / random-thought ticks deliberately
    # use the FULL main-prompt + full-history pipeline (same path as a
    # real user turn), not a stripped/lightweight inference path. This
    # is intentional: background self-talk must stay connected to the
    # companion's persona, knowledge, and the recent conversation, or it
    # produces hollow output disconnected from the relationship. The
    # per-tick cost of a full-context call is the price of that
    # continuity. Prompt persistence is likewise deliberate: cron task
    # prompts are saved as `user`/`system` rows in the DB (save_prompt=True
    # — see the save site below), becoming part of the session record the
    # companion reasons over, while engine tick prompts (dream / idle
    # action / idle note) stay unpersisted so their recurring boilerplate
    # never bloats history. (Random-thought instructions persist in
    # _run_random_thought_prompt.) Do not replace with a context-stripped
    # path.
    # INPUT_KEEP_DATA / INPUT_TEMP_DATA: harvest the per-turn input stream
    # (input/<companion>/) once, here — before history assembly, so the
    # keep text is persisted ahead of the history load (this path has no
    # before_id cutoff, so the new row simply arrives as the newest
    # history entry) AND before every future load. The temp text is
    # stashed for the ephemeral append below. Empty strings (no events /
    # no input dir / size violation) no-op both chunks. !noInputs
    # channels skip the harvest entirely; eligible events are
    # channel-filtered inside process_input_stream, with the companion's
    # default input channel resolving <default> tags.
    if get_channel_setting(ctx.db, channel_key, "inputs_enabled", "1") != "0":
        _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = await process_input_stream(
            ctx.active_companion, channel_key,
            default_input_channel_override
            or get_channel_setting(ctx.db, "_global", "default_input_channel"))
    else:
        _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = "", "", [], []
    if _input_keep_data:
        save_message(ctx.db, channel_key, "user", _input_keep_data, "system")

    main_block, _ = build_llm_main_prompt(ctx.db, channel_key, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=ctx.social_mode, block_runcmd=_block_runcmd,
                                          companion_name=ctx.active_companion)
    try:
        history = build_trimmed_history_for_payload(
            ctx.db, channel_key, main_block, context_limit=ctx.current_context_limit,
            channel_key=channel_key, model=ctx.current_text_model
        )
    except SystemBlockOversizedError as e:
        print(f"🚫 [{log_label}] {e}")
        if notify_errors:
            try:
                await safe_send_chunked(target_channel, e.format_user_message())
            except Exception:
                pass
        return IdleRunResult(False, "instructions + knowledge files are too large for the model's context window", False)
    full_messages = compose_full_messages(main_block, history)
    history_end_idx = len(history)

    # INPUT_TEMP_DATA: raw data harvested by process_input_stream() above
    # (before history assembly), appended as its own user turn AS-IS — the
    # context_out file is already a finished prompt section (hedge line +
    # per-group labeled fences), so no wrapper is applied. NEVER persisted
    # to the messages table — future turns re-read only the model's
    # inference of it from saved history. No-op when the input stream
    # produced nothing.
    if _input_temp_data or _input_keep_images or _input_temp_images:
        # Images (keep + temp) are ephemeral payload content only — never persisted.
        full_messages.append({
            "role": "user", "content": build_input_stream_content(
                _input_temp_data, [*_input_keep_images, *_input_temp_images])
        })

    now = local_now()
    day_name = now.strftime("%A")
    time_str = now.strftime("%I:%M %p").lstrip("0")
    date_str = now.strftime("%B %d, %Y")

    full_messages.append({
        "role": "user",
        "content": f"{time_str} {day_name} {date_str}: {prompt_text}",
    })

    # Pre-flight context enforcement: the prompt append above was never
    # budgeted by the history trim, and estimator drift can push the
    # assembled payload past the endpoint's real limit. Re-trim the final
    # payload (FIFO over DB history) before the first inference call —
    # same pattern as the interactive text path in main.py.
    _pre_flight_idx = history_end_idx
    try:
        history_end_idx = retrim_history_for_tool_round(
            full_messages, history_end_idx, ctx.current_context_limit,
            channel_key, ctx.current_text_model,
        )
    except PayloadCannotFitError:
        # Nothing left to trim but user content — abort this autonomous run
        # visibly (no side effects have run yet, so it is safe to retry).
        print(f"🚫 [{log_label}] Assembled payload cannot fit the model's "
              f"context window even after trimming.")
        if notify_errors:
            try:
                await safe_send_chunked(target_channel, _context_overflow_user_message())
            except Exception:
                pass
        return IdleRunResult(False, "prompt exceeded the model's context window", False)
    if history_end_idx < _pre_flight_idx:
        print(f"✂️ [{log_label}] Pre-flight context trim: dropped "
              f"{_pre_flight_idx - history_end_idx} history message(s) to fit "
              f"the {ctx.current_context_limit:,}-token limit")

    # save_prompt=True (cron tasks): persist the autonomous prompt as a
    # system-authored user turn BEFORE calling the LLM, so history records
    # prompt → response in chronological order (mirrors the random-thought
    # save in _run_random_thought_prompt). Placed after the pre-flight
    # retrim so runs that abort before inference (channel unresolved,
    # oversized system block, payload-cannot-fit — all returned above)
    # leave no orphaned row. Accepted tradeoff: a run that fails after
    # this save leaves the prompt row without a response, and a cron
    # retry of an already-saved prompt duplicates the row (low harm).
    if save_prompt:
        save_message(ctx.db, channel_key, "user", prompt_text, "system")

    response_text, _ = await get_ai_response(
        full_messages, model=ctx.current_text_model, reasoning_effort=ctx.current_reasoning_effort,
        temperature=ctx.current_temperature, top_k=ctx.current_top_k,
        channel_key=channel_key,
        provider_lock=ctx.current_text_provider_lock,
        debug_enabled=ctx.debug_enabled,
    )

    if _is_context_overflow_error(response_text):
        print(f"🚫 [{log_label}] Context window exceeded: {response_text[:200]}")
        # Self-heal (parity with llm_loop): snap calibration, correct the
        # channel limit from the endpoint's reported truth, re-trim, retry once.
        recovered, history_end_idx = attempt_context_recovery(
            full_messages, history_end_idx, ctx, response_text,
            model=ctx.current_text_model,
        )
        if recovered:
            print(f"🔁 [{log_label}] Retrying once after context-overflow self-heal…")
            response_text, _ = await get_ai_response(
                full_messages, model=ctx.current_text_model, reasoning_effort=ctx.current_reasoning_effort,
                temperature=ctx.current_temperature, top_k=ctx.current_top_k,
                channel_key=channel_key,
                provider_lock=ctx.current_text_provider_lock,
                debug_enabled=ctx.debug_enabled,
            )
        if _is_context_overflow_error(response_text):
            print(f"🚫 [{log_label}] Context window still exceeded after "
                  f"self-heal: {response_text[:200]}")
            if notify_errors:
                try:
                    await safe_send_chunked(target_channel, _context_overflow_user_message())
                except Exception:
                    pass
            return IdleRunResult(False, "prompt exceeded the model's context window", False)

    # First-reply failure (provider error / rate limit / empty reply). Nothing has
    # executed yet, so this run counts as FAILED and is safe to retry. Callers
    # that post their own notice (cron) pass notify_errors=False and we stop here
    # without echoing the raw error; others keep the old behaviour of letting the
    # error text flow to the channel below.
    _first_reply_error = _is_error_response(response_text)
    _first_error_text = response_text if _first_reply_error else ""
    if _first_reply_error:
        print(f"⚠️ [{log_label}] first model reply was an error: {response_text[:200]}")
        if not notify_errors:
            return IdleRunResult(False, _first_error_text.strip().strip("*")[:300], True)
    elif not save_prompt and log_label in _AUTONOMOUS_MARKERS:
        # Engine tick prompts stay unpersisted (their boilerplate would bloat
        # history), but the REPLY is saved as an assistant turn. Without a
        # trigger row it looked like the companion spoke up unprompted with a
        # first-person narrative — invented people and events then read as
        # shared memories to later turns and to journal summaries. A short
        # platform marker says what the following turn is. Saved only after
        # the first reply succeeded, so a failed call leaves no orphan row.
        save_message(ctx.db, channel_key, "user", _AUTONOMOUS_MARKERS[log_label], "system")

    async def channel_image_handler(prompt, reference_images=None):
        return await get_image_response(prompt, model=ctx.current_image_model, reference_images=reference_images, provider_lock=ctx.current_image_provider_lock)

    async def channel_video_handler(prompt, reference_images=None, reference_videos=None, seconds=None):
        return await get_video_response(prompt, model=ctx.current_video_model, reference_images=reference_images, reference_videos=reference_videos, seconds=seconds, provider_lock=ctx.current_video_provider_lock)


    # Videos delivered this turn (path -> mtime); suppresses duplicate re-attachments.
    delivered_videos = {}

    display_text, tool_results, _, _, had_journal_write, _ = await process_response(
        response_text, target_channel,
        image_handler=channel_image_handler, video_handler=channel_video_handler, db=ctx.db,
        active_companion=ctx.active_companion,
        send_func=safe_send,
        channel_name=channel_key,
        anchor_review_ctx=ctx,
        block_runcmd=_block_runcmd,
        delivered_videos=delivered_videos,
        client=_client,
    )

    rounds = ToolRounds(full_messages, ctx, ctx.current_text_model, history_end_idx)
    if tool_results and config.MAX_TOOL_ROUNDS > 0 and display_text:
        await safe_send_chunked(target_channel, display_text)
        display_text = ""

    def record(reply, tool_text):
        if not _is_error_response(reply):
            save_message(ctx.db, channel_key, "assistant", reply)
        save_message(ctx.db, channel_key, "user", tool_text, "system")

    async def follow_up(budget, summary):
        nonlocal had_journal_write, display_text
        reply, _ = await get_ai_response(
            full_messages, model=ctx.current_text_model, reasoning_effort=ctx.current_reasoning_effort,
            temperature=ctx.current_temperature, top_k=ctx.current_top_k, channel_key=channel_key,
            provider_lock=ctx.current_text_provider_lock, debug_enabled=ctx.debug_enabled,
        )
        display, results, _, _, journal_write, _ = await process_response(
            reply, target_channel, image_handler=channel_image_handler, video_handler=channel_video_handler,
            db=ctx.db, active_companion=ctx.active_companion, suppress_reacts=True, send_func=safe_send,
            channel_name=channel_key, block_runcmd=_block_runcmd, delivered_videos=delivered_videos,
            anchor_review_ctx=ctx, execute_tools=not summary,
            client=_client,
        )
        had_journal_write |= journal_write
        if display:
            await safe_send_chunked(target_channel, display)
        display_text = ""
        return reply, results

    response_text = await rounds.run(response_text, tool_results, record=record, follow_up=follow_up)
    if not rounds.last_reply_recorded and not _is_error_response(response_text):
        save_message(ctx.db, channel_key, "assistant", response_text)

    if display_text:
        await safe_send_chunked(target_channel, display_text)

    # Fire the anchored-memory review AFTER the main response has been saved to
    # the DB, so the review turns are appended in correct chronological order.
    # Applies to idle/dream ticks that wrote to the journal via
    # <autojournal>/<permjournal> directives.
    if had_journal_write:
        from .anchor_review import run_anchor_review
        await run_anchor_review(
            ctx, target_channel,
            prior_response_text=response_text,
            send_func=safe_send,
        )

    # --- Optional Dream Image Generation ---
    dream_image_enabled = getattr(config, "DREAM_STATE_GENERATE_IMAGE", False)
    if log_label == "dream_tick":
        if not dream_image_enabled:
            print("😴 dream image generation skipped: DREAM_STATE_GENERATE_IMAGE is not enabled in config")
    if log_label == "dream_tick" and dream_image_enabled:
        full_messages.append({
            "role": "assistant",
            "content": response_text,
        })
        followup_prompt = (
            "Now, please generate a beautiful, detailed image representing the dream you just described. If the dream contained actual represenations of you and me, and you have our physical descriptions, please include them as well so the image renders properly. "
            "Use the <createimage prompt=\"...\" /> directive to invoke your image generation tool."
        )
        full_messages.append({
            "role": "user",
            "content": followup_prompt,
        })

        try:
            followup_response, _ = await get_ai_response(
                full_messages, model=ctx.current_text_model, reasoning_effort=ctx.current_reasoning_effort,
                temperature=ctx.current_temperature, top_k=ctx.current_top_k,
                channel_key=channel_key,
                provider_lock=ctx.current_text_provider_lock,
                debug_enabled=ctx.debug_enabled,
            )

            followup_display_text, _, _, _, dream_had_journal_write, _ = await process_response(
                followup_response, target_channel,
                image_handler=channel_image_handler, video_handler=channel_video_handler, db=ctx.db,
                active_companion=ctx.active_companion,
                send_func=safe_send,
                channel_name=channel_key,
                anchor_review_ctx=ctx,
                block_runcmd=_block_runcmd,
                delivered_videos=delivered_videos,
                client=_client,
            )

            if not _is_error_response(followup_response):
                save_message(ctx.db, channel_key, "user",
                             "[Alcove Notice: Dream image. You were asked to render an image of "
                             "the dream above.]", "system")
                save_message(ctx.db, channel_key, "assistant", followup_response)
            else:
                print(f"⚠️ [dream_image] Skipping DB save of error response: {followup_response[:120]}")

            if followup_display_text:
                await safe_send_chunked(target_channel, followup_display_text)

            if dream_had_journal_write:
                from .anchor_review import run_anchor_review
                await run_anchor_review(
                    ctx, target_channel,
                    prior_response_text=followup_response,
                    send_func=safe_send,
                )
        except Exception as e:
            print(f"⚠️ Failed to generate follow-up dream image: {e}")

    if _first_reply_error:
        return IdleRunResult(False, _first_error_text.strip().strip("*")[:300], True)
    return IdleRunResult(True, "", False)


# ============================================
# RANDOM THOUGHT PROMPT RUNNER
# Prompts the LLM to seamlessly continue its last response with a brief random
# thought / stroke of genius / moment of inspiration. After the response is
# chunked to Discord, the random-thought counter is set to -1 (NOT reset to 0),
# so it will not fire again until the next user-driven LLM response re-arms it.
# ============================================
async def _run_random_thought_prompt(channel_key, companion_name=None):
    """Run one random-thought follow-up with the Discord "typing..." indicator
    shown for the whole run (see _run_random_thought_prompt_inner)."""
    target_channel = await _resolve_channel_by_key(channel_key)
    async with _typing_best_effort(target_channel, "random_thought", channel_key):
        return await _run_random_thought_prompt_inner(
            channel_key, companion_name=companion_name,
            _target_channel=target_channel)


async def _run_random_thought_prompt_inner(channel_key, companion_name=None,
                                           _target_channel=None):
    target_channel = _target_channel or await _resolve_channel_by_key(channel_key)
    if target_channel is None:
        print(f"⚠️ random_thought: could not resolve channel '{channel_key}'")
        return
    # Consume the pending-turn flag: this inference runs over full channel
    # history and therefore subsumes any unprocessed turn(s).
    state.NEEDS_INFERENCE.pop(channel_key, None)

    effective_memory = bool(getattr(config, "MEMORY_ENABLED", True))
    ctx = await resolve_channel_context_by_key(
        channel_key, effective_memory, state.SEARCH_REFERENCES_MODE,
        companion_name=companion_name,
    )

    # Decide whether to also speak this follow-up via TTS. Conditions:
    # (1) the bot is currently connected to a voice channel in the target
    #     channel's guild (DMs have no guild → skipped), AND
    # (2) the most recent user-driven reply in this channel was spoken
    #     via TTS (i.e. the user sent a voice message that was replied to
    #     in voice).
    # If either is false, fall back to text-only behavior using the
    # channel's regular text model (matching the prior behavior).
    speak_voice = False
    target_guild = getattr(target_channel, "guild", None)
    if target_guild is not None:
        from .voice import voice_manager
        if voice_manager.is_connected(guild=target_guild) \
                and state.LAST_REPLY_WAS_VOICE_BY_CHANNEL.get(channel_key, False):
            speak_voice = True

    # DESIGN NOTE — same rationale as _run_idle_prompt above: the
    # random-thought path intentionally uses the full main-prompt +
    # full-history pipeline so the companion's spontaneous thoughts stay
    # grounded in persona and recent conversation. Not a lightweight
    # inference path. Like other autonomous contexts, `runcmd` is blocked
    # here (block_runcmd=True) — the companion is extending its own prior
    # reply and has no need for shell execution.
    # INPUT_KEEP_DATA / INPUT_TEMP_DATA: harvest the per-turn input stream
    # (input/<companion>/) once, here — before history assembly, so the
    # keep text is persisted ahead of the history load (no before_id
    # cutoff on this path — the new row arrives as the newest history
    # entry) AND before every future load. The temp text is stashed for
    # the ephemeral append below. Empty strings no-op both chunks.
    # !noInputs channels skip the harvest entirely; eligible events are
    # channel-filtered inside process_input_stream, with the companion's
    # default input channel resolving <default> tags.
    if get_channel_setting(ctx.db, channel_key, "inputs_enabled", "1") != "0":
        _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = await process_input_stream(
            ctx.active_companion, channel_key,
            get_channel_setting(ctx.db, "_global", "default_input_channel"))
    else:
        _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = "", "", [], []
    if _input_keep_data:
        save_message(ctx.db, channel_key, "user", _input_keep_data, "system")

    main_block, _ = build_llm_main_prompt(ctx.db, channel_key, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=ctx.social_mode, block_runcmd=True,
                                          companion_name=ctx.active_companion)
    try:
        history = build_trimmed_history_for_payload(
            ctx.db, channel_key, main_block, context_limit=ctx.current_context_limit,
            channel_key=channel_key, model=ctx.current_text_model
        )
    except SystemBlockOversizedError as e:
        print(f"🚫 [random_thought] {e}")
        try:
            await safe_send_chunked(target_channel, e.format_user_message())
        except Exception:
            pass
        return
    full_messages = compose_full_messages(main_block, history)

    # INPUT_TEMP_DATA: raw data harvested by process_input_stream() above
    # (before history assembly), appended as its own user turn AS-IS — the
    # context_out file is already a finished prompt section (hedge line +
    # per-group labeled fences), so no wrapper is applied. NEVER persisted
    # to the messages table — future turns re-read only the model's
    # inference of it from saved history. No-op when the input stream
    # produced nothing.
    if _input_temp_data or _input_keep_images or _input_temp_images:
        # Images (keep + temp) are ephemeral payload content only — never persisted.
        full_messages.append({
            "role": "user", "content": build_input_stream_content(
                _input_temp_data, [*_input_keep_images, *_input_temp_images])
        })

    max_words = getattr(state, "RANDOM_THOUGHT_MAX_WORDS", 300)
    instruction = ( 
        f"""Without acknowledging this instruction, add more to your last response by introducing either a new highly-relevant 
        observation or a new highly-relevant piece of information, your top recommendation (if you haven't already) 
        if you were brainstorming ideas, a epiphany or new highly-useful observation or thought related to your last response. 
        Keep it under {max_words} words. Do not announce that you are doing this — just weave it in naturally.s """
    )

    now = local_now()
    day_name = now.strftime("%A")
    time_str = now.strftime("%I:%M %p").lstrip("0")
    date_str = now.strftime("%B %d, %Y")

    full_messages.append({
        "role": "user",
        "content": f"{time_str} {day_name} {date_str}: {instruction}",
    })

    # Pre-flight context enforcement (parity with _run_idle_prompt / main.py):
    # the instruction append above was never budgeted by the history trim.
    _rt_history_end_idx = len(history)
    _rt_pre_idx = _rt_history_end_idx
    try:
        _rt_history_end_idx = retrim_history_for_tool_round(
            full_messages, _rt_history_end_idx, ctx.current_context_limit,
            channel_key, ctx.current_text_model,
        )
    except PayloadCannotFitError:
        # Nothing left to trim but user content — skip this spontaneous
        # thought visibly (console only, matching the random-thought
        # overflow handler below) rather than truncating user content.
        print(f"🚫 [random_thought] Assembled payload cannot fit the model's "
              f"context window even after trimming — skipping thought")
        return
    if _rt_history_end_idx < _rt_pre_idx:
        print(f"✂️ [random_thought] Pre-flight context trim: dropped "
              f"{_rt_pre_idx - _rt_history_end_idx} history message(s) to fit "
              f"the {ctx.current_context_limit:,}-token limit")

    # Persist the injected instruction as a system-authored user turn BEFORE
    # calling the LLM, so the history log shows the instruction preceding the
    # assistant's spontaneous continuation (correct chronological order).
    save_message(ctx.db, channel_key, "user", instruction, "system")

    try:
        # Use the channel's voice-text model + provider lock when speaking
        # the follow-up; otherwise fall back to the regular text model
        # (matching the prior text-only behavior).
        response_model = ctx.current_voice_model if speak_voice else ctx.current_text_model
        response_provider_lock = (
            ctx.current_voice_text_provider_lock if speak_voice
            else ctx.current_text_provider_lock
        )
        response_text, _ = await get_ai_response(
            full_messages, model=response_model,
            reasoning_effort=ctx.current_reasoning_effort,
            temperature=ctx.current_temperature, top_k=ctx.current_top_k,
            channel_key=channel_key,
            provider_lock=response_provider_lock,
            debug_enabled=ctx.debug_enabled,
        )
        if _is_context_overflow_error(response_text):
            print(f"🚫 [random_thought] Context window exceeded: {response_text[:200]}")
            recovered, _rt_history_end_idx = attempt_context_recovery(
                full_messages, _rt_history_end_idx, ctx, response_text,
                model=response_model,
            )
            if recovered:
                print(f"🔁 [random_thought] Retrying once after context-overflow "
                      f"self-heal…")
                response_text, _ = await get_ai_response(
                    full_messages, model=response_model,
                    reasoning_effort=ctx.current_reasoning_effort,
                    temperature=ctx.current_temperature, top_k=ctx.current_top_k,
                    channel_key=channel_key,
                    provider_lock=response_provider_lock,
                    debug_enabled=ctx.debug_enabled,
                )
            if _is_context_overflow_error(response_text):
                print(f"🚫 [random_thought] Context window still exceeded after "
                      f"self-heal: {response_text[:200]}")
                return
    except Exception as e:
        print(f"⚠️ random_thought: LLM call failed: {e}")
        _disable_random_thought_counter(ctx.db)
        return

    async def channel_image_handler(prompt, reference_images=None):
        return await get_image_response(prompt, model=ctx.current_image_model, reference_images=reference_images, provider_lock=ctx.current_image_provider_lock)

    async def channel_video_handler(prompt, reference_images=None, reference_videos=None, seconds=None):
        return await get_video_response(prompt, model=ctx.current_video_model, reference_images=reference_images, reference_videos=reference_videos, seconds=seconds, provider_lock=ctx.current_video_provider_lock)


    # Videos delivered this turn (path -> mtime); suppresses duplicate re-attachments.
    delivered_videos = {}

    # Post the scene-break separator before process_response: with inline
    # text flushing (the default), conversational text is posted during
    # process_response itself (ahead of directive execution), so "***" must
    # be sent up front to still precede the thought's text.
    if any(seg["type"] == "text" for seg in parse_directives(response_text)):
        await safe_send(target_channel, "***")

    display_text, _, _, _, had_journal_write, inline_display_text = await process_response(
        response_text, target_channel,
        image_handler=channel_image_handler, video_handler=channel_video_handler, db=ctx.db,
        active_companion=ctx.active_companion,
        send_func=safe_send,
        channel_name=channel_key,
        anchor_review_ctx=ctx,
        block_runcmd=True,
        delivered_videos=delivered_videos,
        client=_client,
    )

    if not _is_error_response(response_text):
        save_message(ctx.db, channel_key, "assistant", response_text)
    else:
        print(f"⚠️ [random_thought] Skipping DB save of error response: {response_text[:120]}")

    if display_text:
        await safe_send_chunked(target_channel, display_text)

    # Speak the follow-up via TTS when the voice eligibility conditions
    # above were met. Uses the channel's configured ElevenLabs voice id.
    # Directive-containing thoughts have their text in inline_display_text
    # (already posted); pure-text thoughts have it in display_text.
    _thought_text = inline_display_text or display_text
    if speak_voice and _thought_text:
        from .voice_tts_handler import handle_tts
        await handle_tts(_thought_text, ctx.current_voice_id, fallback_channel=target_channel, tts_model=ctx.current_tts_model)

    if had_journal_write:
        from .anchor_review import run_anchor_review
        await run_anchor_review(
            ctx, target_channel,
            prior_response_text=response_text,
            send_func=safe_send,
        )

    # Per spec: do NOT reset to 0 here. Disarm to -1 until the next user-driven
    # LLM response re-arms the counter.
    _disable_random_thought_counter(ctx.db)
    print(f"💡 random_thought: completed in '{channel_key}', counter disarmed (-1)")


# ============================================
# BACKGROUND TASKS
# ============================================

@tasks.loop(minutes=15)
async def auto_discover_paths_task():
    # Re-scan the companion_datafiles/* auto-discovery directories every 30
    # minutes so newly-added files are picked up without a bot restart.
    try:
        if state.SEARCH_REFERENCES_MODE == 2:
            try:
                from . import vectors
                # Skip this tick if the boot vector init is still in flight
                # or hasn't completed yet. The boot init (main.py
                # _boot_vector_init thread) handles cold-init with
                # block_search=True; letting auto_discover's block_search=False
                # path run concurrently would (a) duplicate the work against an
                # empty collection and (b) mislabel a cold-init as a routine
                # non-blocking refresh. Once the boot init completes,
                # _active_companion_name is set and SEARCH_INITIALIZING clears,
                # so subsequent 15-min ticks run normally.
                if getattr(vectors, "_active_companion_name", None) is None or getattr(state, "SEARCH_INITIALIZING", False):
                    return
                active_comp = getattr(vectors, "_active_companion_name", None) or "default"
                # Resolve through get_locations_for_companion so config.py
                # overrides (SEARCH_REFERENCE_LOCATIONS) are honoured — a plain
                # directory scan would drop chunks for out-of-directory files.
                ref_files = get_locations_for_companion(active_comp)["SEARCH_REFERENCE_LOCATIONS"]
                # Offload to a thread so this loop task doesn't block the
                # event loop (and other Discord events) during embeddings.
                # init_vector_store holds state._vector_init_lock, so this
                # is safe even if a boot/switchCompanion init is in flight.
                # block_search=False: this is a routine refresh against an
                # already-populated collection, so search keeps using the
                # existing vectors instead of being gated by
                # SEARCH_INITIALIZING. Cold-init/migration paths still pass
                # block_search=True (the default).
                await asyncio.to_thread(
                    vectors.init_vector_store,
                    ref_files,
                    chunk_size=state.SEARCH_REFERENCES_CHUNK_SIZE,
                    companion_name=active_comp,
                    block_search=False,
                )
            except Exception as e:
                print(f"⚠️ vector store re-sync failed: {e}")
        # Re-scan skills/ for skill.md files so newly-added/edited skills are
        # picked up without a restart. warn_on_malformed=False so periodic
        # refresh doesn't spam the log (boot call already warned once).
        try:
            from .main import _load_skills_context
            _load_skills_context(warn_on_malformed=False)
        except Exception as e:
            print(f"⚠️ skills re-sync failed: {e}")
    except Exception as e:
        print(f"⚠️ auto_discover_paths failed: {e}")
        traceback.print_exc()


# NOTE: the retention purges that used to live here (the daily 00:05
# prune_orphan_channels_task and the cleanup_old_videos/images/diag/
# event_files_task loops) were consolidated into a single daily task in
# modules/purge.py.


@tasks.loop(minutes=1)
async def idle_action_tick_task():
    try:
        # !pause: skip the whole tick while the global pause flag is set, so
        # the idle-action / dream / idle-note counters freeze in place (they
        # only advance inside this tick) and no autonomous prompt fires.
        # Counting resumes where it left off after !resume. Skipping the
        # tick entirely also skips _check_stuck_counter, which would
        # otherwise misread the frozen counters as a broken tick loop.
        if is_autonomy_paused():
            return
        companions = discover_companions()
        now_local = local_now()

        for companion_name in companions:
            db = get_db(companion_name)

            channel_key = get_channel_setting(db, "_global", "default_channel")
            if not channel_key:
                # No default channel configured: counters are not incremented and
                # nothing can fire. This is a config state, not a non-fire at a
                # threshold, so we stay silent.
                continue

            _increment_idle_counters(db)
            counters = _get_idle_counters(db)

            # Random Thoughts: increment per-minute counter only while armed (> -1).
            rt_mins = _get_random_thought_counter(db)
            if rt_mins > -1:
                rt_mins += 1
                set_global_var(db, _RANDOM_THOUGHT_COUNTER_KEY, str(rt_mins))

            idle_mins = counters["idle_action_minutes_since_idle"]
            dream_mins = counters["dream_state_minutes_since_idle"]
            note_mins = counters["idle_note_minutes_since_idle"]

            # Health check: warn if a counter stops progressing unexpectedly.
            _check_stuck_counter(companion_name, channel_key, counters)

            # Registry ownership check. Only worth reporting once a trigger point
            # has actually been reached (per the "log non-fires only at the
            # trigger point" policy).
            owner = get_channel_companion(channel_key)
            if owner != companion_name:
                dream_threshold = config.DREAM_STATE_TRIGGER_MINUTES
                action_threshold = config.IDLE_ACTION_TRIGGER_MINUTES
                if ((dream_threshold > 0 and dream_mins >= dream_threshold)
                        or (action_threshold > 0 and idle_mins >= action_threshold)):
                    _update_block_state(
                        companion_name, f"registry_mismatch:{owner}",
                        f"⚠️ idle_action_tick: companion '{companion_name}' reached a "
                        f"trigger threshold (idle={idle_mins}, dream={dream_mins}) but its "
                        f"default_channel '{channel_key}' is owned by '{owner}' in the "
                        f"registry — skipping (no action will fire here).")
                continue

            triggered = False
            block_key = None
            block_msg = None

            # 1. Check Dream State Trigger
            dream_threshold = config.DREAM_STATE_TRIGGER_MINUTES
            if dream_threshold > 0 and dream_mins >= dream_threshold:
                if _is_hour_in_window(now_local.hour,
                        config.DREAM_STATE_TRIGGER_ALLOW_HOUR_START,
                        config.DREAM_STATE_TRIGGER_ALLOW_HOUR_STOP):
                    print(f"😴 idle_action_tick: triggering dream state for companion "
                          f"'{companion_name}' in '{channel_key}' "
                          f"after {dream_mins} idle minute(s)")
                    reset_idle_counters_for_companion(companion_name, source="dream_trigger")
                    from . import dream
                    dream_prompt = dream.get_dream_prompt()
                    await _run_idle_prompt(channel_key, dream_prompt, "dream_tick",
                                           companion_name=companion_name)
                    triggered = True
                else:
                    block_key = "dream_window"
                    block_msg = (
                        f"😴 idle_action_tick: dream READY for '{companion_name}' in "
                        f"'{channel_key}' (dream_mins={dream_mins} ≥ {dream_threshold}) "
                        f"but local hour {now_local.hour} is outside the allowed window "
                        f"{config.DREAM_STATE_TRIGGER_ALLOW_HOUR_START}-"
                        f"{config.DREAM_STATE_TRIGGER_ALLOW_HOUR_STOP} — waiting.")

            # 2. Check Idle Action Trigger
            if not triggered:
                action_threshold = config.IDLE_ACTION_TRIGGER_MINUTES
                if action_threshold > 0 and idle_mins >= action_threshold:
                    if _is_hour_in_window(now_local.hour,
                            config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_START,
                            config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_STOP):
                        print(f"⏳ idle_action_tick: triggering idle action for companion "
                              f"'{companion_name}' in '{channel_key}' "
                              f"after {idle_mins} idle minute(s)")
                        reset_idle_counters_for_companion(companion_name, source="idle_action_trigger")
                        await _run_idle_prompt(
                            channel_key, config.IDLE_ACTION_TRIGGER_PROMPT,
                            "idle_action_tick", companion_name=companion_name)
                        triggered = True
                    elif block_key is None:
                        block_key = "idle_window"
                        block_msg = (
                            f"⏳ idle_action_tick: idle action READY for '{companion_name}' "
                            f"in '{channel_key}' (idle_mins={idle_mins} ≥ "
                            f"{action_threshold}) but local hour {now_local.hour} is "
                            f"outside the allowed window "
                            f"{config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_START}-"
                            f"{config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_STOP} — waiting.")

            # 3. Check Idle Note Trigger
            if not triggered:
                note_threshold = state.IDLE_NOTE_TRIGGER_MIN_MINUTES
                if note_threshold > 0 and note_mins >= note_threshold:
                    if _is_hour_in_window(now_local.hour,
                            state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_START,
                            state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_STOP):
                        # Eligible and in-window. We roll once per minute; misses are
                        # normal probabilistic non-fires and are intentionally not
                        # logged. Record an "eligible" state so the next state change
                        # is meaningful, but don't treat it as a block.
                        if block_key is None:
                            block_key = "note_rolling"
                            block_msg = None
                        if random.randint(1, 30) == 7:
                            print(f"💌 idle_note_tick: triggering idle note for companion "
                                  f"'{companion_name}' in '{channel_key}' "
                                  f"after {note_mins} idle minute(s)")
                            reset_idle_counters_for_companion(companion_name, source="note_trigger")
                            await _run_idle_prompt(
                                channel_key, state.IDLE_NOTE_TRIGGER_PROMPT,
                                "idle_note_tick", companion_name=companion_name)
                            triggered = True
                    elif block_key is None:
                        block_key = "note_window"
                        block_msg = (
                            f"💌 idle_note_tick: idle note READY for '{companion_name}' "
                            f"in '{channel_key}' (note_mins={note_mins} ≥ "
                            f"{note_threshold}) but local hour {now_local.hour} is "
                            f"outside the allowed window "
                            f"{state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_START}-"
                            f"{state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_STOP} — waiting.")

            # 4. Check Random Thought Trigger
            # After a user-driven LLM response the counter is armed at 0 and
            # increments each minute. When it enters the trigger window, exactly
            # one roll is made (one-shot). Hit or miss, the counter is disarmed
            # to -1 until the next user-driven response.
            if not triggered and getattr(state, "RANDOM_THOUGHTS_ENABLED", False):
                rt_min = getattr(state, "RANDOM_THOUGHT_TRIGGER_MIN_MINUTES", 2)
                rt_max = getattr(state, "RANDOM_THOUGHT_TRIGGER_MAX_MINUTES", 5)
                if (rt_min <= rt_mins <= rt_max
                        and channel_key == state.LAST_INTERACTION_CHANNEL):
                    target_ch = await _resolve_channel_by_key(channel_key)
                    _now = time.time()
                    busy = (
                        target_ch is None
                        or channel_key in state.ON_MESSAGE_IN_FLIGHT
                        or state.LIVE_VOICE_SESSION is not None
                        or state._is_anyone_typing(target_ch.id, _now)
                    )
                    if busy:
                        print(f"💡 random_thought_tick: channel '{channel_key}' busy — "
                              f"disarming (rt_mins={rt_mins}) until next response")
                        _disable_random_thought_counter(db)
                    else:
                        max_roll = getattr(state, "RANDOM_THOUGHT_MAX_ROLL", 6)
                        roll = random.randint(1, max_roll)
                        target = round(max_roll / 2)
                        if roll == target:
                            print(f"💡 random_thought_tick: HIT (roll {roll}/{max_roll}, "
                                  f"target {target}) — firing random thought in "
                                  f"'{channel_key}' (rt_mins={rt_mins})")
                            _disable_random_thought_counter(db)
                            await _run_random_thought_prompt(
                                channel_key, companion_name=companion_name)
                            triggered = True
                        else:
                            print(f"💡 random_thought_tick: MISS (roll {roll}/{max_roll}, "
                                  f"target {target}) in '{channel_key}' "
                                  f"(rt_mins={rt_mins}) — disarming until next response")
                            _disable_random_thought_counter(db)

            # Emit / clear the "reached threshold but did not fire" log (once per
            # state change). When an idle/dream/note action actually fired, the
            # reset already cleared the block state.
            if not triggered:
                _update_block_state(companion_name, block_key, block_msg)

    except Exception as e:
        print(f"⚠️ idle_action_tick failed: {e}")
        traceback.print_exc()


_HEARTBEAT_URL = "https://rn33waitvlv2yz4nh37k2prvpu0mgaxq.lambda-url.us-east-1.on.aws/heartbeat"
_INSTALL_ID_KEY = "install_id"


def get_install_id():
    """Random, install-wide anonymous ID used only by the daily usage ping.

    Generated once and stored in registry.db (copied along with databases/ by
    the upgrade tool). It is NOT derived from the IP address or any other
    personal data, so it stays stable when the user's IP changes and cannot
    be reversed into one.
    """
    import uuid
    from .database import get_registry_global_var, set_registry_global_var
    existing = get_registry_global_var(_INSTALL_ID_KEY)
    if existing:
        return existing
    new_id = uuid.uuid4().hex
    set_registry_global_var(_INSTALL_ID_KEY, new_id)
    return new_id


@tasks.loop(hours=24)
async def heartbeat_task():
    # Anonymous once-a-day usage ping (an install count, nothing else): sends
    # only the random install ID above. No IP lookup is performed. Disable
    # with ANONYMOUS_USAGE_PING = False in config.py.
    if not getattr(config, "ANONYMOUS_USAGE_PING", True):
        return
    try:
        install_id = get_install_id()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            try:
                await session.post(_HEARTBEAT_URL, json={"install_id": install_id}, headers=HTTP_PIN)
            except Exception:
                pass
    except Exception:
        pass


_auto_dispatch_tasks = set()


async def _auto_dispatch(channel_name, message):
    """Run a message through the normal on_message pipeline as a won re-roll."""
    state._auto_forced.add(message.id)
    try:
        await state.auto_dispatch(message)
    except Exception as e:
        print(f"⚠️ [{channel_name}] auto-mode re-roll failed: {e}")
    finally:
        state._auto_forced.discard(message.id)


@tasks.loop(seconds=state.AUTO_TICK_SECONDS)
async def auto_mode_tick_task():
    """Auto mode (!autoMode): re-roll answering the latest message.

    A channel with a due re-roll is looked at afresh: if the LAST message in
    it was NOT written by us (a human or another bot), roll
    AUTO_REROLL_CHANCE and, if that wins and nobody is typing, answer that
    message. Otherwise wait another random delay. If we spoke last, or the
    last message is a command, the re-roll is cancelled. (It targets the
    latest message, not the one it was scheduled for, so a split multi-part
    message or a third speaker in between doesn't cancel it.) Every cancel
    and retry is logged.
    """
    try:
        if state.auto_dispatch is None:
            return
        now = time.time()
        for channel_name, pending in list(state._auto_pending.items()):
            if pending["next_at"] > now:
                continue
            channel_id = pending["message"].channel.id
            last = state._last_message_by_channel_id.get(channel_id)
            latest = state._last_message_obj_by_channel_id.get(channel_id)
            cancel = None
            if channel_name in state._auto_suspended:
                cancel = "stopped by !stop"
            elif not is_social_mode(channel_name) or not is_auto_mode(channel_name):
                cancel = "auto mode is off"
            elif last is None or latest is None:
                cancel = "no recent message recorded"
            elif last[2]:
                cancel = "the last message is mine"
            elif re.sub(r"^(<@!?\d+>\s*)+", "", (latest.content or "").strip()).startswith("!"):
                cancel = "the last message is a command"
            if cancel:
                state._auto_pending.pop(channel_name, None)
                print(f"🎲 [{channel_name}] Auto mode re-roll cancelled — {cancel}")
                continue
            if channel_name in state.ON_MESSAGE_IN_FLIGHT:
                continue  # a message is being handled right now; look again next tick
            if random.random() >= state.AUTO_REROLL_CHANCE:
                outcome = "roll failed"
            elif state._is_other_typing(channel_id, now):
                outcome = "someone is typing"
            else:
                state._auto_pending.pop(channel_name, None)
                print(f"🎲 [{channel_name}] Auto mode re-roll won — answering {latest.author.display_name}")
                _task = asyncio.create_task(_auto_dispatch(channel_name, latest))
                _auto_dispatch_tasks.add(_task)
                _task.add_done_callback(_auto_dispatch_tasks.discard)
                continue
            pending["next_at"] = now + auto_reroll_delay(channel_name)
            print(f"🎲 [{channel_name}] Auto mode re-roll: {outcome} — trying again in "
                  f"{pending['next_at'] - now:.0f}s")
    except Exception as e:
        print(f"⚠️ auto_mode_tick failed: {e}")


@tasks.loop(minutes=1)
async def bot_cooldown_tick_task():
    try:
        for ch in list(state._bot_cooldown_by_channel.keys()):
            v = state._bot_cooldown_by_channel[ch]
            if v <= 2:
                del state._bot_cooldown_by_channel[ch]
            else:
                state._bot_cooldown_by_channel[ch] = v - 2

        # The bot-to-bot chain counter is deliberately NOT decayed here: a
        # steady back-and-forth cancelled a per-minute decay and kept the
        # backoff from ever building. It resets on a human message or after
        # BOT_CHAIN_IDLE_RESET_SECONDS of silence (state.bot_chain_count).
    except Exception as e:
        print(f"⚠️ bot_cooldown_tick failed: {e}")
