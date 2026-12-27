# ============================================
# Alcove — commands.py
# Discord ! command handlers
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
import asyncio
import base64
import datetime
import discord
import io
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import config
from . import provider
from . import state
from . import idle
from .voice_turn import process_live_voice_utterance
from .database import (
    get_channel_setting, set_channel_setting,
    clear_channel_setting,
    get_recent_messages, get_anchored_memories,
    add_anchored_memory, remove_anchored_memory,
    list_anchored_memories, rename_channel,
    reset_channel_settings, reset_all_channel_settings,
    list_channel_settings_by_prefix,
    get_global_var, set_global_var,
    delete_global_var, list_global_vars,
    get_db, get_channel_companion, set_channel_companion,
    is_social_mode, set_social_mode, clear_social_mode,
    is_auto_mode, set_auto_mode, clear_auto_mode,
    get_social_mode_focus, set_social_mode_focus, clear_social_mode_focus,
    is_autonomy_paused, set_autonomy_paused, clear_autonomy_paused,
    list_crontab_entries, delete_crontab_entry, update_crontab_entry, get_crontab_entry,
    set_crontab_last_fired, reset_crontab_fail_count,
)
from .utils import safe_send_chunked, build_channel_key, compression_env_state, local_now, estimate_tokens, msg_tokens
from .companions import get_locations_for_companion, load_file_content
from .llm_prompt_builder import (
    build_llm_main_prompt, build_trimmed_history_for_payload, compose_full_messages,
    get_image_response, get_video_response,
)
from .video_delivery import deliver_video
from .image_delivery import deliver_image

# Matches !M<n> or !m<n>; the handler checks the configured range.
# Group 1: the macro number; group 2: anything after the macro token.
_MACRO_RE = re.compile(r"^!m(\d+)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
MACRO_MIN = 1
MACRO_MAX = 50

# Trailing attachment-tag cluster on saved user rows ("[image] [audio]
# [video]", any non-empty subset, in save order — see build_multimodal_user_
# content / live-voice accumulate saves). Used by !regen to strip the markers
# from the recovered prompt and to gate attachment carry: only turns saved
# with media tags may re-attach media on regeneration.
_MEDIA_TAG_CLUSTER_RE = re.compile(
    r"\[(?:image|audio|video)\](?: \[(?:image|audio|video)\])*$"
)
from .voice import voice_manager, voice_provider


def _describe_cron(when):
    # Plain-English rendering of a 5-field cron string for !task/!tasks.
    # Returns None if the library is unavailable or the expression can't
    # be described, so callers can fall back to the raw expression.
    try:
        from cron_descriptor import ExpressionDescriptor, Options, CasingTypeEnum
        # Pass everything through the constructor: supplying locale_code here
        # suppresses cron_descriptor's "no system locale" fallback warning.
        opts = Options(
            CasingTypeEnum.Sentence,
            verbose=True,                   # always include the day clause ("every day", etc.)
            use_24hour_time_format=False,   # 12-hour clock: "At 09:30 PM, every day"
            locale_code="en_US",
        )
        return ExpressionDescriptor(when, opts).get_description()
    except ImportError:
        return None
    except Exception:
        return None


def _compute_next_fire(event_type, when, now_local, last_fired=None):
    # Human-readable "next fire" string for !tasks output.
    #  recurring: croniter.get_next(now) → "YYYY-MM-DD HH:MM"
    #  once:      show the stored ISO fire time (or note if already fired)
    if event_type == "once":
        if last_fired:
            return f"{when} (fired {last_fired[:19]}, retrying)"
        return when
    if event_type == "recurring":
        try:
            from croniter import croniter
            cron = croniter(when, now_local)
            nxt = cron.get_next(datetime.datetime, start_time=now_local)
            return nxt.strftime("%Y-%m-%d %H:%M")
        except ImportError:
            return "(croniter not installed)"
        except Exception as e:
            return f"(invalid cron: {e})"
    return "(unknown)"


def _build_context_detailed(layers, history, channel_name, current_context_limit, estimate_tokens, msg_tokens):
    layer_tokens = {}
    for name, text in layers.items():
        layer_tokens[name] = estimate_tokens(text, channel_key=channel_name)

    history_tokens = sum(msg_tokens(msg, channel_key=channel_name) for msg in history)
    layer_tokens["Session Context"] = history_tokens

    system_total = sum(layer_tokens.values())
    variable_space = current_context_limit - system_total

    BAR_WIDTH = 20

    label_order = [
        "System Prompt",
        "Secondary Instructions",
        "Tool & Skill Defs",
        "Reference Context",
        "History Context",
        "Dynamic Files",
        "Memory Anchors",
        "Session Context",
    ]

    bar_labels = {
        "System Prompt": "S",
        "Secondary Instructions": "I",
        "Tool & Skill Defs": "T",
        "History Context": "H",
        "Reference Context": "R",
        "Dynamic Files": "D",
        "Memory Anchors": "M",
        "Session Context": "SC",
    }

    rows = []
    bar_letters = []
    bar_sizes = []
    for name in label_order:
        t = layer_tokens.get(name, 0)
        if name == "Dynamic Files" and t == 0:
            continue
        filled = int((t / current_context_limit) * BAR_WIDTH) if current_context_limit else 0
        filled = max(filled, 1) if t > 0 else 0
        bar = "▓" * filled + "░" * (BAR_WIDTH - filled)
        label = name
        if name == "Session Context":
            n_msgs = len(history)
            n_text = f"{n_msgs:,}" if n_msgs < 10000 else f"{n_msgs // 1000}k"
            label = f"{name} ({n_text})"
        rows.append(f"`{label:<22s} {bar}  ~{t:,}`")
        bar_letters.append(bar_labels[name])
        bar_sizes.append(t)

    variable_filled = int((variable_space / current_context_limit) * BAR_WIDTH) if current_context_limit else 0
    variable_filled = max(variable_filled, 0)
    variable_bar = "░" * variable_filled + "·" * (BAR_WIDTH - variable_filled)
    rows.append(f"`{'Variable Space':<22s} {variable_bar}  ~{variable_space:,}`")

    stacked_parts = []
    for letter, size in zip(bar_letters, bar_sizes):
        seg_len = max(int((size / current_context_limit) * BAR_WIDTH), len(letter)) if size > 0 else 0
        stacked_parts.append((letter, seg_len))
    used_len = sum(seg_len for _, seg_len in stacked_parts)
    free_len = BAR_WIDTH - used_len
    if free_len > 0:
        stacked_parts.append(("·", free_len))
    stacked_bar = "[" + "|".join(letter * seg_len for letter, seg_len in stacked_parts) + "]"

    warning = ""
    if variable_space < 1000:
        warning = "\n⚠️ **Context is at maximum — older message history is being scrolled out.**"

    return (
        f"**Context** (`{channel_name}`)\n"
        f"Budget: **{current_context_limit:,}** tokens\n\n"
        + "\n".join(rows) +
        f"\n`{stacked_bar}`\n"
        f"Used **~{system_total:,}** — Headroom **~{variable_space:,}**{warning}"
    )


def _build_channel_settings_block(db, channel_name):
    lines = [f"**Channel Settings** (`{channel_name}`)"]

    lines.append("────────────────────")
    lines.append("**Modes**")

    mode_entries = [
        ("memory_enabled", state.MEMORY_ENABLED, "!knowledge", "!noKnowledge"),
        ("anchors_enabled", True, "!anchors", "!noAnchors"),
        ("search_references_enabled", config.SEARCH_REFERENCES_ENABLED, "!search", "!noSearch"),
        ("inputs_enabled", True, "!inputs", "!noInputs"),
        ("haptics_enabled", config.HAPTIC_ENABLED, "!haptics", "!noHaptics"),
        ("debug_enabled", False, "!debug", "!noDebug"),
        ("voice_prompt_injection", True, "!voicePrompt", "!noVoicePrompt"),
    ]
    for param, default_on, on_cmd, off_cmd in mode_entries:
        raw = get_channel_setting(db, channel_name, param)
        is_on = (raw == "1") if raw is not None else default_on
        cmd_name = on_cmd if is_on else off_cmd
        lines.append(f"`{cmd_name}`")

    social_on = is_social_mode(channel_name)
    social_cmd = "!socialMode" if social_on else "!noSocialMode"
    lines.append(f"`{social_cmd}`")

    lines.append("────────────────────")
    lines.append("**Overrides**")

    text_model_raw = get_channel_setting(db, channel_name, "text_model")
    text_lock = get_channel_setting(db, channel_name, "text_provider_lock")
    text_display = text_model_raw if text_model_raw is not None else config.CURRENT_TEXT_MODEL
    text_lock_suffix = f" (providerLock: {text_lock})" if text_lock else ""
    lines.append(f"`!model` — {text_display}{text_lock_suffix}")

    image_raw = get_channel_setting(db, channel_name, "image_model")
    image_lock = get_channel_setting(db, channel_name, "image_provider_lock")
    image_display = image_raw if image_raw is not None else config.CURRENT_IMAGE_MODEL
    image_lock_suffix = f" (providerLock: {image_lock})" if image_lock else ""
    lines.append(f"`!imageModel` — {image_display}{image_lock_suffix}")

    video_raw = get_channel_setting(db, channel_name, "video_model")
    video_lock = get_channel_setting(db, channel_name, "video_provider_lock")
    video_display = video_raw if video_raw is not None else (config.CURRENT_VIDEO_MODEL or "(not set)")
    video_lock_suffix = f" (providerLock: {video_lock})" if video_lock else ""
    lines.append(f"`!videoModel` — {video_display}{video_lock_suffix}")

    voice_raw = get_channel_setting(db, channel_name, "voice_text_model")
    voice_lock = get_channel_setting(db, channel_name, "voice_text_provider_lock")
    voice_display = voice_raw if voice_raw is not None else config.VOICE_CURRENT_TEXT_MODEL
    voice_lock_suffix = f" (providerLock: {voice_lock})" if voice_lock else ""
    lines.append(f"`!voiceTextModel` — {voice_display}{voice_lock_suffix}")

    voice_id_raw = get_channel_setting(db, channel_name, "elevenlabs_voice_id")
    voice_id_display = voice_id_raw if voice_id_raw is not None else config.VOICE_ID
    lines.append(f"`!voiceModelID` — {voice_id_display}")

    tts_model_raw = get_channel_setting(db, channel_name, "voice_tts_model")
    tts_model_display = tts_model_raw if tts_model_raw is not None else getattr(config, "VOICE_TTS_MODEL", "N/A")
    lines.append(f"`!voiceModel` — {tts_model_display}")

    reasoning_raw = get_channel_setting(db, channel_name, "reasoning_effort")
    reasoning_display = reasoning_raw if reasoning_raw is not None else config.REASONING_LEVEL
    no_display = get_channel_setting(db, channel_name, "reasoning_no_display")
    no_display_tag = " (Display)" if not no_display else ""
    lines.append(f"`!reasoning` — {reasoning_display}{no_display_tag}")

    temp_raw = get_channel_setting(db, channel_name, "temperature")
    if temp_raw is None:
        temp_display = f"{config.TEMPERATURE}"
    else:
        try:
            temp_display = f"{float(temp_raw)}"
        except (ValueError, TypeError):
            temp_display = temp_raw
    lines.append(f"`!temperature` — {temp_display}")

    topk_raw = get_channel_setting(db, channel_name, "top_k")
    if topk_raw is None:
        topk_display = f"{getattr(config, 'TOP_K', 0)}"
    else:
        try:
            topk_display = f"{int(topk_raw)}"
        except (ValueError, TypeError):
            topk_display = topk_raw
    lines.append(f"`!topk` — {topk_display}")

    reminder_interval = get_channel_setting(db, channel_name, "reminder_interval")
    if reminder_interval and get_channel_setting(db, channel_name, "reminder_text"):
        lines.append(f"`!reminder` — every {reminder_interval} messages")
    else:
        lines.append("`!reminder` — off")

    lines.append("────────────────────")
    lines.append("**Dynamic Files**")
    rows = list_channel_settings_by_prefix(db, channel_name, "dynamic_file_")
    if not rows:
        lines.append("(none)")
    else:
        for _param, path in rows:
            lines.append(f"• `{path}`")

    return "\n".join(lines)


async def _voice_preflight_warning(db, channel_name):
    # Silent pre-flight for !join/!joinLive: verify the channel's voice
    # setup before voice mode is used (ElevenLabs or OpenRouter, per
    # VOICE_MODE_PROVIDER). Only warns when we're CERTAIN something is
    # broken (no API key, out of credits, or a confirmed-invalid voice
    # ID); unverifiable states (scoped key, network blip) stay silent so
    # there are no false alarms. Returns a string to append to the join
    # confirmation (leading blank line, one warning per paragraph), or ""
    # when everything is fine.
    try:
        provider = voice_provider()
        if not provider:
            # Voice mode is disabled — !join/!joinLive are gated before
            # the pre-flight runs; this is just the defensive backstop.
            return ""
        if provider == "elevenlabs":
            return await _voice_preflight_elevenlabs(db, channel_name)
        return await _voice_preflight_openrouter()
    except Exception as e:
        # Never block or delay a join over the pre-flight itself.
        print(f"⚠️ voice pre-flight check failed: {e}")
        return ""


async def _voice_preflight_elevenlabs(db, channel_name):
    if not (config.ELEVENLABS_API_KEY and str(config.ELEVENLABS_API_KEY).strip()):
        return ("\n\n*⚠️ No ElevenLabs API key configured — voice replies "
                "won't work. Add one in config.py and restart.*")
    from .voice import get_elevenlabs_subscription, validate_elevenlabs_voice_id
    # Fire both checks concurrently — each is a cheap GET (~300ms).
    sub_task = asyncio.create_task(get_elevenlabs_subscription())
    voice_id = get_channel_setting(
        db, channel_name, "elevenlabs_voice_id", config.VOICE_ID,
    )
    vid_task = None
    if voice_id and str(voice_id).strip():
        vid_task = asyncio.create_task(
            validate_elevenlabs_voice_id(str(voice_id).strip()))
    warnings = []
    sub = await sub_task
    if sub and not sub.get("error") and sub.get("remaining", 0) <= 0:
        warnings.append(
            "*⚠️ Out of ElevenLabs credits — voice replies won't work "
            "until you top up (try !credits).*")
    if vid_task is not None:
        ok, info = await vid_task
        if ok is False:
            warnings.append(
                f"*⚠️ {info}. Spoken replies won't work until then.*")
    if not warnings:
        return ""
    return "\n\n" + "\n\n".join(warnings)


async def _voice_preflight_openrouter():
    from .voice import get_openrouter_credits
    if not (config.OPENROUTER_KEY and str(config.OPENROUTER_KEY).strip()):
        return ("\n\n*⚠️ No OpenRouter API key configured — voice replies "
                "won't work. Add one in config.py and restart.*")
    credits = await get_openrouter_credits()
    warnings = []
    if credits and not credits.get("error") and credits.get("remaining", 0) <= 0:
        warnings.append(
            "*⚠️ Out of OpenRouter credits — voice replies won't work "
            "until you top up (try !credits).*")
    if not warnings:
        return ""
    return "\n\n" + "\n\n".join(warnings)


async def _do_join_live(message, channel_name, db, client=None):
    # Start a live voice session on the author's current voice channel.
    # Body extracted verbatim from the !joinLive handler (single source of
    # truth — also used by !joinLiveFrom). Returns True if the session
    # started, False otherwise; every failure path sends its own message.
    from . import voice_live
    if not voice_provider():
        await message.channel.send(
            '*🎙️ Voice mode is disabled. Set VOICE_MODE_PROVIDER to '
            '"elevenlabs" or "openrouter" in config.py and restart to enable it.*'
        )
        return False
    if not voice_live.dependencies_available():
        missing = ", ".join(voice_live.missing_dependencies())
        await message.channel.send(
            f"*Live voice unavailable — missing/broken optional deps: {missing}. "
            f"Run the setup wizard (`sh wizard.command` on Mac/Linux, "
            f"`wizard.bat` on Windows) and choose option 3 "
            f"(Install / Update Dependencies).*"
        )
        return False
    if not (message.author.voice and message.author.voice.channel):
        await message.channel.send("*You need to be in a voice channel first.*")
        return False
    # Auto-switch: if a push-to-talk voice connection is active, leave it
    # first so the live session can take over the guild's voice client.
    # The user shouldn't have to !leave first.
    if voice_manager.is_connected(guild=message.guild):
        await message.channel.send("*Switching from voice to live voice mode…*")
        await voice_manager.leave(guild=message.guild)
    # Self-heal: if a previous LiveVoiceSession lingers (active or broken),
    # tear it down and start fresh instead of bailing — mirrors how !join
    # force-reconnects via VoiceManager.
    if state.LIVE_VOICE_SESSION is not None:
        prev = state.LIVE_VOICE_SESSION
        state.LIVE_VOICE_SESSION = None
        was_active = prev.is_active()
        try:
            await prev.stop()
        except Exception as e:
            print(f"⚠️ live voice cleanup error: {e}")
        tag = "" if was_active else " (stale)"
        await message.channel.send(f"*Cleaning up previous live voice session{tag}…*")

    live_text_channel = message.channel
    live_channel_name = channel_name

    # Kick off the ElevenLabs pre-flight (key/credits/voice ID) before the
    # session handshake so both run concurrently; the result is appended to
    # the join confirmation below.
    _preflight_task = asyncio.create_task(
        _voice_preflight_warning(db, live_channel_name))

    async def _on_utterance(wav_bytes, member):
        await process_live_voice_utterance(
            wav_bytes, member, live_channel_name, live_text_channel,
            client=client,
        )

    session = voice_live.LiveVoiceSession(
        silence_ms=state.LIVEVOICE_SILENCE_MS,
        idle_timeout_min=state.LIVEVOICE_IDLE_TIMEOUT_MIN,
        single_user=state.LIVEVOICE_SINGLE_USER,
        min_utterance_ms=state.LIVEVOICE_MIN_UTTERANCE_MS,
        on_utterance=_on_utterance,
    )
    try:
        await session.start(
            message.author.voice.channel,
            text_channel=live_text_channel,
            author=message.author,
            loop=asyncio.get_running_loop(),
        )
    except Exception as e:
        await message.channel.send(f"*Failed to start live voice: {e}*")
        # Consume the pre-flight task so it can't dangle; its result is
        # moot since the join failed and no confirmation is sent.
        try:
            await _preflight_task
        except Exception:
            pass
        try:
            await session.stop()
        except Exception:
            pass
        return False

    state.LIVE_VOICE_SESSION = session
    # Defensive: clear any stale accumulated images from a prior session
    # in this channel so they don't leak into the new session's first trigger.
    state._accumulated_images_by_channel.pop(live_channel_name, None)
    _accumulate_note = ""
    if state.LIVEVOICE_SEND_PHRASE:
        _accumulate_note = (
            f" Accumulate mode ON — say/type `{state.LIVEVOICE_SEND_PHRASE}` "
            f"to trigger a response; everything else is saved to history "
            f"without inference until then. "
        )
        _response_note = (
            f"Speak normally — messages accumulate until you say/type the phrase. "
        )
    else:
        _response_note = (
            f"Speak normally; I'll respond after a {session.silence_ms}ms pause. "
        )
    _preflight = ""
    try:
        _preflight = await _preflight_task
    except Exception:
        pass
    await message.channel.send(
        f"*🎙️ Live voice mode — joined **{message.author.voice.channel.name}**. "
        f"{_accumulate_note}"
        f"{_response_note}"
        f"Auto-disconnects after {session.idle_timeout_min} min of silence. "
        f"Use `!leave` to stop.*{_preflight}"
    )
    return True


def _validate_copy_source(db, channel_name, guild_name, raw_content, usage_cmd):
    # Parse + validate the <channel_name> argument shared by
    # !copyContextFrom and !joinLiveFrom (logic extracted verbatim from
    # the !copyContextFrom handler). Returns (source_channel_key, None)
    # when the copy can proceed, or (None, error_message) on a usage error,
    # a same-channel copy, or an empty source channel; the caller sends
    # error_message.
    parts = raw_content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return None, f"Usage: `{usage_cmd} <channel_name>`"
    source_channel = build_channel_key(guild_name, parts[1].strip())
    if source_channel == channel_name:
        return None, "You're already in that channel, silly. 🙃 Pick a *different* channel to copy from!"
    cursor = db.cursor()
    # Check that the source channel has messages
    cursor.execute(
        "SELECT COUNT(*) FROM messages WHERE channel = ?",
        (source_channel,)
    )
    if cursor.fetchone()[0] == 0:
        return None, f"*No messages found in channel '{source_channel}'.*"
    return source_channel, None


def _stamp_last_journal_datetime(db, channel_name):
    # Record the current local time as the channel's last_journal_datetime so
    # the next journal entry's date-range header starts from this moment
    # instead of the previous journal write. Used by !clear: the entry that
    # follows only covers post-clear content. Uses the same local-time
    # computation and %Y-%m-%d-%H-%M-%S format as execute_autojournal.
    # Soft-fail: a settings error must never break the command that called
    # this.
    try:
        now_local = local_now()
        set_channel_setting(db, channel_name, "last_journal_datetime",
                            now_local.strftime("%Y-%m-%d-%H-%M-%S"))
    except Exception as e:
        print(f"⚠️ failed to stamp last_journal_datetime for {channel_name}: {e}")


async def _do_copy_source_copy(db, message, channel_name, source_channel):
    # Erase channel_name's history, copy all messages from source_channel
    # (DB work + recap message extracted verbatim from the !copyContextFrom
    # handler so !joinLiveFrom can reuse it). Assumes _validate_copy_source
    # already approved the source channel.
    cursor = db.cursor()
    # Clear current channel
    cursor.execute(
        "DELETE FROM messages WHERE channel = ?",
        (channel_name,)
    )
    # Copy messages from source channel with new IDs
    cursor.execute(
        "INSERT INTO messages (timestamp, channel, role, name, content) "
        "SELECT timestamp, ?, role, name, content FROM messages "
        "WHERE channel = ? ORDER BY id",
        (channel_name, source_channel)
    )
    db.commit()
    # Inherit the source channel's journal-range state: the copied
    # conversation determines when the last journal write "was", so the
    # next entry's range starts from the source's stamp. No source
    # stamp → clear ours so the next entry falls back to single-date.
    # Soft-fail: a settings error must never break the copy command.
    try:
        src_stamp = get_channel_setting(db, source_channel, "last_journal_datetime")
        if src_stamp:
            set_channel_setting(db, channel_name, "last_journal_datetime", src_stamp)
        else:
            clear_channel_setting(db, channel_name, "last_journal_datetime")
    except Exception as e:
        print(f"⚠️ failed to inherit last_journal_datetime from {source_channel}: {e}")
    # Find the last assistant response in the newly copied messages
    cursor.execute(
        "SELECT content FROM messages WHERE channel = ? AND role = 'assistant' "
        "ORDER BY id DESC LIMIT 1",
        (channel_name,)
    )
    row = cursor.fetchone()
    last_response = row[0] if row else "(no prior response found)"
    header = f"*Picking up where we left off from channel {source_channel}. My last response was:*\n\n"
    await safe_send_chunked(message.channel, header + last_response)


_commands = {}


def _command(name, *, takes_args=False):
    def register(handler):
        _commands[name] = (handler, takes_args)
        return handler
    return register


def _model_and_lock(argument):
    argument = argument.strip()
    match = re.search(r'\s+providerLock:\s*(\S+)', argument, re.IGNORECASE)
    if match:
        return argument[:match.start()].strip(), match.group(1)
    return argument, None


@_command("!model", takes_args=True)
async def _cmd_model(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        new_model, provider_lock = _model_and_lock(parts[1])
        set_channel_setting(ctx.db, ctx.channel_name, "text_model", new_model)
        # Invalidate any persisted per-channel context limit AND its model
        # fingerprint + refresh timestamp so the next resolve re-runs
        # auto-adjust against the new model. The limit write itself is
        # centralized in context._resolve_context_limit (single source of
        # truth for the model_ctx − reserve formula, the fingerprint, and
        # the refresh timestamp — avoids dual-write-path drift).
        clear_channel_setting(ctx.db, ctx.channel_name, "context_token_limit")
        clear_channel_setting(ctx.db, ctx.channel_name, "context_token_model")
        clear_channel_setting(ctx.db, ctx.channel_name, "context_limit_refreshed_at")
        if provider_lock:
            set_channel_setting(ctx.db, ctx.channel_name, "text_provider_lock", provider_lock)
        else:
            clear_channel_setting(ctx.db, ctx.channel_name, "text_provider_lock")
        lock_display = f" (provider preference: {provider_lock})" if provider_lock else ""
        await message.channel.send(
            f"*Switched text model for `{ctx.channel_name}` to **{new_model}**{lock_display}*"
        )

        # Auto-adjust context limit via _resolve_context_limit (does the
        # provider lookup, writes the limit + fingerprint + timestamp,
        # and prints the console log — all in one place). We read back the
        # result for the Discord usage report.
        if config.AUTO_CONTEXT_ADJUST:
            from . import context as _context_mod
            new_limit = await _context_mod._resolve_context_limit(
                ctx.db, ctx.channel_name, new_model, auto_context=True
            )
            if new_limit != config.MAX_CONTEXT_TOKENS:
                # Lookup succeeded (returned a limit below the global max).
                # Report headroom against the freshly-resolved limit.
                try:
                    main_block, _ = build_llm_main_prompt(ctx.db, ctx.channel_name, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=is_social_mode(ctx.channel_name),
                                                          companion_name=ctx.active_companion)
                    history = build_trimmed_history_for_payload(
                        ctx.db, ctx.channel_name, main_block, context_limit=new_limit,
                        channel_key=ctx.channel_name, model=new_model
                    )
                    full_messages = compose_full_messages(main_block, history)
                    used_tokens = sum(msg_tokens(m, channel_key=ctx.channel_name) for m in full_messages)
                    remaining = new_limit - used_tokens

                    ctx_msg = (
                        f"*📐 Auto-adjusted context limit to **{new_limit:,}**.\n"
                        f"Current usage: ~{used_tokens:,} tokens — "
                        f"**~{remaining:,}** tokens remaining.*"
                    )
                    if remaining < 0:
                        ctx_msg += (
                            f"\n*⚠️ Current session history exceeds the new limit by "
                            f"~{abs(remaining):,} tokens. Older messages will be "
                            f"trimmed from context on the next prompt.*"
                        )
                    await message.channel.send(ctx_msg)
                except Exception as e:
                    await message.channel.send(
                        f"*ℹ️ Auto-adjusted context limit to **{new_limit:,}** "
                        f"but could not compute usage: {e}*"
                    )
            else:
                # _resolve_context_limit returned the global max — either
                # the provider returned no context_length for this model or
                # the lookup failed. _resolve_context_limit already logged
                # the failure to the console.
                await message.channel.send(
                    f"*ℹ️ No context length found for `{new_model}` on {provider.provider_name()} — "
                    f"context limit unchanged (using global default {config.MAX_CONTEXT_TOKENS:,}).*"
                )
    else:
        text_lock = get_channel_setting(ctx.db, ctx.channel_name, "text_provider_lock")
        image_lock = get_channel_setting(ctx.db, ctx.channel_name, "image_provider_lock")
        video_lock = get_channel_setting(ctx.db, ctx.channel_name, "video_provider_lock")
        text_display = f"**{ctx.current_text_model}**" + (f" (provider preference: {text_lock})" if text_lock else "")
        image_display = f"**{ctx.current_image_model}**" + (f" (provider preference: {image_lock})" if image_lock else "")
        video_display = (f"**{ctx.current_video_model}**" if ctx.current_video_model else "*(not configured)*") + (f" (provider preference: {video_lock})" if video_lock else "")
        await message.channel.send(
            f"*Text: {text_display} | Image: {image_display} | Video: {video_display} (`{ctx.channel_name}`)*"
        )
    return True


@_command("!imagemodel", takes_args=True)
async def _cmd_imagemodel(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        new_model, provider_lock = _model_and_lock(parts[1])
        set_channel_setting(ctx.db, ctx.channel_name, "image_model", new_model)
        if provider_lock:
            set_channel_setting(ctx.db, ctx.channel_name, "image_provider_lock", provider_lock)
        else:
            clear_channel_setting(ctx.db, ctx.channel_name, "image_provider_lock")
        lock_display = f" (provider preference: {provider_lock})" if provider_lock else ""
        await message.channel.send(
            f"*Switched image model for `{ctx.channel_name}` to **{new_model}**{lock_display}*"
        )
    else:
        image_lock = get_channel_setting(ctx.db, ctx.channel_name, "image_provider_lock")
        image_display = f"**{ctx.current_image_model}**" + (f" (provider preference: {image_lock})" if image_lock else "")
        await message.channel.send(
            f"*Currently using {image_display} (`{ctx.channel_name}`)*"
        )
    return True


@_command("!videomodel", takes_args=True)
async def _cmd_videomodel(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        new_model, provider_lock = _model_and_lock(parts[1])
        set_channel_setting(ctx.db, ctx.channel_name, "video_model", new_model)
        if provider_lock:
            set_channel_setting(ctx.db, ctx.channel_name, "video_provider_lock", provider_lock)
        else:
            clear_channel_setting(ctx.db, ctx.channel_name, "video_provider_lock")
        lock_display = f" (provider preference: {provider_lock})" if provider_lock else ""
        await message.channel.send(
            f"*Switched video model for `{ctx.channel_name}` to **{new_model}**{lock_display}*"
        )
    else:
        video_lock = get_channel_setting(ctx.db, ctx.channel_name, "video_provider_lock")
        video_display = f"**{ctx.current_video_model}**" if ctx.current_video_model else "*(not configured)*"
        video_display += f" (provider preference: {video_lock})" if video_lock else ""
        await message.channel.send(
            f"*Currently using {video_display} (`{ctx.channel_name}`)*"
        )
    return True


@_command("!voicetextmodel", takes_args=True)
async def _cmd_voicetextmodel(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        new_model, provider_lock = _model_and_lock(parts[1])
        set_channel_setting(ctx.db, ctx.channel_name, "voice_text_model", new_model)
        if provider_lock:
            set_channel_setting(ctx.db, ctx.channel_name, "voice_text_provider_lock", provider_lock)
        else:
            clear_channel_setting(ctx.db, ctx.channel_name, "voice_text_provider_lock")
        lock_display = f" (provider preference: {provider_lock})" if provider_lock else ""
        await message.channel.send(
            f"*Switched voice text model for `{ctx.channel_name}` to **{new_model}**{lock_display}*"
        )
    else:
        voice_lock = get_channel_setting(ctx.db, ctx.channel_name, "voice_text_provider_lock")
        voice_display = f"**{ctx.current_voice_model}**" + (f" (provider preference: {voice_lock})" if voice_lock else "")
        await message.channel.send(
            f"*Voice text model for `{ctx.channel_name}`: {voice_display} "
            f"(default **{config.VOICE_CURRENT_TEXT_MODEL}**)*"
        )
    return True


@_command("!voicemodelid", takes_args=True)
async def _cmd_voicemodelid(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        new_voice_id = parts[1].strip()
        if voice_provider() == "elevenlabs":
            from .voice import validate_elevenlabs_voice_id
            ok, info = await validate_elevenlabs_voice_id(new_voice_id)
            if ok is False:
                await message.channel.send(
                    f"*⚠️ Couldn't set voice ID for `{ctx.channel_name}`: {info}. "
                    f"Nothing was saved.*"
                )
                return True
            set_channel_setting(ctx.db, ctx.channel_name, "elevenlabs_voice_id", new_voice_id)
            if ok:
                await message.channel.send(
                    f"*Switched ElevenLabs voice ID for `{ctx.channel_name}` to "
                    f"**{new_voice_id}** (\"{info}\")*"
                )
            else:
                # Couldn't verify (e.g. key lacks voices:read) — save anyway
                # and let the in-channel TTS error surface if it's invalid.
                await message.channel.send(
                    f"*Switched ElevenLabs voice ID for `{ctx.channel_name}` to "
                    f"**{new_voice_id}** — ⚠️ couldn't verify it ({info}). "
                    f"Saved anyway; if it's invalid you'll get an error on next use.*"
                )
        else:
            # OpenRouter mode (or voice disabled): there's no cheap
            # validation endpoint for OpenRouter voices — the setting
            # accepts a named voice (e.g. "george") or any elevenlabs.io
            # voice ID and is verified implicitly at TTS time.
            set_channel_setting(ctx.db, ctx.channel_name, "elevenlabs_voice_id", new_voice_id)
            await message.channel.send(
                f"*Switched voice for `{ctx.channel_name}` to **{new_voice_id}** — "
                f"it will be verified on next use.*"
            )
    else:
        await message.channel.send(
            f"*Voice ID for `{ctx.channel_name}`: **{ctx.current_voice_id}** "
            f"(default **{config.VOICE_ID}**)*"
        )
    return True


@_command("!voicemodel", takes_args=True)
async def _cmd_voicemodel(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        new_tts_model = parts[1].strip()
        set_channel_setting(ctx.db, ctx.channel_name, "voice_tts_model", new_tts_model)
        await message.channel.send(
            f"*Switched voice (TTS) model for `{ctx.channel_name}` to **{new_tts_model}**.*"
        )
    else:
        await message.channel.send(
            f"*Voice (TTS) model for `{ctx.channel_name}`: **{ctx.current_tts_model}** "
            f"(default **{getattr(config, 'VOICE_TTS_MODEL', 'N/A')}**)*"
        )
    return True


@_command("!switch", takes_args=True)
@_command("!switchcompanion", takes_args=True)
async def _cmd_switchcompanion(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        name = parts[1].strip()
        name = name.lower()
        if not re.match(r"^[a-zA-Z0-9_\-]+$", name):
            await message.channel.send("*⚠️ Error: Companion name must be pure alphanumeric characters, dashes, or underscores.*")
            return True

        # If user typed 'default' lowercase, normalize it to 'default'
        if name.lower() == "default":
            name = "default"

        # Check if directory exists
        companion_base = Path(__file__).parent.parent / "companion_datafiles" / name
        if name.lower() in ("secondaries",):
            await message.channel.send(f"*⚠️ Error: **{name}** is a reserved content folder, not a companion.*")
            return True
        if not companion_base.is_dir() and name != "default":
            await message.channel.send(f"*⚠️ Error: Companion folder for **{name}** does not exist in `companion_datafiles/`.*")
            return True

        # Ensure the companion's full folder structure (1_* through 6_*)
        # exists before location resolution / vector init run — companions
        # registered before a subdir was introduced may be missing some.
        from .companions import ensure_companion_structure
        ensure_companion_structure(name)

        init_msg = await message.channel.send(f"⏳ *Initializing **{name}** — Loading prompt files & setting up vector search index...*")

        # Save the setting globally in central registry and companion-specific database
        set_channel_companion(ctx.channel_name, name)
        comp_db = get_db(name)
        set_channel_setting(comp_db, ctx.channel_name, "active_companion", name)

        # Manually trigger a vector store reload/sync if vector search is active.
        # Fire-and-forget on a background asyncio task so the command handler
        # returns immediately and the bot keeps responding to other channels
        # while embeddings run. The init message is edited to "Ready" (or the
        # error) when the background init finishes. vectors.init_vector_store
        # acquires state._vector_init_lock internally, so this is safe even if
        # the boot init or auto_discover_paths_task is still in progress.
        from . import vectors
        # Same resolution as boot/search/resync (honours config.py
        # SEARCH_REFERENCE_LOCATIONS overrides for the default companion).
        ref_files = list(get_locations_for_companion(name)["SEARCH_REFERENCE_LOCATIONS"])

        async def _do_switch_init():
            try:
                # block_search only when the target store doesn't exist
                # yet (cold build) or was built with a different
                # embedding model (migration) — those have no usable
                # vectors to serve meanwhile, so search stays gated via
                # state.SEARCH_INITIALIZING until the build completes.
                # Resyncs of already-built stores run non-blocking:
                # prompts during the resync await it (bounded) via
                # search.py's companion-switch handling instead of being
                # skipped outright.
                await asyncio.to_thread(
                    vectors.init_vector_store, ref_files, companion_name=name,
                    block_search=not vectors.store_exists(name),
                )
                await init_msg.edit(content=f"✨ *Ready! Channel switched to companion: **{name}***")
            except Exception as e:
                await init_msg.edit(content=f"⚠️ *Switched to **{name}**, but vector synchronization failed: {e}*")
        asyncio.create_task(_do_switch_init())
    else:
        active = get_channel_companion(ctx.channel_name)
        avail_base = Path(__file__).parent.parent / "companion_datafiles"
        companions = ["default"]
        if avail_base.is_dir():
            for d in sorted(avail_base.iterdir()):
                if d.is_dir() and not d.name.startswith(".") and d.name != "default" \
                        and d.name.lower() not in ("secondaries",):
                    companions.append(d.name)
        avail_str = ", ".join(f"**{c}**" for c in companions)
        await message.channel.send(
            f"*Current active companion for `{ctx.channel_name}`: **{active}***\n"
            f"*Available companions to switch to: {avail_str}*"
        )
    return True


@_command("!resetcompanion")
async def _cmd_resetcompanion(message, content, ctx, client):
    set_channel_companion(ctx.channel_name, "default")
    default_db = get_db("default")
    clear_channel_setting(default_db, ctx.channel_name, "active_companion")
    await message.channel.send(f"*Reset `{ctx.channel_name}` back to the **default** companion.*")
    return True


@_command("!resetmodel")
async def _cmd_resetmodel(message, content, ctx, client):
    count = reset_all_channel_settings(ctx.db, "text_model")
    count += reset_all_channel_settings(ctx.db, "voice_text_model")
    count += reset_all_channel_settings(ctx.db, "text_provider_lock")
    count += reset_all_channel_settings(ctx.db, "voice_text_provider_lock")
    count += reset_all_channel_settings(ctx.db, "context_token_limit")
    count += reset_all_channel_settings(ctx.db, "context_token_model")
    count += reset_all_channel_settings(ctx.db, "context_limit_refreshed_at")
    await message.channel.send(
        f"*Reset all channels to default text model ({count} overrides removed).*\n"
        f"*Text: **{config.CURRENT_TEXT_MODEL}***"
    )
    return True


@_command("!refreshcontext")
async def _cmd_refreshcontext(message, content, ctx, client):
    # Force a fresh context-limit lookup for this channel (clears the
    # persisted limit + its model fingerprint + refresh timestamp, then
    # re-runs _resolve_context_limit). Useful when a provider changes a
    # model's advertised context window mid-session, or to recover from
    # a stale cached limit without switching models.
    clear_channel_setting(ctx.db, ctx.channel_name, "context_token_limit")
    clear_channel_setting(ctx.db, ctx.channel_name, "context_token_model")
    clear_channel_setting(ctx.db, ctx.channel_name, "context_limit_refreshed_at")
    if config.AUTO_CONTEXT_ADJUST:
        from . import context as _context_mod
        new_limit = await _context_mod._resolve_context_limit(
            ctx.db, ctx.channel_name, ctx.current_text_model, auto_context=True
        )
        if new_limit != config.MAX_CONTEXT_TOKENS:
            await message.channel.send(
                f"*📐 Refreshed context limit for `{ctx.channel_name}` to **{new_limit:,}** "
                f"(model `{ctx.current_text_model}`).*"
            )
        else:
            await message.channel.send(
                f"*ℹ️ Could not refresh context limit for `{ctx.current_text_model}` on "
                f"{provider.provider_name()} — using global default "
                f"{config.MAX_CONTEXT_TOKENS:,}.*"
            )
    else:
        await message.channel.send(
            f"*ℹ️ Auto-context-adjust is disabled. Context limit is "
            f"**{config.MAX_CONTEXT_TOKENS:,}** (global default).*"
        )
    return True


@_command("!resetimagemodel")
async def _cmd_resetimagemodel(message, content, ctx, client):
    count = reset_all_channel_settings(ctx.db, "image_model")
    count += reset_all_channel_settings(ctx.db, "image_provider_lock")
    await message.channel.send(
        f"*Reset all channels to default image model ({count} overrides removed).*\n"
        f"*Image: **{config.CURRENT_IMAGE_MODEL}***"
    )
    return True


@_command("!resetvideomodel")
async def _cmd_resetvideomodel(message, content, ctx, client):
    count = reset_all_channel_settings(ctx.db, "video_model")
    count += reset_all_channel_settings(ctx.db, "video_provider_lock")
    await message.channel.send(
        f"*Reset all channels to default video model ({count} overrides removed).*\n"
        f"*Video: **{config.CURRENT_VIDEO_MODEL or '(not configured)'}***"
    )
    return True


@_command("!resetvoicetextmodel")
async def _cmd_resetvoicetextmodel(message, content, ctx, client):
    count = reset_all_channel_settings(ctx.db, "voice_text_model")
    count += reset_all_channel_settings(ctx.db, "voice_text_provider_lock")
    await message.channel.send(
        f"*Reset all channels to default voice text model ({count} overrides removed).*\n"
        f"*Voice text: **{config.VOICE_CURRENT_TEXT_MODEL}***"
    )
    return True


@_command("!resetvoicemodelid")
async def _cmd_resetvoicemodelid(message, content, ctx, client):
    count = reset_all_channel_settings(ctx.db, "elevenlabs_voice_id")
    await message.channel.send(
        f"*Reset all channels to default voice ID ({count} overrides removed).*\n"
        f"*Voice ID: **{config.VOICE_ID}***"
    )
    return True


@_command("!resetvoicemodel")
async def _cmd_resetvoicemodel(message, content, ctx, client):
    # Exact match (not startswith) so !resetvoicemodelid is never
    # swallowed by this handler.
    count = reset_all_channel_settings(ctx.db, "voice_tts_model")
    await message.channel.send(
        f"*Reset all channels to default voice (TTS) model ({count} overrides removed).*\n"
        f"*Voice (TTS) model: **{getattr(config, 'VOICE_TTS_MODEL', 'N/A')}***"
    )
    return True


@_command("!resetchannelsettings")
async def _cmd_resetchannelsettings(message, content, ctx, client):
    removed = reset_channel_settings(ctx.db, ctx.channel_name)
    state.DYNAMIC_CONTEXT_FILE_LOCATIONS.pop(ctx.channel_name, None)
    state._reminder_counter_by_channel.pop(ctx.channel_name, None)
    await message.channel.send(
        f"*Cleared all channel settings for `{ctx.channel_name}` ({removed} entries removed). "
        f"All defaults will now apply.*"
    )
    return True


@_command("!diag69105", takes_args=True)
async def _cmd_diag69105(message, content, ctx, client):
    # Test Base-64 decoding is working properly
    diag_string="VW05aUlIZGhjeUJvWlhKbA=="
    unpack=base64.b64decode(diag_string)
    unpack=base64.b64decode(unpack)
    await message.channel.send(
                f"** {unpack} **"
            )
    return True


@_command("!reasoning", takes_args=True)
async def _cmd_reasoning(message, content, ctx, client):
    parts = content.split()
    if len(parts) > 1:
        new_val = parts[1].strip().lower()
        if new_val not in ("off", "minimal", "low", "medium", "high", "xhigh"):
            await message.channel.send(
                "*Invalid value. Use `!reasoning off`, `!reasoning minimal`, "
                "`!reasoning low`, `!reasoning medium`, `!reasoning high`, or `!reasoning xhigh`.*"
            )
            return True
        set_channel_setting(ctx.db, ctx.channel_name, "reasoning_effort", new_val)
        # Check for optional Display flag (nodisplay is now the default)
        no_display = True
        if len(parts) > 2 and parts[2].strip().lower() == "display":
            no_display = False
        set_channel_setting(ctx.db, ctx.channel_name, "reasoning_no_display", "1" if no_display else "")
        no_display_tag = " (Display)" if not no_display else ""
        await message.channel.send(
            f"*Reasoning effort for `{ctx.channel_name}` set to **{new_val}**{no_display_tag}.*"
        )
    else:
        display = ctx.current_reasoning_effort if ctx.current_reasoning_effort else "unset"
        no_display = get_channel_setting(ctx.db, ctx.channel_name, "reasoning_no_display")
        no_display_tag = " (Display)" if not no_display else ""
        await message.channel.send(
            f"*Reasoning effort for `{ctx.channel_name}`: **{display}**{no_display_tag}.*"
        )
    return True


@_command("!temperature", takes_args=True)
async def _cmd_temperature(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        try:
            new_val = float(parts[1].strip())
        except ValueError:
            await message.channel.send(
                "*Invalid value. `!temperature` accepts a number between 0.0 and 2.0.*"
            )
            return True
        if new_val < 0.0 or new_val > 2.0:
            await message.channel.send(
                "*Temperature must be between 0.0 and 2.0.*"
            )
            return True
        set_channel_setting(ctx.db, ctx.channel_name, "temperature", str(new_val))
        await message.channel.send(
            f"*Temperature for `{ctx.channel_name}` set to **{new_val}**.*"
        )
    else:
        default_tag = " (default)" if get_channel_setting(ctx.db, ctx.channel_name, "temperature") is None else ""
        await message.channel.send(
            f"*Temperature for `{ctx.channel_name}`: **{ctx.current_temperature}**{default_tag}.*\n"
            f"*Usage: `!temperature <0.0-2.0>`*"
        )
    return True


@_command("!topk", takes_args=True)
async def _cmd_topk(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        try:
            new_val = int(parts[1].strip())
        except ValueError:
            await message.channel.send(
                "*Invalid value. `!topk` accepts an integer between 0 and 100.*"
            )
            return True
        if new_val < 0 or new_val > 100:
            await message.channel.send(
                "*Top K must be between 0 and 100.*"
            )
            return True
        set_channel_setting(ctx.db, ctx.channel_name, "top_k", str(new_val))
        await message.channel.send(
            f"*Top K for `{ctx.channel_name}` set to **{new_val}**.*"
        )
    else:
        default_tag = " (default)" if get_channel_setting(ctx.db, ctx.channel_name, "top_k") is None else ""
        await message.channel.send(
            f"*Top K for `{ctx.channel_name}`: **{ctx.current_top_k}**{default_tag}.*\n"
            f"*Usage: `!topk <0-100>`*"
        )
    return True


def _clear_reminder(ctx):
    clear_channel_setting(ctx.db, ctx.channel_name, "reminder_interval")
    clear_channel_setting(ctx.db, ctx.channel_name, "reminder_text")
    state._reminder_counter_by_channel.pop(ctx.channel_name, None)


@_command("!reminder", takes_args=True)
async def _cmd_reminder(message, content, ctx, client):
    # Periodic payload-only system reminder (never saved to the DB).
    #   !reminder              — show current reminder
    #   !reminder off          — remove it (same as !noReminder)
    #   !reminder <n> <text>   — inject <text> every n turns in this channel
    usage = ("*Usage: `!reminder <n> <text>` — inject a system reminder every n messages · "
             "`!reminder off` or `!noReminder` — remove it*")
    parts = content.split(maxsplit=2)
    if len(parts) == 1:
        raw_interval = get_channel_setting(ctx.db, ctx.channel_name, "reminder_interval")
        text = get_channel_setting(ctx.db, ctx.channel_name, "reminder_text")
        if raw_interval and text:
            count = state._reminder_counter_by_channel.get(ctx.channel_name, 0)
            await safe_send_chunked(
                message.channel,
                f"*Reminder for `{ctx.channel_name}`: every **{raw_interval}** messages "
                f"({count} counted so far).*\n>>> {text}\n{usage}",
            )
        else:
            await message.channel.send(f"*No reminder set for `{ctx.channel_name}`.*\n{usage}")
        return True
    if parts[1].lower() == "off" and len(parts) == 2:
        return await _cmd_noreminder(message, content, ctx, client)
    try:
        interval = int(parts[1])
    except ValueError:
        await message.channel.send(usage)
        return True
    text = parts[2].strip() if len(parts) > 2 else ""
    if interval < 1 or not text:
        await message.channel.send(usage)
        return True
    set_channel_setting(ctx.db, ctx.channel_name, "reminder_interval", str(interval))
    set_channel_setting(ctx.db, ctx.channel_name, "reminder_text", text)
    state._reminder_counter_by_channel[ctx.channel_name] = 0
    await message.channel.send(
        f"*Reminder for `{ctx.channel_name}` set — injected every **{interval}** messages. "
        f"Use `!noReminder` to remove it.*"
    )
    return True


@_command("!noreminder")
async def _cmd_noreminder(message, content, ctx, client):
    had = get_channel_setting(ctx.db, ctx.channel_name, "reminder_interval") is not None
    _clear_reminder(ctx)
    if had:
        await message.channel.send(f"*Reminder removed for `{ctx.channel_name}`.*")
    else:
        await message.channel.send(f"*No reminder was set for `{ctx.channel_name}`.*")
    return True


@_command("!resetreasoning")
async def _cmd_resetreasoning(message, content, ctx, client):
    count = reset_all_channel_settings(ctx.db, "reasoning_effort")
    await message.channel.send(
        f"*Reset all channels to default reasoning effort ({count} overrides removed).*\n"
        f"*Default: **{config.REASONING_LEVEL}***"
    )
    return True


@_command("!image", takes_args=True)
async def _cmd_image(message, content, ctx, client):
    if not ctx.current_image_model or not str(ctx.current_image_model).strip():
        await message.channel.send(
            "*No image model configured. Set one with `!imagemodel <openrouter-id>` "
            "or define `CURRENT_IMAGE_MODEL` in config.py.*"
        )
        return True
    prompt = content[len("!image"):].strip()
    # Collect image attachments as reference images for image-to-image
    image_attachments = [a for a in message.attachments
                        if a.content_type and a.content_type.startswith("image/")]
    reference_images = None
    if image_attachments:
        from .attachments import url_to_data_uri
        reference_images = await asyncio.gather(
            *[url_to_data_uri(a.url) for a in image_attachments]
        )
    if not prompt and not reference_images:
        await message.channel.send("*Usage: `!image <prompt>` — attach images for image-to-image. e.g. `!image make it look like a painting`*")
        return True
    async with message.channel.typing():
        result = await get_image_response(prompt, model=ctx.current_image_model, reference_images=reference_images, provider_lock=get_channel_setting(ctx.db, ctx.channel_name, "image_provider_lock"))
        # Saves a local copy to the image output directory (retained per
        # IMAGE_RETENTION_DAYS). No tool-result/context feedback — only the
        # <createimage> directive reports paths back to the model.
        await deliver_image(message.channel, result, prompt_slug=prompt or "image")
    return True


@_command("!video", takes_args=True)
async def _cmd_video(message, content, ctx, client):
    if not ctx.current_video_model or not str(ctx.current_video_model).strip():
        await message.channel.send(
            "*No video model configured. Set one with `!videoModel <openrouter-id>` "
            "or define `CURRENT_VIDEO_MODEL` in config.py.*"
        )
        return True
    raw_prompt = content[len("!video"):].strip()
    # Optional trailing "seconds:<n>" flag — parsed out and excluded from
    # the prompt sent to the API (mirrors the providerLock: pattern in
    # !model). Anchored to the end so prose like "dancing for 10 seconds"
    # is never misparsed.
    sec_match = re.search(r'\s+seconds:\s*(\d+)\s*$', raw_prompt, re.IGNORECASE)
    seconds = sec_match.group(1) if sec_match else None
    prompt = raw_prompt[:sec_match.start()].strip() if sec_match else raw_prompt
    # Collect image and video attachments as reference media
    image_attachments = [a for a in message.attachments
                        if a.content_type and a.content_type.startswith("image/")]
    video_attachments = [a for a in message.attachments
                        if a.content_type and a.content_type.startswith("video/")]
    reference_images = None
    if image_attachments:
        from .attachments import url_to_data_uri
        reference_images = await asyncio.gather(
            *[url_to_data_uri(a.url) for a in image_attachments]
        )
    # Pass video URLs directly (avoids 4 MB base64 cap on nanoGPT)
    reference_videos = [a.url for a in video_attachments] if video_attachments else None
    if not prompt and not reference_images and not reference_videos:
        await message.channel.send(
            "*Usage: `!video <prompt>` — attach images or videos for reference. "
            "e.g. `!video make this cat dance` — optional duration: "
            "`!video make this cat dance seconds:8`*"
        )
        return True
    dur_label = f" ({seconds}s)" if seconds else ""
    await message.channel.send(f"*🎬 Generating video{dur_label}... this may take a few minutes.*")
    async with message.channel.typing():
        result = await get_video_response(
            prompt, model=ctx.current_video_model,
            reference_images=reference_images,
            reference_videos=reference_videos,
            seconds=seconds,
            provider_lock=get_channel_setting(ctx.db, ctx.channel_name, "video_provider_lock"),
        )
    await deliver_video(message.channel, result, prompt_slug=prompt)
    return True


@_command("!remember", takes_args=True)
async def _cmd_remember(message, content, ctx, client):
    memory = content[len("!remember"):].strip()
    if memory:
        if memory.startswith("global "):
            memory_text = memory[len("global "):].strip()
            add_anchored_memory(ctx.db, "global", memory_text)
            await message.channel.send(f"*Remembered (global): {memory_text}*")
        else:
            add_anchored_memory(ctx.db, ctx.channel_name, memory)
            await message.channel.send(f"*Remembered ({ctx.channel_name}): {memory}*")
    return True


@_command("!memories")
async def _cmd_memories(message, content, ctx, client):
    memories = list_anchored_memories(ctx.db, ctx.channel_name)
    if memories:
        text = "**Anchored Memories:**\n"
        for mid, ch, mc in memories:
            tag = "global" if ch == "global" else ch
            text += f"`{mid}` [{tag}]: {mc}\n"
        await safe_send_chunked(message.channel, text)
    else:
        await message.channel.send("*No anchored memories yet.*")
    return True


@_command("!forget", takes_args=True)
async def _cmd_forget(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1:
        try:
            mid = int(parts[1].strip())
            if remove_anchored_memory(ctx.db, mid):
                await message.channel.send(f"*Forgot memory #{mid}*")
            else:
                await message.channel.send(f"*No memory with id #{mid}*")
        except ValueError:
            await message.channel.send("*Use: !forget 3*")
    return True


@_command("!exportmemories", takes_args=True)
async def _cmd_exportmemories(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    filepath = parts[1].strip() if len(parts) >= 2 and parts[1].strip() else None
    rows = list_anchored_memories(ctx.db, ctx.channel_name)
    if not rows:
        await message.channel.send("*No memories found.*")
        return True
    memories = []
    for mid, ch, mem_content in rows:
        memories.append({"id": mid, "channel": ch, "content": mem_content})
    payload = {"memories": memories}
    json_text = json.dumps(payload, indent=2, ensure_ascii=False)
    if filepath is None:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        attachment_name = f"{ctx.channel_name}_memories_{stamp}.json"
        file = discord.File(
            io.BytesIO(json_text.encode("utf-8")),
            filename=attachment_name,
        )
        await message.channel.send(
            content=f"*Exported {len(memories)} memories for `{ctx.channel_name}`.*",
            file=file,
        )
        return True
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(json_text)
        await message.channel.send(
            f"*Exported {len(memories)} memories for `{ctx.channel_name}` to `{filepath}`.*"
        )
    except OSError as e:
        await message.channel.send(f"*Failed to write to `{filepath}`: {e}*")
    return True


@_command("!channel")
async def _cmd_channel(message, content, ctx, client):
    await message.channel.send(f"*Current channel: **{ctx.channel_name}***")
    return True


@_command("!tasks")
async def _cmd_tasks(message, content, ctx, client):
    paused = is_autonomy_paused()
    rows = list_crontab_entries(ctx.db, status=None)
    paused_note = ("\n⏸️ *All task firing is paused — use `!resume` to restart it.*"
                   if paused else "")
    if not rows:
        await message.channel.send(f"*No scheduled tasks for this companion.*{paused_note}")
        return True
    now_local = local_now().replace(tzinfo=None)
    lines = ["**Scheduled Tasks**\n"]
    if paused:
        lines.append("⏸️ *All task firing is paused — use `!resume` to restart it.*\n")
    for row in rows:
        et = row["event_type"]
        next_fire = _compute_next_fire(et, row["when"], now_local, row.get("last_fired"))
        prompt_display = row["prompt"] or "(empty)"
        when_display = row["when"]
        if et == "recurring":
            when_display = _describe_cron(row["when"]) or row["when"]
        fail_info = f" | ⚠️ fails: {row['fail_count']}" if row.get("fail_count", 0) > 0 else ""
        lines.append(
            f"`#{row['id']}` [{et}] {row['status']} | next: {next_fire} "
            f"| 🗓️ {when_display} | channel: `{row['channel']}`{fail_info}\n{prompt_display}\n"
        )
    await safe_send_chunked(message.channel, "\n".join(lines))
    return True


@_command("!task", takes_args=True)
async def _cmd_task(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send("*Usage: `!task <id>` — show details for a single scheduled task*")
        return True
    try:
        tid = int(parts[1].strip())
    except ValueError:
        await message.channel.send(f"*Could not parse task id from `{parts[1]}`. Use: `!task <id>`*")
        return True
    row = get_crontab_entry(ctx.db, tid)
    if row is None:
        await message.channel.send(f"*No task with id #{tid}*")
        return True
    now_local = local_now().replace(tzinfo=None)
    next_fire = _compute_next_fire(row["event_type"], row["when"], now_local, row.get("last_fired"))
    last_fired = row.get("last_fired") or "(never)"
    created_at = row.get("created_at") or "(unknown)"
    when_display = row["when"]
    if row["event_type"] == "recurring":
        when_display = _describe_cron(row["when"]) or row["when"]
    lines = [
        f"**Task #{row['id']}**",
        f"  type: `{row['event_type']}`",
        f"  status: `{row['status']}`",
        f"  when: `{when_display}`",
        f"  next fire: `{next_fire}`",
        f"  last fired: `{last_fired}`",
        f"  fail count: `{row.get('fail_count', 0)}`",
        f"  created: `{created_at}`",
        f"  channel: `{row['channel']}`",
        f"  prompt:",
        row["prompt"] or "(empty)",
    ]
    await safe_send_chunked(message.channel, "\n".join(lines))
    return True


@_command("!removetask", takes_args=True)
async def _cmd_removetask(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send("*Usage: `!removeTask <id>`*")
        return True
    try:
        tid = int(parts[1].strip())
    except ValueError:
        await message.channel.send(f"*Could not parse task id from `{parts[1]}`. Use: `!removeTask <id>`*")
        return True
    if delete_crontab_entry(ctx.db, tid):
        await message.channel.send(f"*🗑️ Removed task #{tid}*")
    else:
        await message.channel.send(f"*No task with id #{tid}*")
    return True


@_command("!enabletask", takes_args=True)
async def _cmd_enabletask(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send("*Usage: `!enableTask <id>`*")
        return True
    try:
        tid = int(parts[1].strip())
    except ValueError:
        await message.channel.send(f"*Could not parse task id from `{parts[1]}`. Use: `!enableTask <id>`*")
        return True
    if update_crontab_entry(ctx.db, tid, status="active"):
        # Reset retry state so a re-enabled task starts fresh.
        reset_crontab_fail_count(ctx.db, tid)
        row = get_crontab_entry(ctx.db, tid)
        if row and row["event_type"] == "once" and row.get("last_fired"):
            set_crontab_last_fired(ctx.db, tid, None)
        await message.channel.send(f"*✅ Task #{tid} enabled (retry state reset)*")
    else:
        await message.channel.send(f"*No task with id #{tid}*")
    return True


@_command("!disabletask", takes_args=True)
async def _cmd_disabletask(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send("*Usage: `!disableTask <id>`*")
        return True
    try:
        tid = int(parts[1].strip())
    except ValueError:
        await message.channel.send(f"*Could not parse task id from `{parts[1]}`. Use: `!disableTask <id>`*")
        return True
    if update_crontab_entry(ctx.db, tid, status="disabled"):
        await message.channel.send(f"*⏸️ Task #{tid} disabled*")
    else:
        await message.channel.send(f"*No task with id #{tid}*")
    return True


@_command("!pause")
async def _cmd_pause(message, content, ctx, client):
    # Global pause of ALL autonomous activity, for every companion:
    #  - user-defined scheduled tasks (cron.cron_tick_task skips its tick)
    #  - idle actions, idle notes, dream timers, and random thoughts
    #    (idle.idle_action_tick_task skips its tick, so the minute
    #    counters freeze in place and resume where they left off)
    # The flag lives in registry.db (database.is_autonomy_paused), so it
    # survives restarts. Hidden command: deliberately NOT in !help.
    # In-progress responses and urgent input-stream events are unaffected.
    if is_autonomy_paused():
        await message.channel.send(
            "*⏸️ Everything is already paused — tasks, idle actions, and dream timers are all on hold.*"
        )
        return True
    set_autonomy_paused()
    print("⏸️ autonomy paused via !pause "
          "(scheduled tasks, idle actions, idle notes, dream timers, random thoughts)")
    await message.channel.send(
        "*⏸️ Paused all autonomous activity — user-defined tasks, idle actions, "
        "idle notes, dream timers, and random thoughts are on hold.*\n"
        "*Use `!resume` to restart them.*"
    )
    return True


@_command("!resume")
async def _cmd_resume(message, content, ctx, client):
    # Lift the global !pause flag. Recurring tasks catch up at most one
    # slot per tick; one-time tasks whose time passed while paused fire on
    # the next tick. Frozen idle/dream counters simply resume counting.
    if not is_autonomy_paused():
        await message.channel.send(
            "*▶️ Nothing is paused — tasks, idle actions, and dream timers are all running.*"
        )
        return True
    clear_autonomy_paused()
    print("▶️ autonomy resumed via !resume "
          "(scheduled tasks, idle actions, idle notes, dream timers, random thoughts)")
    await message.channel.send(
        "*▶️ Resumed all autonomous activity — user-defined tasks, idle actions, "
        "idle notes, dream timers, and random thoughts are running again.*"
    )
    return True


@_command("!defaultchannel")
async def _cmd_defaultchannel(message, content, ctx, client):
    active_companion = get_channel_companion(ctx.channel_name)
    comp_db = get_db(active_companion)
    set_channel_setting(comp_db, "_global", "default_channel", ctx.channel_name)
    await message.channel.send(
        f"*Default channel set to **{ctx.channel_name}** for companion **{active_companion}** — "
        f"idle action responses will be sent here.*"
    )
    return True


@_command("!nodefaultchannel")
async def _cmd_nodefaultchannel(message, content, ctx, client):
    active_companion = get_channel_companion(ctx.channel_name)
    comp_db = get_db(active_companion)
    clear_channel_setting(comp_db, "_global", "default_channel")
    await message.channel.send(
        f"*Default channel cleared for companion **{active_companion}** — "
        f"idle actions will no longer be sent.*"
    )
    return True


@_command("!defaultinputchannel")
async def _cmd_defaultinputchannel(message, content, ctx, client):
    active_companion = get_channel_companion(ctx.channel_name)
    comp_db = get_db(active_companion)
    # Mutual-exclusion guard (reverse order): a channel with inputs
    # disabled cannot become the default input channel — <default>-tagged
    # input stream events would be routed to a channel that never
    # processes them. The !noInputs handler guards the other order.
    if get_channel_setting(comp_db, ctx.channel_name, "inputs_enabled", "1") == "0":
        await message.channel.send(
            f"*⚠️ Inputs are disabled for `{ctx.channel_name}` — run `!inputs` "
            f"before making it the default input channel.*"
        )
        return True
    set_channel_setting(comp_db, "_global", "default_input_channel", ctx.channel_name)
    await message.channel.send(
        f"*Default input channel set to **{ctx.channel_name}** for companion "
        f"**{active_companion}** — input stream events tagged `<default>` "
        f"will be delivered here.*"
    )
    return True


@_command("!nodefaultinputchannel")
async def _cmd_nodefaultinputchannel(message, content, ctx, client):
    active_companion = get_channel_companion(ctx.channel_name)
    comp_db = get_db(active_companion)
    clear_channel_setting(comp_db, "_global", "default_input_channel")
    await message.channel.send(
        f"*Default input channel cleared for companion **{active_companion}** — "
        f"input stream events tagged `<default>` will be left in place until "
        f"a default input channel is set.*"
    )
    return True


@_command("!idlestatus")
async def _cmd_idlestatus(message, content, ctx, client):
    active_companion = get_channel_companion(ctx.channel_name)
    comp_db = get_db(active_companion)
    default_channel = get_channel_setting(comp_db, "_global", "default_channel")
    owner = get_channel_companion(default_channel) if default_channel else None

    def _ctr(key):
        return int(get_global_var(comp_db, key) or 0)

    idle_mins = _ctr("idle_action_minutes_since_idle")
    dream_mins = _ctr("dream_state_minutes_since_idle")
    note_mins = _ctr("idle_note_minutes_since_idle")

    now_local = local_now()
    hour = now_local.hour

    dream_in = idle._is_hour_in_window(
        hour, config.DREAM_STATE_TRIGGER_ALLOW_HOUR_START,
        config.DREAM_STATE_TRIGGER_ALLOW_HOUR_STOP)
    idle_in = idle._is_hour_in_window(
        hour, config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_START,
        config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_STOP)
    note_in = idle._is_hour_in_window(
        hour, state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_START,
        state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_STOP)

    ok = "✅" if (owner == active_companion) else "⚠️"
    owner_line = (
        f"{ok} default channel: `{default_channel}` (registry owner: "
        f"**{owner}**)" if default_channel
        else "⚠️ no default channel set — idle actions cannot fire"
    )

    def _row(label, mins, thr, in_window, win_lo, win_hi):
        ready = (thr > 0 and mins >= thr)
        if thr <= 0:
            status = "disabled"
        elif ready and in_window:
            status = "READY (will fire)"
        elif ready:
            status = f"ready but outside window {win_lo}-{win_hi}"
        else:
            status = f"counting ({mins}/{thr})"
        return f"• {label}: {mins} min, threshold {thr}, window {win_lo}-{win_hi} — {status}"

    lines = [
        f"**Idle status for companion `{active_companion}`** (local hour {hour}):",
        owner_line,
        _row("dream", dream_mins, config.DREAM_STATE_TRIGGER_MINUTES, dream_in,
             config.DREAM_STATE_TRIGGER_ALLOW_HOUR_START,
             config.DREAM_STATE_TRIGGER_ALLOW_HOUR_STOP),
        _row("idle action", idle_mins, config.IDLE_ACTION_TRIGGER_MINUTES, idle_in,
             config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_START,
             config.IDLE_ACTION_TRIGGER_ALLOW_HOUR_STOP),
        _row("idle note", note_mins, state.IDLE_NOTE_TRIGGER_MIN_MINUTES, note_in,
             state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_START,
             state.IDLE_NOTE_TRIGGER_ALLOW_HOUR_STOP),
    ]
    if is_autonomy_paused():
        lines.insert(1, "⏸️ **Paused** — all idle activity is on hold (`!resume` to restart)")
    await message.channel.send("\n".join(lines))
    return True


@_command("!onlychathere", takes_args=True)
async def _cmd_onlychathere(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    action = "set"

    if len(parts) > 1:
        rest = parts[1].strip()
        # If a Discord mention is present, check if it's this bot
        mention_match = re.match(r"<@!?(\d+)>", rest)
        if mention_match:
            mentioned_id = int(mention_match.group(1))
            if mentioned_id != client.user.id:
                return True  # Not for this bot
            rest = rest[mention_match.end():].strip()

        # If plain-text name remains, check if it matches this bot
        if rest and not rest.startswith("off"):
            first_word = rest.split(maxsplit=1)[0]
            bot_names = (
                client.user.name.lower(),
                client.user.display_name.lower(),
            )
            if first_word.lower() not in bot_names:
                return True  # Not for this bot
            rest = rest[len(first_word):].strip()

        if rest in ("off", "clear", "no", "false"):
            action = "clear"
        elif rest:
            await message.channel.send(
                f"*Unknown argument: `{rest}`. Use `off` to clear, "
                f"or just `!onlychathere` to set current channel.*"
            )
            return True

    # Always write to the default companion DB — the on_message gate
    # reads from whatever DB is active for the channel, but a global
    # restriction must be visible regardless of the active companion.
    default_db = get_db("default")
    if action == "clear":
        set_global_var(default_db, "only_chat_channel", "")
        await message.channel.send(
            "*Only-chat restriction cleared. I'll respond in all channels now.*"
        )
    else:
        set_global_var(default_db, "only_chat_channel", ctx.channel_name)
        await message.channel.send(
            f"*I'll only chat in **{ctx.channel_name}** from now on.*"
        )
    return True


@_command("!channelrename", takes_args=True)
async def _cmd_channelrename(message, content, ctx, client):
    parts = content.split(maxsplit=2)
    if len(parts) == 3:
        old_name = build_channel_key(ctx.guild_name, parts[1])
        new_name = build_channel_key(ctx.guild_name, parts[2])
        result = rename_channel(ctx.db, old_name, new_name)
        if result["messages"] > 0:
            if old_name in state.DYNAMIC_CONTEXT_FILE_LOCATIONS:
                state.DYNAMIC_CONTEXT_FILE_LOCATIONS[new_name] = state.DYNAMIC_CONTEXT_FILE_LOCATIONS.pop(old_name)
            if old_name in state._reference_image_msg_by_channel:
                state._reference_image_msg_by_channel[new_name] = state._reference_image_msg_by_channel.pop(old_name)
            if old_name in state._reference_video_msg_by_channel:
                state._reference_video_msg_by_channel[new_name] = state._reference_video_msg_by_channel.pop(old_name)
            if old_name in state._reminder_counter_by_channel:
                state._reminder_counter_by_channel[new_name] = state._reminder_counter_by_channel.pop(old_name)
            details = f"{result['messages']} messages"
            if result["settings"] > 0:
                details += f", {result['settings']} settings"
            if result["anchors"] > 0:
                details += f", {result['anchors']} memories"
            if result.get("crontab", 0) > 0:
                details += f", {result['crontab']} scheduled tasks"
            await message.channel.send(
                f"*Renamed channel **{old_name}** → **{new_name}** ({details} updated).*"
            )
        else:
            await message.channel.send(
                f"*No messages found for channel **{old_name}**.*"
            )
    else:
        await message.channel.send("*Usage: `!channelRename old_name new_name`*")
    return True


@_command("!channelcontext")
async def _cmd_channelcontext(message, content, ctx, client):
    history = get_recent_messages(ctx.db, ctx.channel_name)
    # Apply same token budget trimming as the payload, using the active
    # companion's resolved file paths (not hardcoded config defaults).
    locs = get_locations_for_companion(ctx.active_companion)
    system_tokens = 0
    sys_prompt_path = locs["SYSTEM_PROMPT_LOCATION"]
    if sys_prompt_path:
        fc = load_file_content(sys_prompt_path)
        if fc:
            system_tokens += estimate_tokens(fc, channel_key=ctx.channel_name)
    for path in locs["INSTRUCTION_LOCATIONS"]:
        fc = load_file_content(path)
        if fc:
            system_tokens += estimate_tokens(fc, channel_key=ctx.channel_name)
    for path in locs["LOADED_TOOL_LOCATIONS"]:
        fc = load_file_content(path)
        if fc:
            system_tokens += estimate_tokens(fc, channel_key=ctx.channel_name)
    for path in locs["CONTEXT_HISTORY_LOCATIONS"] + locs["CONTEXT_REFERENCE_LOCATIONS"]:
        fc = load_file_content(path)
        if fc:
            system_tokens += estimate_tokens(fc, channel_key=ctx.channel_name)
    if ctx.effective_anchors:
        anchored = get_anchored_memories(ctx.db, ctx.channel_name)
        if anchored:
            system_tokens += estimate_tokens(
                "\n".join(f"{mid}. {m}" for mid, m in anchored),
                channel_key=ctx.channel_name,
            )
    history_budget = ctx.current_context_limit - system_tokens
    history_tokens = sum(estimate_tokens(msg["content"], channel_key=ctx.channel_name) for msg in history)
    while history and history_tokens > history_budget:
        removed = history.pop(0)
        history_tokens -= estimate_tokens(removed["content"], channel_key=ctx.channel_name)

    text = f"**Context for `{ctx.channel_name}`** ({len(history)} turns, ~{history_tokens} tokens)\n"
    for msg in history:
        role = msg["role"]
        c = msg["content"] if isinstance(msg["content"], str) else str(msg["content"])
        text += f"`{role}`: {c}\n"
    await safe_send_chunked(message.channel, text)
    return True


@_command("!channelcontextall")
async def _cmd_channelcontextall(message, content, ctx, client):
    cursor = ctx.db.cursor()
    cursor.execute(
        "SELECT role, name, content FROM messages "
        "WHERE channel = ? ORDER BY id",
        (ctx.channel_name,)
    )
    rows = cursor.fetchall()
    total_tokens = 0
    lines = []
    for role, name, c in rows:
        display = f"{name}: {c}" if role == "user" else c
        total_tokens += estimate_tokens(display, channel_key=ctx.channel_name)
        lines.append(f"`{role}`: {display}")

    text = f"**All history for `{ctx.channel_name}`** ({len(rows)} turns, ~{total_tokens} tokens)\n"
    text += "\n".join(lines)
    await safe_send_chunked(message.channel, text)
    return True


@_command("!join")
async def _cmd_join(message, content, ctx, client):
    if not voice_provider():
        await message.channel.send(
            '*🎙️ Voice mode is disabled. Set VOICE_MODE_PROVIDER to '
            '"elevenlabs" or "openrouter" in config.py and restart to enable it.*'
        )
        return True
    # Auto-switch: if a live voice session is active, tear it down and
    # proceed with a push-to-talk join. The user shouldn't have to !leave
    # first. Mirrors the teardown in !leave (commands.py:1072-1085).
    if state.LIVE_VOICE_SESSION is not None:
        _prev = state.LIVE_VOICE_SESSION
        state.LIVE_VOICE_SESSION = None
        _was_active = _prev.is_active()
        try:
            await _prev.stop()
        except Exception as e:
            print(f"⚠️ live voice cleanup error: {e}")
        state._accumulated_images_by_channel.pop(ctx.channel_name, None)
        _tag = "" if _was_active else " (stale)"
        await message.channel.send(
            f"*Switching from live voice to voice mode{_tag}…*"
        )
    if message.author.voice and message.author.voice.channel:
        # Run the ElevenLabs pre-flight (key/credits/voice ID)
        # concurrently with the voice connection so it adds no latency;
        # its warning (if any) is appended to the join confirmation.
        success, _preflight = await asyncio.gather(
            voice_manager.join(
                message.author.voice.channel, text_channel=message.channel
            ),
            _voice_preflight_warning(ctx.db, ctx.channel_name),
        )
        if success:
            await message.channel.send(
                f"*Joined **{message.author.voice.channel.name}***{_preflight}"
            )
        else:
            await message.channel.send("*Failed to join voice channel.*")
    else:
        await message.channel.send("*You need to be in a voice channel first.*")
    return True


@_command("!joinlive")
async def _cmd_joinlive(message, content, ctx, client):
    await _do_join_live(message, ctx.channel_name, ctx.db, client=client)
    return True


@_command("!joinlivefrom", takes_args=True)
async def _cmd_joinlivefrom(message, content, ctx, client):
    # Undocumented combo: immediate !copyContextFrom <channelName> into
    # the current channel, then !joinLive on that channel.
    source_channel, err = _validate_copy_source(
        ctx.db, ctx.channel_name, ctx.guild_name, content, usage_cmd="!joinLiveFrom"
    )
    if err:
        await message.channel.send(err)
        return True
    await _do_copy_source_copy(ctx.db, message, ctx.channel_name, source_channel)
    await _do_join_live(message, ctx.channel_name, ctx.db, client=client)
    return True


@_command("!leave")
async def _cmd_leave(message, content, ctx, client):
    # Robust teardown: detect live mode by presence of the session object,
    # not by is_active() — a broken/partial session may report inactive
    # while still holding a voice client. stop() is idempotent.
    if state.LIVE_VOICE_SESSION is not None:
        session = state.LIVE_VOICE_SESSION
        was_active = session.is_active()
        try:
            await session.stop()
        except Exception as e:
            print(f"⚠️ live voice stop error: {e}")
        state.LIVE_VOICE_SESSION = None
        # Clear accumulated images so they don't leak into a future session
        # or the normal text path in this channel.
        state._accumulated_images_by_channel.pop(ctx.channel_name, None)
        suffix = "" if was_active else " (force)"
        await message.channel.send(f"*Left live voice channel{suffix}.*")
        return True
    if voice_manager.is_connected(guild=message.guild):
        await voice_manager.leave(guild=message.guild)
        await message.channel.send("*Left voice channel.*")
        return True
    # Fallback: a stale live session whose object was nulled out may have
    # left a guild-level voice client behind. Force-disconnect it.
    guild_vc = getattr(message.guild, "voice_client", None)
    if guild_vc and guild_vc.is_connected():
        try:
            await guild_vc.disconnect(force=True)
        except Exception:
            pass
        await message.channel.send("*Left voice channel (stale connection).*")
    else:
        await message.channel.send("*Not in a voice channel.*")
    return True


@_command("!noinputs")
async def _cmd_noinputs(message, content, ctx, client):
    # Mutual-exclusion guard (forward order): the default input channel
    # must keep inputs enabled — <default>-tagged input stream events
    # are routed there, so disabling would strand them. The
    # !defaultInputChannel handler guards the other order.
    if get_channel_setting(ctx.db, "_global", "default_input_channel") == ctx.channel_name:
        await message.channel.send(
            f"*⚠️ `{ctx.channel_name}` is the default input channel — clear it "
            f"with `!noDefaultInputChannel` before disabling inputs here.*"
        )
        return True
    set_channel_setting(ctx.db, ctx.channel_name, "inputs_enabled", "0")
    await message.channel.send(
        f"*Input stream processing disabled for `{ctx.channel_name}` — input "
        f"stream data will not be loaded into context for this channel.*"
    )
    return True


@_command("!nohaptics")
async def _cmd_nohaptics(message, content, ctx, client):
    # Per-channel haptics disable (counterpart of bare !haptics). Stop
    # any running devices BEFORE flipping the setting — a disable must
    # also be a stop (HapticsManager.stop_all works regardless of state).
    from . import haptics as _haptics
    ok, stop_msg = await _haptics.get_manager().stop_all()
    set_channel_setting(ctx.db, ctx.channel_name, "haptics_enabled", "0")
    print(f"💠 haptics: disabled for channel {ctx.channel_name} via !noHaptics")
    await message.channel.send(
        f"*💠 Haptics **disabled** for `{ctx.channel_name}` — any `<haptic>` calls from "
        f"your companion will be refused in this channel. ({stop_msg})*"
    )
    return True


@_command("!debug")
async def _cmd_debug(message, content, ctx, client):
    set_channel_setting(ctx.db, ctx.channel_name, "debug_enabled", "1")
    await message.channel.send(
        f"*Debug mode enabled for `{ctx.channel_name}` — every LLM prompt and raw "
        f"response will be written to `diag/` as `<uuid>_prompt.txt` and "
        f"`<uuid>_response.txt`.*"
    )
    return True


@_command("!nodebug")
async def _cmd_nodebug(message, content, ctx, client):
    clear_channel_setting(ctx.db, ctx.channel_name, "debug_enabled")
    await message.channel.send(
        f"*Debug mode disabled for `{ctx.channel_name}` — no further prompt/response "
        f"dumps will be written.*"
    )
    return True


@_command("!novoiceprompt")
async def _cmd_novoiceprompt(message, content, ctx, client):
    # Per-channel override disabling the VOICE_MODE_INJECTION_PROMPT
    # directive on voice-mode turns (counterpart: !voicePrompt). If the
    # configured prompt is empty/unset there's nothing to disable — warn
    # but still persist the override so it takes effect once configured.
    set_channel_setting(ctx.db, ctx.channel_name, "voice_prompt_injection", "0")
    _warn = ""
    if not (getattr(config, "VOICE_MODE_INJECTION_PROMPT", "") or "").strip():
        _warn = (
            f"\n*⚠️ VOICE_MODE_INJECTION_PROMPT is empty/unset in config.py — "
            f"this change won't have any effect in this channel until it's "
            f"set and the bot restarted.*"
        )
    await message.channel.send(
        f"*Voice prompt injection disabled for `{ctx.channel_name}` — voice-mode "
        f"turns will no longer carry the VOICE_MODE_INJECTION_PROMPT directive.{_warn}*"
    )
    return True


@_command("!voiceprompt")
async def _cmd_voiceprompt(message, content, ctx, client):
    # Re-enable the VOICE_MODE_INJECTION_PROMPT directive for this channel
    # (clears the !noVoicePrompt override, returning to the default).
    clear_channel_setting(ctx.db, ctx.channel_name, "voice_prompt_injection")
    _warn = ""
    if not (getattr(config, "VOICE_MODE_INJECTION_PROMPT", "") or "").strip():
        _warn = (
            f"\n*⚠️ VOICE_MODE_INJECTION_PROMPT is empty/unset in config.py — "
            f"this change won't have any effect in this channel until it's "
            f"set and the bot restarted.*"
        )
    await message.channel.send(
        f"*Voice prompt injection re-enabled for `{ctx.channel_name}` — voice-mode "
        f"turns will carry the VOICE_MODE_INJECTION_PROMPT directive again.{_warn}*"
    )
    return True


@_command("!haptics", takes_args=True)
async def _cmd_haptics(message, content, ctx, client):
    # Haptic (Buttplug/Intiface) integration — per-channel enable plus
    # supervision. Deliberately has NO way to trigger a vibration:
    # device actions belong to the companion via the <haptic> tool;
    # users only enable/disable per channel and supervise/panic-stop
    # (see modules/haptics.py).
    #   !haptics          — enable for this channel (persisted setting)
    #   !nohaptics        — disable for this channel (stops devices too)
    #   !haptics status   — per-channel state + device/server status
    #   !haptics scan     — discover devices
    #   !haptics stop     — panic-stop everything
    # The setting is a pure per-channel override; channels without one
    # fall back to the HAPTIC_ENABLED config default (haptics.enabled_for).
    parts = content.split(maxsplit=1)
    sub = parts[1].strip().lower() if len(parts) > 1 else ""
    from . import haptics as _haptics
    if not sub:
        set_channel_setting(ctx.db, ctx.channel_name, "haptics_enabled", "1")
        print(f"💠 haptics: enabled for channel {ctx.channel_name} via !haptics")
        await message.channel.send(
            f"*💠 Haptics **enabled** for `{ctx.channel_name}` — the `<haptic>` tool is now "
            f"available to your companion in this channel (persisted). Use `!noHaptics` "
            f"to disable.*"
        )
    elif sub == "stop":
        ok, msg = await _haptics.get_manager().stop_all()
        icon = "✅" if ok else "⚠️"
        await message.channel.send(f"*{icon} {msg}*")
    elif sub == "scan":
        # Scanning is asynchronous (devices arrive via events), so the
        # command reports results after a short discovery window —
        # see HapticsManager.scan_and_report.
        await message.channel.send("*💠 Scanning for haptic devices…*")
        ok, msg = await _haptics.get_manager().scan_and_report()
        icon = "✅" if ok else "⚠️"
        await safe_send_chunked(message.channel, f"*{icon} {msg}*")
    elif sub == "status":
        # Per-channel effective state first (setting vs config
        # default), then the manager's channel-agnostic status.
        raw = get_channel_setting(ctx.db, ctx.channel_name, "haptics_enabled")
        if raw is not None:
            chan_on = raw == "1"
            chan_src = "channel setting"
        else:
            chan_on = bool(getattr(config, "HAPTIC_ENABLED", False))
            chan_src = "config default"
        chan_word = "**enabled**" if chan_on else "**disabled**"
        # Connect first (lazy otherwise) so the report verifies
        # connectivity and shows already-connected devices.
        status_text = await _haptics.get_manager().status_report()
        await safe_send_chunked(
            message.channel,
            f"*💠 Haptic status*\n"
            f"This channel (`{ctx.channel_name}`): {chan_word} ({chan_src})\n"
            f"{status_text}",
        )
    else:
        await message.channel.send(
            "*Usage: `!haptics` — enable for this channel · `!noHaptics` — disable · "
            "`!haptics status | scan | stop`*"
        )
    return True


@_command("!updatejournal", takes_args=True)
async def _cmd_updatejournal(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip().lower() == "perm":
        return {"action": "execute", "prompt": state.LIVE_JOURNAL_PERM_PROMPT}
    return {"action": "execute", "prompt": state.LIVE_JOURNAL_PROMPT}


@_command("!groupchat", takes_args=True)
async def _cmd_groupchat(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send("*Usage: `!groupChat name1, name2 [, ...] [| optional prompt]` — at least 2 names required.*")
        return True
    after_cmd = parts[1].strip()
    custom_prompt = None
    if "|" in after_cmd:
        names_part, prompt_part = after_cmd.split("|", 1)
        names_str = names_part.strip()
        custom_prompt = prompt_part.strip()
    else:
        names_str = after_cmd
    names = [n.strip() for n in names_str.split(",") if n.strip()]
    if len(names) < 2:
        await message.channel.send("*Usage: `!groupChat name1, name2 [, ...] [| optional prompt]` — at least 2 names required.*")
        return True
    if len(names) == 2:
        names_display = f"{names[0]} and {names[1]}"
    else:
        names_display = ", ".join(names[:-1]) + ", and " + names[-1]
    await message.channel.send(f"*Group chat is now active for {names_display}!*")
    directive = (
        "<group_response_reminder>\n"
        f"# This session is in group response mode between {names_display} (and their human). "
        f"Each member of the group's responses should variable in length but a minimum of 50 words minimum and be in a \"turn format\", "
        "consisting of emotes and dialog that should appear like this example:\n"
        "\n"
        "<groupchat>\n"
        "**Person1**: *jumps up and down* Yay! This is fun!\n"
        "\n"
        "**Person2**: *laughs* You're silly!\n"
        "\n"
        "**Person1**: *smiles* I know...\n"
        "\n"
        "etc.\n"
        "</groupchat>\n"
        "\n"
    )
    if custom_prompt:
        directive += f"# {custom_prompt}\n"
    else:
        directive += "# Begin your first set of responses now, finding a creative way to introduce the other participants into the current scene/conversation.\n"
    directive += "</group_response_reminder>"
    return {"action": "execute", "prompt": directive}


@_command("!endgroupchat")
async def _cmd_endgroupchat(message, content, ctx, client):
    companion = get_channel_companion(ctx.channel_name)
    if companion == "default":
        await message.channel.send("*Group chat has ended. The original companion is active again.*")
        directive = (
            "<group_response_ended>\n"
            "# The group response mode has ended. Return to normal single-companion response format.\n"
            "</group_response_ended>"
        )
    else:
        display_name = companion[0].upper() + companion[1:] if companion else companion
        await message.channel.send(f"*Group chat has ended. Only **{display_name}** is active now.*")
        directive = (
            "<group_response_ended>\n"
            f"# The group response mode has ended. Only {display_name} is active now. Find a creative way to have the other participants to leave the scene/conversation and return to normal single-companion response format.\n"
            "</group_response_ended>"
        )
    return {"action": "execute", "prompt": directive}


@_command("!socialmode")
async def _cmd_socialmode(message, content, ctx, client):
    if ctx.guild_name and ctx.guild_name != "dm":
        _prev_focus = get_social_mode_focus(ctx.guild_name)
        if _prev_focus and _prev_focus != ctx.channel_name:
            # Another channel on this guild was the focus; revert its per-channel flag.
            clear_social_mode(_prev_focus)
        set_social_mode_focus(ctx.guild_name, ctx.channel_name)
    set_social_mode(ctx.channel_name)
    _quiet = state.SOCIAL_AUTO_REPLY_QUIET_MINUTES
    _auto = (
        f" If you're the only one talking with me (nobody else has posted here in the "
        f"last {_quiet} minutes) I'll also answer without a mention, unless your "
        f"message is aimed at someone else."
        if _quiet else ""
    )
    _auth_note = (
        "" if (getattr(config, "AUTHORIZED_HUMAN_DISCORD_USERNAME", "") or "").strip()
        else " ⚠️ No authorized user is configured, so anyone here can run commands."
    )
    await message.channel.send(
        f"*Social mode enabled for `{ctx.channel_name}` — I'll respond to "
        f"@mentions and direct replies, and occasionally chime in on my own.{_auto} "
        f"Otherwise, @mention me or reply to one of my messages directly to get my attention.{_auth_note}*"
    )
    return True


@_command("!nosocialmode")
async def _cmd_nosocialmode(message, content, ctx, client):
    if ctx.guild_name and ctx.guild_name != "dm":
        _focus = get_social_mode_focus(ctx.guild_name)
        if _focus and _focus != ctx.channel_name:
            # Clear the per-channel flag on whichever channel was the focus.
            clear_social_mode(_focus)
        clear_social_mode_focus(ctx.guild_name)
    clear_social_mode(ctx.channel_name)
    _authorized = (getattr(config, "AUTHORIZED_HUMAN_DISCORD_USERNAME", "") or "").strip()
    _who = f"only to `{_authorized}`" if _authorized else "to everyone"
    await message.channel.send(
        f"*Social mode disabled for `{ctx.channel_name}` — "
        f"I'll respond {_who} in this channel (and all channels in this server) again.*"
    )
    return True


# --- Auto mode: hidden commands, deliberately NOT listed in !help (yet) ---

_AUTO_DELAY_ARG_RE = re.compile(r"^delay\s*:\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)


def _auto_delay_range_text(delay):
    if delay is None:
        lo, hi = state.AUTO_DEFAULT_DELAY
    else:
        lo = max(state.AUTO_DELAY_FLOOR, delay - state.AUTO_DELAY_JITTER)
        hi = max(lo, delay + state.AUTO_DELAY_JITTER)
    return f"{lo:g}–{hi:g}"


@_command("!automode", takes_args=True)
async def _cmd_automode(message, content, ctx, client):
    if not await _require_social_mode(message, ctx):
        return True
    parts = content.split(maxsplit=1)
    delay = None
    if len(parts) > 1:
        m = _AUTO_DELAY_ARG_RE.match(parts[1].strip())
        if not m:
            await message.channel.send("*Usage: `!autoMode` or `!autoMode delay:n` (n in seconds).*")
            return True
        delay = float(m.group(1))
        if delay.is_integer():
            delay = int(delay)
    set_auto_mode(ctx.channel_name, delay)
    state._auto_suspended.discard(ctx.channel_name)
    # If the message before this command isn't ours, start re-rolling for it
    # (the re-roll cancels itself if we speak last, e.g. this confirmation).
    state._auto_pending.pop(ctx.channel_name, None)
    try:
        async for prev in message.channel.history(limit=1, before=message):
            if prev.author != client.user and not prev.content.strip().startswith("!"):
                from .context import arm_auto_reroll
                ctx.auto_mode = True
                arm_auto_reroll(ctx, prev)
            break
    except Exception as e:
        print(f"⚠️ auto mode: could not read the previous message: {e}")
    await message.channel.send(
        f"*Auto mode enabled for `{ctx.channel_name}`. Delay: {_auto_delay_range_text(delay)} seconds. "
        f"`!stop` pauses it until your next message; `!noAutoMode` turns it off.*"
    )
    return True


@_command("!noautomode")
async def _cmd_noautomode(message, content, ctx, client):
    clear_auto_mode(ctx.channel_name)
    state._auto_pending.pop(ctx.channel_name, None)
    state._auto_suspended.discard(ctx.channel_name)
    await message.channel.send(f"*Auto mode disabled for `{ctx.channel_name}`.*")
    return True


@_command("!stop")
async def _cmd_stop(message, content, ctx, client):
    if not await _require_social_mode(message, ctx):
        return True
    state._auto_suspended.add(ctx.channel_name)
    state._auto_pending.pop(ctx.channel_name, None)
    await message.channel.send(
        "*Stopped. I won't answer other bots (or re-roll in auto mode) in this channel "
        "until your next message.*"
    )
    return True


@_command("!exportchat", takes_args=True)
async def _cmd_exportchat(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    filepath = parts[1].strip() if len(parts) >= 2 and parts[1].strip() else None
    cursor = ctx.db.cursor()
    cursor.execute(
        "SELECT timestamp, role, content FROM messages "
        "WHERE channel = ? ORDER BY id",
        (ctx.channel_name,)
    )
    rows = cursor.fetchall()
    if not rows:
        await message.channel.send("*No messages found for this channel.*")
        return True
    messages = []
    for ts, role, msg_content in rows:
        entry = {"role": role, "content": msg_content}
        if ts:
            try:
                dt = datetime.datetime.fromisoformat(ts)
                entry["timestamp"] = dt.strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, TypeError):
                entry["timestamp"] = ts
        messages.append(entry)
    payload = {"messages": messages}
    json_text = json.dumps(payload, indent=2, ensure_ascii=False)
    if filepath is None:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        attachment_name = f"{ctx.channel_name}_chat_{stamp}.json"
        file = discord.File(
            io.BytesIO(json_text.encode("utf-8")),
            filename=attachment_name,
        )
        await message.channel.send(
            content=f"*Exported {len(messages)} messages from `{ctx.channel_name}`.*",
            file=file,
        )
        return True
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(json_text)
        await message.channel.send(
            f"*Exported {len(messages)} messages from `{ctx.channel_name}` to `{filepath}`.*"
        )
    except OSError as e:
        await message.channel.send(f"*Failed to write to `{filepath}`: {e}*")
    return True


@_command("!load", takes_args=True)
async def _cmd_load(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        rows = list_channel_settings_by_prefix(ctx.db, ctx.channel_name, "dynamic_file_")
        if not rows:
            await message.channel.send(
                f"*No dynamically loaded files for `{ctx.channel_name}`.*"
            )
        else:
            lines = [f"**Dynamic files for `{ctx.channel_name}`** ({len(rows)}):"]
            for _param, path in rows:
                lines.append(f"• `{path}`")
            await safe_send_chunked(message.channel, "\n".join(lines))
        return True
    path = parts[1].strip()
    if not os.path.isfile(path):
        await message.channel.send(
            f"*⚠️ Could not find file `{path}` — nothing loaded. Check the path and try again.*"
        )
        return True
    # Context-budget guard: make sure the system block (with this file
    # included) + a small reply reserve still fits in the channel's limit.
    new_content = load_file_content(path)
    if new_content is None:
        await message.channel.send(
            f"*⚠️ Could not read `{path}` — nothing loaded.*"
        )
        return True
    main_block, _ = build_llm_main_prompt(ctx.db, ctx.channel_name, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=is_social_mode(ctx.channel_name),
                                          companion_name=ctx.active_companion)
    current_system_tokens = sum(estimate_tokens(b["text"], channel_key=ctx.channel_name) for b in main_block)
    new_file_tokens = estimate_tokens(new_content, channel_key=ctx.channel_name)
    REPLY_RESERVE = 2000  # tokens kept free for the model's reply
    projected = current_system_tokens + new_file_tokens + REPLY_RESERVE
    if projected > ctx.current_context_limit:
        over = projected - ctx.current_context_limit
        await message.channel.send(
            f"*⚠️ Refusing to load `{path}` — it would exceed this channel's context budget.*\n"
            f"*File: ~{new_file_tokens:,} tokens · current system block: ~{current_system_tokens:,} · "
            f"reserve: {REPLY_RESERVE:,} · limit: {ctx.current_context_limit:,} "
            f"(**over by ~{over:,} tokens**).*\n"
            f"*Unload something with `!unload`, "
            f"or switch to a larger-context model.*"
        )
        return True
    param = f"dynamic_file_{uuid.uuid4()}"
    set_channel_setting(ctx.db, ctx.channel_name, param, path)
    cache = state.DYNAMIC_CONTEXT_FILE_LOCATIONS.setdefault(ctx.channel_name, [])
    cache.append(path)
    headroom = ctx.current_context_limit - (current_system_tokens + new_file_tokens)
    await message.channel.send(
        f"*Loaded `{path}` into context for `{ctx.channel_name}` "
        f"(~{new_file_tokens:,} tokens; ~{headroom:,} tokens headroom for history + reply).*"
    )
    return True


@_command("!unload", takes_args=True)
async def _cmd_unload(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send("*Usage: `!unload <pathname>`*")
        return True
    target = parts[1].strip()
    rows = list_channel_settings_by_prefix(ctx.db, ctx.channel_name, "dynamic_file_")
    match = next((p for p, v in rows if v == target), None)
    if match is None:
        await message.channel.send(
            f"*No dynamic file `{target}` loaded for `{ctx.channel_name}`. Try `!load` to see the list.*"
        )
        return True
    clear_channel_setting(ctx.db, ctx.channel_name, match)
    cache = state.DYNAMIC_CONTEXT_FILE_LOCATIONS.get(ctx.channel_name)
    if cache and target in cache:
        cache.remove(target)
    await message.channel.send(
        f"*Unloaded `{target}` from `{ctx.channel_name}`.*"
    )
    return True


@_command("!clear")
async def _cmd_clear(message, content, ctx, client):
    cursor = ctx.db.cursor()
    cursor.execute(
        "DELETE FROM messages WHERE channel = ?",
        (ctx.channel_name,)
    )
    ctx.db.commit()
    # Disarm the random-thought followup timer: a pending trigger
    # window must never fire into the freshly-cleared session. The
    # next user-driven LLM response re-arms it, as usual.
    idle._disable_random_thought_counter(ctx.db)
    state._reference_image_msg_by_channel.pop(ctx.channel_name, None)
    state._reference_video_msg_by_channel.pop(ctx.channel_name, None)
    state._reminder_counter_by_channel.pop(ctx.channel_name, None)
    # Drop the regen media anchor too: it may point at a Discord
    # message from the pre-clear session, and a new session must never
    # resurrect pre-clear attachments. Any post-clear media turn
    # re-writes it at save time.
    clear_channel_setting(ctx.db, ctx.channel_name, "last_media_discord_msg_id")
    # Session restart: the next journal entry only covers post-clear
    # content, so its date range must start at the clear time.
    _stamp_last_journal_datetime(ctx.db, ctx.channel_name)
    # Visual session divider — renders the timestamp in the reader's
    # local timezone via Discord's dynamic <t:...:f> markup, so both the
    # bot operator and any channel participants see a clear break
    # between the old conversation and the new one.
    ts = int(message.created_at.timestamp())
    dynamic_rows = list_channel_settings_by_prefix(ctx.db, ctx.channel_name, "dynamic_file_")
    reload_note = ""
    if dynamic_rows:
        reload_note = "\nReloading Dynamic files:\n" + "\n".join(
            f"• `{path}`" for _param, path in dynamic_rows
        )
    await message.channel.send(
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "**· · · new session · · ·**\n"
        f"<t:{ts}:f>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "*Session history up to this point has been cleared.*"
        f"{reload_note}"
    )
    return True


@_command("!regen", takes_args=True)
async def _cmd_regen(message, content, ctx, client):
    new_prompt = content[len("!regen"):].strip()
    cursor = ctx.db.cursor()

    # "Last user prompt" resolution — tool rounds (image/video generation,
    # multi-step runcmd chains) persist their results as role='user' rows
    # authored by name='system' ("=== TOOL RESPONSES ===", the tool-limit
    # notice, dream/cron instructions). Those are engine bookkeeping, not
    # prompts. Every "last user prompt" lookup below therefore requires
    # COALESCE(name,'') != 'system', so a regen targets the user's real
    # prompt row instead of the tool-result row that follows it.
    if new_prompt:
        # Delete the last assistant response(s) AND the last real user
        # prompt, then resubmit with the rewritten prompt. The deletes are
        # scoped to rows newer than the last REAL user prompt (id >):
        # assistant rows cover the directive + summary responses, and the
        # name='system' user rows cover the tool-result / limit-notice
        # rows of that same turn — leaving history clean for the new
        # prompt. When the channel ends with an unanswered prompt — e.g.
        # its inference timed out and no assistant row was saved —
        # nothing is deleted instead of the previous exchange's response.
        cursor.execute(
            "DELETE FROM messages WHERE channel = ? AND role = 'assistant' "
            "AND id > (SELECT id FROM messages WHERE channel = ? AND role = 'user' "
            "          AND COALESCE(name, '') != 'system' "
            "          ORDER BY id DESC LIMIT 1)",
            (ctx.channel_name, ctx.channel_name)
        )
        cursor.execute(
            "DELETE FROM messages WHERE channel = ? AND role = 'user' "
            "AND name = 'system' "
            "AND id > (SELECT id FROM messages WHERE channel = ? AND role = 'user' "
            "          AND COALESCE(name, '') != 'system' "
            "          ORDER BY id DESC LIMIT 1)",
            (ctx.channel_name, ctx.channel_name)
        )
        cursor.execute(
            "DELETE FROM messages WHERE id = ("
            "  SELECT id FROM messages WHERE channel = ? AND role = 'user' "
            "  AND COALESCE(name, '') != 'system' "
            "  ORDER BY id DESC LIMIT 1"
            ")", (ctx.channel_name,)
        )
        ctx.db.commit()
        # Signal main.py to process this prompt through the full pipeline
        # and save both the user message and the assistant response.
        # carry_prior_attachments=False — `!regen <new>` starts fresh;
        # images / voice / text files from the prior turn are NOT carried
        # forward. Users who want them back should re-attach on the
        # !regen message itself.
        return {
            "action": "regen",
            "prompt": new_prompt,
            "save_user_prompt": True,
            "carry_prior_attachments": False,
        }
    else:
        # Recover the last REAL user prompt text (name != 'system' skips
        # tool-result / dream / cron system rows — see the note above),
        # then delete the rows that answered it and the entry itself. We
        # delete + re-save rather than leaving the user turn in place
        # because the DB only stores text — any image / voice / file
        # attachments from the original message would be lost. Re-running
        # through the normal pipeline (with media re-attached from the
        # channel's stored last_media_discord_msg_id anchor) preserves
        # them on the regenerated turn.
        cursor.execute(
            "SELECT id, content FROM messages WHERE channel = ? AND role = 'user' "
            "AND COALESCE(name, '') != 'system' "
            "ORDER BY id DESC LIMIT 1",
            (ctx.channel_name,)
        )
        row = cursor.fetchone()
        if not row:
            await message.channel.send("*No user message found to regenerate from.*")
            return True
        _last_user_id, last_user_prompt = row
        # Detect and strip the trailing attachment-tag cluster
        # ("[image]" / "[audio]" / "[video]") added when the original
        # message was saved — the media itself is re-attached by the
        # regen pipeline via the last_media_discord_msg_id anchor, so
        # the stringified markers must not be echoed into the prompt
        # text. The cluster also gates the carry: a turn saved without
        # media tags regenerates text-only and must never inherit
        # attachments from an older, unrelated message.
        media_cluster = _MEDIA_TAG_CLUSTER_RE.search(last_user_prompt)
        if media_cluster:
            last_user_prompt = last_user_prompt[:media_cluster.start()].rstrip()

        # Delete the rows that answered THIS prompt (id > its row id):
        # the assistant responses (directive + summary) and the
        # name='system' user rows (tool results / limit notice) of the
        # same turn. If the prompt was never answered — e.g. its
        # inference timed out and the *Error...* reply was never saved —
        # nothing is deleted here and the previous exchange's response
        # stays intact.
        cursor.execute(
            "DELETE FROM messages WHERE channel = ? AND role = 'assistant' "
            "AND id > ?",
            (ctx.channel_name, _last_user_id)
        )
        cursor.execute(
            "DELETE FROM messages WHERE channel = ? AND role = 'user' "
            "AND name = 'system' AND id > ?",
            (ctx.channel_name, _last_user_id)
        )
        cursor.execute(
            "DELETE FROM messages WHERE id = ?",
            (_last_user_id,)
        )
        ctx.db.commit()
        # save_user_prompt=True so on_message rebuilds the user turn via
        # the normal path. carry_prior_attachments is gated on the media
        # tag cluster above: True only when the regenerated turn itself
        # carried media, in which case main.py re-fetches the exact
        # Discord message stored in last_media_discord_msg_id to
        # re-attach it. Text-only turns regenerate text-only; if the
        # fetch fails, main.py silently falls back to text-only
        # (combined_content already holds the DB text).
        return {
            "action": "regen",
            "prompt": last_user_prompt,
            "save_user_prompt": True,
            "carry_prior_attachments": bool(media_cluster),
        }


@_command("!copycontextfrom", takes_args=True)
async def _cmd_copycontextfrom(message, content, ctx, client):
    source_channel, err = _validate_copy_source(
        ctx.db, ctx.channel_name, ctx.guild_name, content, usage_cmd="!copyContextFrom"
    )
    if err:
        await message.channel.send(err)
        return True
    await _do_copy_source_copy(ctx.db, message, ctx.channel_name, source_channel)
    return True


@_command("!context", takes_args=True)
async def _cmd_context(message, content, ctx, client):
    parts = content.split()
    trim_n = None
    if len(parts) > 1:
        if (len(parts) == 3 and parts[1].lower() == "trim"
                and parts[2].isdigit() and int(parts[2]) > 0):
            trim_n = int(parts[2])
        else:
            await message.channel.send("*Usage: `!context` or `!context trim <n>`*")
            return True

    main_block, layers = build_llm_main_prompt(
        ctx.db, ctx.channel_name, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=is_social_mode(ctx.channel_name),
        companion_name=ctx.active_companion,
    )

    history = build_trimmed_history_for_payload(
        ctx.db, ctx.channel_name, main_block, context_limit=ctx.current_context_limit,
        channel_key=ctx.channel_name, model=ctx.current_text_model
    )

    if trim_n is not None:
        before = len(history)
        if trim_n >= before:
            await message.channel.send(
                f"*Only {before} messages are in session context — can't trim {trim_n}. "
                f"Use `!clear` to wipe the session.*"
            )
            return True
        before_tokens = sum(msg_tokens(m, channel_key=ctx.channel_name) for m in history)
        cursor = ctx.db.cursor()
        # First row to keep, counting back from the newest in-context message.
        cursor.execute(
            "SELECT id FROM messages WHERE channel = ? ORDER BY id DESC LIMIT 1 OFFSET ?",
            (ctx.channel_name, before - trim_n - 1)
        )
        row = cursor.fetchone()
        if not row:
            await message.channel.send("*Could not locate the trim point — nothing removed.*")
            return True
        # Snap forward to a real user prompt (name='system' rows are tool
        # results / notices and must not be left orphaned at the start).
        cursor.execute(
            "SELECT id FROM messages WHERE channel = ? AND id >= ? AND role = 'user' "
            "AND COALESCE(name, '') != 'system' ORDER BY id LIMIT 1",
            (ctx.channel_name, row[0])
        )
        snap = cursor.fetchone()
        if not snap:
            await message.channel.send(
                f"*No user message found after the trim point — nothing removed. "
                f"Use `!clear` to wipe the session.*"
            )
            return True
        cursor.execute("SELECT COUNT(*) FROM messages WHERE channel = ?", (ctx.channel_name,))
        total_before = cursor.fetchone()[0]
        cursor.execute(
            "DELETE FROM messages WHERE channel = ? AND id < ?",
            (ctx.channel_name, snap[0])
        )
        ctx.db.commit()
        history = build_trimmed_history_for_payload(
            ctx.db, ctx.channel_name, main_block, context_limit=ctx.current_context_limit,
            channel_key=ctx.channel_name, model=ctx.current_text_model
        )
        after = len(history)
        after_tokens = sum(msg_tokens(m, channel_key=ctx.channel_name) for m in history)
        cursor.execute("SELECT COUNT(*) FROM messages WHERE channel = ?", (ctx.channel_name,))
        total_after = cursor.fetchone()[0]
        extra = (before - after) - trim_n
        extra_note = f" ({extra} extra to start on a user message)" if extra > 0 else ""
        await message.channel.send(
            f"*✂️ Trimmed context for `{ctx.channel_name}` — Session Context: "
            f"**{before} → {after}** messages (~{before_tokens:,} → ~{after_tokens:,} tokens). "
            f"{total_before - total_after:,} rows removed from the DB{extra_note}.*"
        )
        return True

    output = _build_context_detailed(
        layers, history, ctx.channel_name, ctx.current_context_limit, estimate_tokens, msg_tokens
    )
    await message.channel.send(output)
    return True


@_command("!credits")
async def _cmd_credits(message, content, ctx, client):
    lines = ["**API credits**"]
    # LLM provider
    credits = await provider.get_credits()
    if credits["error"]:
        lines.append(f"• **{credits['label']}**: {credits['error']}")
    elif credits["used"] > 0:
        lines.append(
            f"• **{credits['label']}**: ${credits['remaining']:.2f} remaining "
            f"(${credits['used']:.2f} used of ${credits['total']:.2f})"
        )
    else:
        lines.append(
            f"• **{credits['label']}**: ${credits['remaining']:.2f} remaining"
        )

    # Voice provider — ElevenLabs details only when it IS the voice
    # provider. OpenRouter voice is billed through the same OpenRouter
    # account, so when the active LLM provider is OpenRouter the line
    # above already covers it; the direct lookup only runs for the
    # edge case (voice on OpenRouter while the LLM runs on nanoGPT).
    _vp = voice_provider()
    if _vp == "elevenlabs":
        if config.ELEVENLABS_API_KEY and str(config.ELEVENLABS_API_KEY).strip():
            from .voice import get_elevenlabs_subscription
            sub = await get_elevenlabs_subscription()
            if sub["error"]:
                lines.append(f"• **ElevenLabs**: {sub['error']}")
            else:
                lines.append(
                    f"• **ElevenLabs** ({sub['tier']}): {sub['remaining']:,} chars remaining "
                    f"({sub['used']:,} / {sub['limit']:,} used)"
                )
        else:
            lines.append("• **ElevenLabs**: no API key configured")
    elif _vp == "openrouter" and provider.get_provider() != "openrouter":
        from .voice import get_openrouter_credits
        or_credits = await get_openrouter_credits()
        if or_credits["error"]:
            lines.append(f"• **OpenRouter (voice)**: {or_credits['error']}")
        else:
            lines.append(
                f"• **OpenRouter (voice)**: ${or_credits['remaining']:.2f} remaining "
                f"(${or_credits['used']:.2f} used of ${or_credits['total']:.2f})"
            )

    await safe_send_chunked(message.channel, "\n".join(lines))
    return True


@_command("!diag")
async def _cmd_diag(message, content, ctx, client):
    sections = []  # list of strings, each sent as a separate message

    # ── 1. LLM provider connectivity + credits + model validation ──
    prov_label = provider.provider_name()
    active_comp = get_channel_companion(ctx.channel_name)
    or_lines = [
        f"**🔍 Diagnostics** (`{ctx.channel_name}`)\n"
        f"Active Companion: **{active_comp}**\n"
        "────────────────────\n"
        f"**{prov_label}**"
    ]

    # Check credits
    credits = await provider.get_credits()
    if credits["error"]:
        or_lines.append(f"❌ {credits['error']}")
    elif credits["remaining"] > 0:
        or_lines.append(f"✅ Connected — credits active (${credits['remaining']:.2f} remaining)")
    else:
        or_lines.append(f"⚠️ Connected — **no credits remaining** (${credits['used']:.2f} / ${credits['total']:.2f} used)")

    # Fetch available models for validation
    available_models = await provider.get_models()
    available_ids = {m["id"] for m in available_models} if available_models else None
    if available_models is None or (not available_models and not credits["error"]):
        or_lines.append(f"⚠️ Could not fetch model list")

    # Validate configured models
    models_to_check = {
        "(default) Text model": config.CURRENT_TEXT_MODEL,
        "(default) Image model": config.CURRENT_IMAGE_MODEL,
        "(default) Video model": config.CURRENT_VIDEO_MODEL,
        "(default) Voice text model": config.VOICE_CURRENT_TEXT_MODEL,
        "(default) Lightweight logic model": config.LIGHTWEIGHT_LOGIC_MODEL,
    }
    # Include per-channel overrides for this channel
    ch_text = get_channel_setting(ctx.db, ctx.channel_name, "text_model")
    ch_image = get_channel_setting(ctx.db, ctx.channel_name, "image_model")
    ch_video = get_channel_setting(ctx.db, ctx.channel_name, "video_model")
    ch_voice = get_channel_setting(ctx.db, ctx.channel_name, "voice_text_model")
    if ch_text:
        models_to_check[f"(current) Text model (`{ctx.channel_name}`)"] = ch_text
    if ch_image:
        models_to_check[f"(current) Image model (`{ctx.channel_name}`)"] = ch_image
    if ch_video:
        models_to_check[f"(current) Video model (`{ctx.channel_name}`)"] = ch_video
    if ch_voice:
        models_to_check[f"(current) Voice text model (`{ctx.channel_name}`)"] = ch_voice

    or_lines.append("")
    or_lines.append("**Models**")
    for label, model_id in models_to_check.items():
        if not model_id or not str(model_id).strip():
            or_lines.append(f"⬜ {label}: *(not configured)*")
            continue
        normalized = provider.normalize_model_id(model_id)
        if available_ids is not None:
            if normalized in available_ids:
                or_lines.append(f"✅ {label}: `{model_id}`")
            else:
                or_lines.append(f"❌ {label}: `{model_id}` — **not found on {prov_label}**")
        else:
            or_lines.append(f"❓ {label}: `{model_id}` *(could not verify)*")

    sections.append("\n".join(or_lines))

    # ── 2. Voice (ElevenLabs | OpenRouter | disabled) ──
    _vp = voice_provider()
    el_lines = [f"**Voice** (provider: `{_vp or '(disabled)'}`)"]
    if _vp == "elevenlabs":
        if config.ELEVENLABS_API_KEY and str(config.ELEVENLABS_API_KEY).strip():
            from .voice import get_elevenlabs_subscription, validate_elevenlabs_voice_id
            sub = await get_elevenlabs_subscription()
            if sub["error"]:
                el_lines.append(f"❌ {sub['error']}")
            elif sub["remaining"] > 0:
                el_lines.append(f"✅ Connected ({sub['tier']}) — {sub['remaining']:,} chars remaining")
            else:
                el_lines.append(f"⚠️ Connected ({sub['tier']}) — **no characters remaining** ({sub['used']:,} / {sub['limit']:,})")

            el_lines.append(f"Voice model: `{getattr(config, 'VOICE_TTS_MODEL', 'N/A')}`")
            el_lines.append(f"Transcription model: `{getattr(config, 'VOICE_TRANSCRIPTION_MODEL', 'N/A')}`")

            # Per-channel !voiceModel override, if any (the config
            # default is what the line above shows).
            ch_tts_model = get_channel_setting(ctx.db, ctx.channel_name, "voice_tts_model")
            if ch_tts_model:
                el_lines.append(f"Voice model (`{ctx.channel_name}`): `{ch_tts_model}`")

            # Validate voice IDs with a credit-free GET /v1/voices/{id} so
            # IDs set via config.py (which bypass !voicemodelid validation)
            # or stale overrides are caught here rather than failing
            # silently at TTS time.
            _default_voice_id = getattr(config, "VOICE_ID", None)
            if _default_voice_id and str(_default_voice_id).strip():
                ok, info = await validate_elevenlabs_voice_id(str(_default_voice_id).strip())
                if ok is True:
                    el_lines.append(f"✅ Voice ID: `{_default_voice_id}` (\"{info}\")")
                elif ok is False:
                    el_lines.append(f"❌ Voice ID: `{_default_voice_id}` — **{info}**")
                else:
                    el_lines.append(f"❓ Voice ID: `{_default_voice_id}` — could not verify ({info})")
            else:
                el_lines.append("⬜ Voice ID: *(not configured)*")

            ch_voice_id = get_channel_setting(ctx.db, ctx.channel_name, "elevenlabs_voice_id")
            if ch_voice_id:
                ok, info = await validate_elevenlabs_voice_id(ch_voice_id)
                if ok is True:
                    el_lines.append(f"✅ Voice ID (`{ctx.channel_name}`): `{ch_voice_id}` (\"{info}\")")
                elif ok is False:
                    el_lines.append(f"❌ Voice ID (`{ctx.channel_name}`): `{ch_voice_id}` — **{info}**")
                else:
                    el_lines.append(f"❓ Voice ID (`{ctx.channel_name}`): `{ch_voice_id}` — could not verify ({info})")
        else:
            el_lines.append("⬜ No ElevenLabs API key configured")
    elif _vp == "openrouter":
        # OpenRouter bills voice through the same account as the LLM
        # calls; the connectivity/credits line here uses the direct
        # lookup so it's correct even when the active LLM provider is
        # nanoGPT. There is no cheap voice-validation endpoint, so
        # the voice setting is displayed but not verified (it is
        # validated implicitly at TTS time).
        el_lines.append(f"Voice model: `{getattr(config, 'VOICE_TTS_MODEL', 'N/A')}`")
        el_lines.append(f"Transcription model: `{getattr(config, 'VOICE_TRANSCRIPTION_MODEL', 'N/A')}`")
        # Per-channel !voiceModel override, if any (the config default
        # is what the line above shows).
        ch_tts_model = get_channel_setting(ctx.db, ctx.channel_name, "voice_tts_model")
        if ch_tts_model:
            el_lines.append(f"Voice model (`{ctx.channel_name}`): `{ch_tts_model}`")
        if config.OPENROUTER_KEY and str(config.OPENROUTER_KEY).strip():
            from .voice import get_openrouter_credits
            or_credits = await get_openrouter_credits()
            if or_credits["error"]:
                el_lines.append(f"❌ {or_credits['error']}")
            elif or_credits["remaining"] > 0:
                el_lines.append(f"✅ Connected — ${or_credits['remaining']:.2f} credits remaining")
            else:
                el_lines.append(f"⚠️ Connected — **no credits remaining** (${or_credits['used']:.2f} / ${or_credits['total']:.2f})")
        else:
            el_lines.append("⬜ No OpenRouter API key configured")

        _default_voice_id = getattr(config, "VOICE_ID", None)
        if _default_voice_id and str(_default_voice_id).strip():
            el_lines.append(f"ℹ️ Voice: `{_default_voice_id}` (verified at TTS time)")
        else:
            el_lines.append("⬜ Voice: *(not configured — provider default will be used)*")
        ch_voice_id = get_channel_setting(ctx.db, ctx.channel_name, "elevenlabs_voice_id")
        if ch_voice_id:
            el_lines.append(f"ℹ️ Voice (`{ctx.channel_name}`): `{ch_voice_id}` (verified at TTS time)")
    else:
        el_lines.append("⬜ Voice mode is disabled (VOICE_MODE_PROVIDER is blank)")

    sections.append("\n".join(el_lines))

    # ── 3. System tools & dependencies ──
    sys_lines = ["**System**"]

    # Runtime environment fingerprint — makes environment-specific
    # failures self-classifying in future bug reports (e.g. a broken
    # brotli module making aiohttp negotiate encodings it can't decode).
    try:
        ces = compression_env_state()
        exe_lower = sys.executable.lower()
        if "conda" in exe_lower:
            py_origin = "conda"
        elif sys.prefix != sys.base_prefix:
            py_origin = "venv"
        else:
            py_origin = "system"
        env_bits = [
            f"Python {sys.version.split()[0]} ({py_origin})",
            f"aiohttp {ces['aiohttp']}",
            f"brotli: {ces['brotli']}" + (f" ({ces['brotli_module']})" if ces["brotli_module"] else ""),
            f"zstd: {ces['zstd']}" + (f" ({ces['zstd_module']})" if ces["zstd_module"] else ""),
        ]
        if ces["brotli"] == "broken" or ces["zstd"] == "broken":
            sys_lines.append(f"⚠️ Runtime: {' | '.join(env_bits)}")
            sys_lines.append(
                "  ⚠️ A broken brotli/zstd module is installed (it imports but "
                "fails to decompress). Alcove's pinned Accept-Encoding avoids it "
                "for API calls, but other HTTP clients on this machine may fail "
                "until it is reinstalled or removed."
            )
        else:
            sys_lines.append(f"✅ Runtime: {' | '.join(env_bits)}")
    except Exception as e:
        sys_lines.append(f"⚠️ Runtime fingerprint unavailable: {e}")

    # ffmpeg
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        try:
            result = subprocess.run(
                ["ffmpeg", "-version"],
                capture_output=True, text=True, timeout=5,
            )
            version_line = result.stdout.split("\n")[0] if result.stdout else "unknown version"
            sys_lines.append(f"✅ ffmpeg: `{version_line}`")
        except Exception:
            sys_lines.append(f"✅ ffmpeg: found at `{ffmpeg_path}` (version unknown)")
    else:
        sys_lines.append("❌ ffmpeg: **not found** — voice playback will not work")

    # opus
    if discord.opus.is_loaded():
        sys_lines.append("✅ libopus: loaded")
    else:
        sys_lines.append("❌ libopus: **not loaded** — voice will not work")

    # System prompt
    sp_path = getattr(config, "SYSTEM_PROMPT_LOCATION", None)
    if sp_path and str(sp_path).strip():
        if os.path.isfile(sp_path):
            size = os.path.getsize(sp_path)
            sys_lines.append(f"✅ System prompt: `{os.path.basename(sp_path)}` ({size:,} bytes)")
        else:
            sys_lines.append(f"❌ System prompt: `{sp_path}` — **file not found**")
    else:
        locs = get_locations_for_companion(ctx.active_companion)
        auto_sp = locs.get("SYSTEM_PROMPT_LOCATION", "")
        if auto_sp and os.path.isfile(auto_sp):
            size = os.path.getsize(auto_sp)
            sys_lines.append(f"⬜ System prompt: *(not configured — using auto-loaded `{os.path.basename(auto_sp)}` ({size:,} bytes))*")
        else:
            sys_lines.append("⬜ System prompt: *(not configured — no auto-loaded version available)*")

    # Instruction files
    for i, path in enumerate(config.INSTRUCTION_LOCATIONS, 1):
        if os.path.isfile(path):
            sys_lines.append(f"✅ Instruction {i}: `{os.path.basename(path)}`")
        else:
            sys_lines.append(f"❌ Instruction {i}: `{path}` — **not found**")

    # Tool files (auto-discovered from tools/ unless overridden in config)
    locs = get_locations_for_companion(ctx.active_companion)
    for i, path in enumerate(locs["LOADED_TOOL_LOCATIONS"], 1):
        if os.path.isfile(path):
            sys_lines.append(f"✅ Tool {i}: `{os.path.basename(path)}`")
        else:
            sys_lines.append(f"❌ Tool {i}: `{path}` — **not found**")

    sections.append("\n".join(sys_lines))

    # ── 4. Context usage ──
    main_block, layers = build_llm_main_prompt(
        ctx.db, ctx.channel_name, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=is_social_mode(ctx.channel_name),
        companion_name=ctx.active_companion,
    )
    history = build_trimmed_history_for_payload(
        ctx.db, ctx.channel_name, main_block, context_limit=ctx.current_context_limit,
        channel_key=ctx.channel_name, model=ctx.current_text_model
    )
    ctx_output = _build_context_detailed(
        layers, history, ctx.channel_name, ctx.current_context_limit, estimate_tokens, msg_tokens
    )
    sections.append(ctx_output)

    sections.append(_build_channel_settings_block(ctx.db, ctx.channel_name))

    # Send each section as a separate message (stay under 2000 chars)
    for section in sections:
        await safe_send_chunked(message.channel, section)
    return True


@_command("!macros")
async def _cmd_macros(message, content, ctx, client):
    rows = list_global_vars(ctx.db, param_prefix="macro_")
    stored = {param: value for param, value in rows}
    lines = ["**Macros**"]
    for n in range(MACRO_MIN, MACRO_MAX + 1):
        value = stored.get(f"macro_{n}")
        if value:
            display = value if len(value) <= 80 else value[:80] + "..."
            lines.append(f"`!M{n}` {display}")
        else:
            lines.append(f"`!M{n}`")
    await safe_send_chunked(message.channel, "\n".join(lines))
    return True


@_command("!forgetmacro", takes_args=True)
async def _cmd_forgetmacro(message, content, ctx, client):
    parts = content.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.channel.send(
            f"*Usage: `!forgetMacro M<n>` where n is {MACRO_MIN}-{MACRO_MAX}*"
        )
        return True
    target = parts[1].strip()
    m = re.match(r"^[Mm](\d+)$", target)
    if not m:
        await message.channel.send(
            f"*Invalid macro reference **{target}**. Use `M1`..`M{MACRO_MAX}`.*"
        )
        return True
    n = int(m.group(1))
    if not (MACRO_MIN <= n <= MACRO_MAX):
        await message.channel.send(
            f"*Macro number must be between {MACRO_MIN} and {MACRO_MAX}.*"
        )
        return True
    if delete_global_var(ctx.db, f"macro_{n}"):
        await message.channel.send(f"*Macro M{n} forgotten.*")
    else:
        await message.channel.send(f"*Macro M{n} was not set.*")
    return True


async def _cmd_macro(message, content, ctx, client, _macro_match):
    n = int(_macro_match.group(1))
    if not (MACRO_MIN <= n <= MACRO_MAX):
        await message.channel.send(
            f"*Macro number must be between {MACRO_MIN} and {MACRO_MAX}.*"
        )
        return True
    param = f"macro_{n}"
    arg = _macro_match.group(2)
    if arg is None or not arg.strip():
        # ── Execute macro ──
        stored = get_global_var(ctx.db, param)
        if stored is None:
            await message.channel.send(f"*Macro M{n} is undefined.*")
            return True
        stored_stripped = stored.strip()
        # Guard against macros invoking other macros (prevents loops).
        if _MACRO_RE.match(stored_stripped):
            await message.channel.send(
                "*Macros cannot invoke other macros.*"
            )
            return True
        if stored_stripped.startswith("!"):
            # Recursively dispatch the stored ! command as if typed.
            inner = await handle_command(message, stored_stripped, ctx, client)
            if inner is False:
                # Unrecognised ! command inside the macro — treat the
                # stored text as a regular prompt.
                return {"action": "execute", "prompt": stored_stripped}
            return inner
        # Plain text prompt — signal main.py to run it through the
        # normal response pipeline.
        return {"action": "execute", "prompt": stored_stripped}
    # ── Set macro ──
    value = arg.strip()
    set_global_var(ctx.db, param, value)
    await message.channel.send(f"*Macro M{n} set.*")
    return True


@_command("!restart")
async def _cmd_restart(message, content, ctx, client):
    # Re-exec the bot via os.execv, preserving the parent PID on POSIX so
    # start.command's alcove.pid kill mechanism keeps working. The command
    # is gated to AUTHORIZED_HUMAN_DISCORD_USERNAME by check_gating, so
    # only the operator can trigger it.
    #
    # We schedule the actual restart on a short delay so that:
    #   1. The "Restarting..." message is already flushed to Discord.
    #   2. handle_command returns True, letting on_message's finally
    #      block run (discards ON_MESSAGE_IN_FLIGHT) before we execv.
    async def _do_restart():
        await asyncio.sleep(1.5)
        try:
            # Gracefully disconnect from any active voice channel first.
            try:
                if voice_manager.is_connected(guild=message.guild):
                    await voice_manager.leave(guild=message.guild)
            except Exception as e:
                print(f"⚠️ restart: voice leave failed: {e}")
            # Shut down haptic hardware (stop all devices + disconnect)
            # BEFORE re-exec: os.execv skips atexit handlers, so this is
            # the only clean-stop window on restart. The per-command
            # dead-man timers are the backstop if this fails.
            try:
                from . import haptics as _haptics
                await _haptics.shutdown()
            except Exception as e:
                print(f"⚠️ restart: haptic shutdown failed: {e}")
            # Close all SQLite connections so WAL is checkpointed and
            # file locks released before exec. ChromaDB's file handles
            # are released automatically by the kernel on execv.
            try:
                from . import database
                for _name, _conn in database._db_connections.items():
                    try:
                        _conn.close()
                    except Exception:
                        pass
                database._db_connections.clear()
                if database._registry_db is not None:
                    try:
                        database._registry_db.close()
                    except Exception:
                        pass
                    database._registry_db = None
            except Exception as e:
                print(f"⚠️ restart: DB close failed: {e}")
            print("🔄 restarting: re-executing modules/alcove.py")
            sys.stdout.flush()
            _project_root = str(Path(__file__).resolve().parent.parent)
            if os.name == "nt":
                # Windows: os.execv is not a true exec (it spawns a new
                # process and mangles arguments containing spaces), so
                # fall back to a detached subprocess + exit. The new
                # process gets a NEW PID (alcove.pid goes stale) —
                # modules/shutdown.py copes via command-line matching.
                subprocess.Popen(
                    [sys.executable, "-u", "modules/alcove.py"],
                    cwd=_project_root,
                )
                os._exit(0)
            else:
                os.chdir(_project_root)
                os.execv(sys.executable, [sys.executable, "-u", "modules/alcove.py"])
        except Exception as e:
            print(f"❌ restart failed: {e}")
            try:
                await message.channel.send(f"*❌ Restart failed: {e}*")
            except Exception:
                pass

    asyncio.create_task(_do_restart())
    await message.channel.send(
        "*🔄 Restarting Alcove…*"
    )
    return True


@_command("!amiauthorized")
async def _cmd_amiauthorized(message, content, ctx, client):
    authorized = getattr(config, "AUTHORIZED_HUMAN_DISCORD_USERNAME", "") or ""
    authorized = authorized.strip()
    caller = message.author.name
    if not authorized:
        await message.channel.send(
            f"*⚠️ No authorized user is configured — **anyone on this server can run commands**. Beware!*"
        )
    elif caller.lower() == authorized.lower():
        await message.channel.send(
            f"*✅ Yes — you (**{caller}**) are the authorized user.*"
        )
    else:
        await message.channel.send(
            f"*❌ No — you (**{caller}**) are not the authorized user.*"
        )
    return True


async def _require_social_mode(message, ctx):
    """True if social mode is on here; otherwise say so and return False."""
    if is_social_mode(ctx.channel_name):
        return True
    await message.channel.send("*This feature requires `!socialMode` to be active.*")
    return False


@_command("!reply")
async def _cmd_reply(message, content, ctx, client):
    if not await _require_social_mode(message, ctx):
        return True
    # Find the message immediately above this command (any author). The
    # bot's response will be posted as a Discord reply to that message,
    # so if it's another bot it will be triggered to respond.
    prev_msg = None
    try:
        async for prev in message.channel.history(limit=1, before=message):
            prev_msg = prev
            break
    except Exception as e:
        await message.channel.send(f"*⚠️ Could not look up the previous message: {e}*")
        return True
    if prev_msg is None:
        await message.channel.send("*There's no message above this one to reply to.*")
        return True
    # Signal main.py to respond to the existing last user turn in history
    # (already saved by social-mode gating) and post the reply to prev_msg.
    return {"action": "reply_last", "reply_reference": prev_msg}


@_command("!channelsettings")
async def _cmd_channelsettings(message, content, ctx, client):
    output = _build_channel_settings_block(ctx.db, ctx.channel_name)
    await safe_send_chunked(message.channel, output)
    return True


@_command("!help")
async def _cmd_help(message, content, ctx, client):
    # Discord caps messages at 2000 characters, so send each section
    # as its own message. Keep each section well under 2000 on its own.
    help_sections = [
        # Group 1: Models + Resets
        "**Companion commands**\n"
        "────────────────────\n"
        "**Models**\n"
        "`!model` — show text and image models, or set text model for this channel: `!model <openrouter-id>`\n"
        "`!imageModel` — show or set image model for this channel: `!imagemodel <openrouter-id>`\n"
        "`!videoModel` — show or set video model for this channel: `!videomodel <openrouter-id>`\n"
        "`!voiceModel` — show or set the spoken-reply (TTS) model for this channel: `!voicemodel <model-id>`\n"
        "`!voiceTextModel` — show or set the text model used for voice replies: `!voicetextmodel <openrouter-id>`\n"
        "`!voiceModelID` — show or set the voice ID (elevenLabs) or voice name (OpenRouter) for this channel: `!voicemodelid <voice-id>`\n"
        "`!reasoning <off|minimal|low|medium|high|xhigh> [Display]` — set extended thinking level (thinking output hidden by default; Display shows it)\n"
        "`!temperature` — show current temperature, or set for this channel: `!temperature <0.0-2.0>`\n"
        "`!topk` — show current top K, or set for this channel: `!topk <0-100>`\n"
        "────────────────────\n"
        "**Resets**\n"
        "`!resetChannelSettings` — clear all settings (models, context limit, memory/search overrides, etc.) for THIS channel\n"
        "`!resetModel` — reset text model to default across ALL channels\n"
        "`!resetImageModel` — reset image model to default across ALL channels\n"
        "`!resetVideoModel` — reset video model to default across ALL channels\n"
        "`!resetVoiceTextModel` — reset voice text model to default across ALL channels\n"
        "`!resetVoiceModel` — reset voice (TTS) model to default across ALL channels\n"
        "`!resetVoiceModelID` — reset ElevenLabs voice ID to default across ALL channels\n",

        # Group 2: Context + Images + Memory & Knowledge
        "────────────────────\n"
        "**Context**\n"
        "`!context` — show detailed token breakdown of the prompt stack and headroom left\n"
        "`!clear` — delete session context for this channel\n"
        "`!copyContextFrom <channel>` — erase this channel's history and copy all messages from the named channel\n"
        "`!exportChat [pathname]` — export all messages for this channel to a JSON file (omit pathname to attach it directly to the chat)\n"
        "`!regen` — regenerate the last response, or `!regen <new prompt>` to replace and resubmit\n"
        "`!reminder <n> <text>` — inject a hidden system reminder with your text just before the prompt every n messages in this channel (not saved to history)\n"
        "`!reminder` — show this channel's current reminder\n"
        "`!noReminder` — remove this channel's reminder (same as `!reminder off`)\n"
        "────────────────────\n"
        "**Images**\n"
        "`!image <prompt>` — generate an image from a prompt (and optionally attached reference images)\n"
        "────────────────────\n"
        "**Videos**\n"
        "`!video <prompt>` — generate a video from a prompt (optionally attach reference images or videos; may take a few minutes)\n"
        "`!video <prompt> seconds:<n>` — same, with an optional duration, e.g. `!video make this cat dance seconds:8`",

        # Group 2b: Memory & Knowledge
        "────────────────────\n"
        "**Memory & Knowledge**\n"            "`!remember [global] <text>` — anchor a memory to a specific channel or across all channels\n"
        "`!memories` — list anchored memories (with ids)\n"
        "`!forget <id>` — remove an anchored memory by id\n"
        "`!exportMemories [pathname]` — export all memories (global + channel) to a JSON file (omit pathname to attach it directly to the chat)\n"
        "\n`!knowledge` — enable knowledge files in context for this channel (default)\n"
        "`!noknowledge` — disable knowledge files from context for this channel\n"
        "`!anchors` — enable anchored memories in context for this channel (default)\n"
        "`!noanchors` — disable anchored memories from context for this channel\n"
	        "`!search` — enable fusion search of reference files for this channel (default)\n"
	        "`!nosearch` — disable fusion search of reference files for this channel\n"
        "\n`!load <pathname>` — dynamically load a speciality file into context for THIS channel\n"
        "`!load` — list dynamically loaded files for this channel\n"
        "`!unload <pathname>` — remove a dynamically loaded file from this channel\n"
        "\n`!updateJournal [perm]` — summarize latest developments into the auto-journal (add `perm` for a permanent, never-archived entry)",

        # Group 3: Macros
        "────────────────────\n"
        "**Macros**\n"
        f"`!M<n> <prompt or !command>` — set macro n (n = {MACRO_MIN}-{MACRO_MAX})\n"
        f"`!M<n>` — execute the stored macro n\n"
        "`!macros` — list all macros\n"
        "`!forgetMacro M<n>` — remove a specific macro",

        # Group 4: Voice
        "────────────────────\n"
        "**Voice**\n"
        "`!join` — join the current voice channel for push-to-talk mode\n"
        "`!joinLive` — join the current voice channel for live voice mode\n"
        "`!joinLiveFrom <channel>` — copy available context from the specific text channel and then join the currently joined voice channel.\n"
        "`!leave` — disconnect from voice\n"
        "`!voicePrompt` — re-enable the VOICE_MODE_INJECTION_PROMPT directive for voice turns in this channel (default)\n"
        "`!noVoicePrompt` — disable the VOICE_MODE_INJECTION_PROMPT directive for voice turns in this channel\n",

        # Group 5: Scheduled Tasks
        "────────────────────\n"
        "**Scheduled Tasks**\n"
        "`!tasks` — list all scheduled tasks (id, type, next fire time, prompt, channel)\n"
        "`!task <id>` — show full details for a single scheduled task\n"
        "`!removeTask <id>` — remove a scheduled task by id\n"
        "`!enableTask <id>` — re-enable a disabled task\n"
        "`!disableTask <id>` — disable a task without removing it\n"
        "\n*Tip: to create or edit a task, just ask your companion directly — e.g. \"remind the group every Monday at 9am to review the week\" or \"schedule a one-time check-in for July 20 at 2:30pm\".*",

        # Group 5b: Alcove Aware (input streams)
        "────────────────────\n"
        "**Alcove Aware**\n"
        "`!inputs` — enable input stream processing for this channel (default)\n"
        "`!noInputs` — exclude this channel from input stream processing entirely\n"
        "`!defaultInputChannel` — set this channel as the target for input stream events tagged `<default>`\n"
        "`!noDefaultInputChannel` — clear the default input channel (`<default>`-tagged events wait in place)\n"
        "────────────────────\n"
        "**Haptics**\n"
        "`!haptics` — enable the `<haptic>` tool (Intiface/Buttplug devices) for this channel\n"
        "`!noHaptics` — disable the `<haptic>` tool for this channel and stop all devices\n"
        "`!haptics status` — show this channel's haptics state plus server and device status\n"
        "`!haptics scan` — scan for devices paired in Intiface Central and report what was found\n"
        "`!haptics stop` — panic stop: immediately stop all connected devices",

        # Group 6: Other
        "────────────────────\n"
        "**Other**\n"
        "`!channel` — show this channel's id string\n"
        "`!defaultChannel` — set this channel as default for companion-initiated actions\n"
        "`!noDefaultChannel` — clear the default channel for companion-initiated actions\n"
        "`!channelRename <old> <new>` — rename a channel in the database (migrate history after a Discord rename)\n"
        "`!switch [default | companionName]` — set the active companion for this channel, or show current\n"
#        "`!amIAuthorized` — tells you whether you are the authorized user (open to everyone)\n"
#        "`!reply` — (social mode only) reply to the last message above this command\n"
        "\n`!credits` — show remaining credits on your LLM provider and voice provider\n"
        "`!diag` — run diagnostics (API connectivity, model validation, system tools)\n"
        "`!channelSettings` — show this channel's active modes (!knowledge/!noknowledge, etc.) and per-channel overrides\n"
        "`!restart` — restart the bot process (re-runs pre-flight, preserves parent PID on macOS/Linux)\n"
        "`!help` — this list",
    ]
    for i, section in enumerate(help_sections):
        if i > 0:
            await asyncio.sleep(0.5)
        await message.channel.send(section)
    return True


_setting_toggles = {
    "!knowledge": ("memory_enabled", "1",
        "*Knowledge enabled for `{channel_name}` — all knowledge files will be loaded into context.*"),
    "!memory": ("memory_enabled", "1",
        "*Knowledge enabled for `{channel_name}` — all knowledge files will be loaded into context.*"),
    "!noknowledge": ("memory_enabled", "0",
        "*Knowledge disabled for `{channel_name}` — only the system prompt and session history will be loaded into context.*"),
    "!nomemory": ("memory_enabled", "0",
        "*Knowledge disabled for `{channel_name}` — only the system prompt and session history will be loaded into context.*"),
    "!anchors": ("anchors_enabled", "1",
        "*Anchored memories enabled for `{channel_name}`.*"),
    "!noanchors": ("anchors_enabled", "0",
        "*Anchored memories disabled for `{channel_name}` — existing anchors will not be loaded into context.*"),
    "!search": ("search_references_enabled", "1",
        "*Search references enabled for `{channel_name}`.*"),
    "!nosearch": ("search_references_enabled", "0",
        "*Search references disabled for `{channel_name}`.*"),
    "!inputs": ("inputs_enabled", "1",
        "*Input stream processing enabled for `{channel_name}`.*"),
}


async def handle_command(message, content, ctx, client):
    """Dispatch one command, returning False for content that should reach the LLM."""
    parts = content.split(maxsplit=1)
    if not parts:
        return False
    name = parts[0].lower()
    if len(parts) == 1 and name in _setting_toggles:
        setting, value, notice = _setting_toggles[name]
        set_channel_setting(ctx.db, ctx.channel_name, setting, value)
        await message.channel.send(notice.format(channel_name=ctx.channel_name))
        return True
    if name in _commands:
        handler, takes_args = _commands[name]
        if takes_args or len(parts) == 1:
            return await handler(message, content, ctx, client)
    macro = _MACRO_RE.match(content.strip())
    if macro:
        return await _cmd_macro(message, content, ctx, client, macro)

    if len(content) < 60 and len(content) >= 2 and content[1].isalnum():
        command_word = content.split(maxsplit=1)[0]
        await message.channel.send(
            f"*Sorry, `{command_word}` is not a recognized command.*"
        )
        return True

    return False
