# ============================================
# Alcove — context.py
# Channel context resolution and message gating
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import asyncio
import random
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import discord

import config
from . import provider
from . import state
from .database import (
    get_db, get_channel_companion, get_channel_setting,
    set_channel_setting, get_global_var,
    is_social_mode, get_social_mode_focus, is_auto_mode, get_auto_mode_delay,
)
from .utils import build_channel_key, build_dm_key, parse_channel_key, strip_leading_bot_mention


@dataclass
class GateResult:
    allowed: bool
    save_context: bool = False
    # True iff the message was directly addressed to this bot via an explicit
    # mention or a reply to one of the bot's prior messages. Computed only
    # inside the social-mode / DIRECT_REPLIES_ONLY gate block; stays False
    # otherwise. Threading this out lets main.py inject an `@[you]` marker
    # into the user turn text sent to the LLM (and saved to DB history) so
    # the model can tell it was addressed even when the leading <@BOT_ID>
    # mention token has been stripped from content (see strip_leading_bot_mention).
    addressed_to_bot: bool = False
    # True iff a social-mode message that was NOT a mention/reply to us was let
    # through because we are the lone counterpart of the sender (nobody else
    # has spoken in the channel for the quiet window). addressed_to_bot is also
    # set in that case so the model gets the `@[you]` marker.
    auto_reply: bool = False
    # True iff the message got through the random interjection roll instead of
    # being addressed to us. main.py marks these `@[interject]` so the model
    # knows it was handed an optional floor, not a direct request.
    interjected: bool = False


_PLAIN_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)


async def _is_lone_counterpart_turn(message, client, ref_author_id, ref_unknown, quiet_minutes):
    """True when `message` should be auto-answered in a social-mode channel.

    The sender must be a human, the message must not be aimed at anyone else
    (other mentions, @everyone, or a reply to someone other than the sender
    themselves), and no account other than this bot and the sender may have
    posted in the channel within the last `quiet_minutes`. Any third-party
    message (human, bot or webhook) therefore restarts the quiet period.
    Fails closed: a failed history lookup means no auto-reply.
    """
    if message.author.bot or message.webhook_id is not None:
        return False
    if message.type not in _PLAIN_MESSAGE_TYPES:
        return False
    if message.guild is None:
        return True
    if message.mentions or message.role_mentions or message.mention_everyone:
        return False
    if message.reference is not None:
        if ref_unknown or ref_author_id != message.author.id:
            return False

    cutoff = message.created_at - timedelta(minutes=quiet_minutes)
    allowed_ids = {client.user.id, message.author.id}
    try:
        async for prev in message.channel.history(limit=100, before=message):
            if prev.created_at < cutoff:
                break
            if prev.type not in _PLAIN_MESSAGE_TYPES:
                continue
            if prev.author.id not in allowed_ids:
                return False
    except Exception as e:
        print(f"⚠️ auto-reply history lookup failed in {message.channel}: {e}")
        return False
    return True


async def _resolve_settings(db, channel_name, memory_enabled, search_references_mode, auto_context=True):
    channel_memory_setting = get_channel_setting(
        db, channel_name, "memory_enabled",
        "1" if memory_enabled else "0"
    )
    channel_memory_enabled = channel_memory_setting == "1"
    effective_memory = channel_memory_enabled and not channel_name.endswith("-lo")

    channel_search_setting = get_channel_setting(
        db, channel_name, "search_references_enabled",
        "1" if config.SEARCH_REFERENCES_ENABLED else "0"
    )
    channel_search_enabled = channel_search_setting == "1"

    channel_anchors_setting = get_channel_setting(
        db, channel_name, "anchors_enabled", "1"
    )
    effective_anchors = channel_anchors_setting == "1"

    current_text_model = get_channel_setting(db, channel_name, "text_model", config.CURRENT_TEXT_MODEL)
    current_voice_model = get_channel_setting(db, channel_name, "voice_text_model", config.VOICE_CURRENT_TEXT_MODEL)
    if not current_voice_model:
        current_voice_model = current_text_model
    current_image_model = get_channel_setting(db, channel_name, "image_model", config.CURRENT_IMAGE_MODEL)
    current_video_model = get_channel_setting(db, channel_name, "video_model", config.CURRENT_VIDEO_MODEL)
    current_voice_id = get_channel_setting(
        db, channel_name, "elevenlabs_voice_id", config.VOICE_ID
    )
    current_tts_model = get_channel_setting(
        db, channel_name, "voice_tts_model", config.VOICE_TTS_MODEL
    )
    current_text_provider_lock = get_channel_setting(db, channel_name, "text_provider_lock")
    current_voice_text_provider_lock = get_channel_setting(db, channel_name, "voice_text_provider_lock")
    current_image_provider_lock = get_channel_setting(db, channel_name, "image_provider_lock")
    current_video_provider_lock = get_channel_setting(db, channel_name, "video_provider_lock")
    current_context_limit = await _resolve_context_limit(db, channel_name, current_text_model, auto_context)
    # The text and voice models share one session history, and the payload is
    # trimmed to ONE limit before it is known which of them will answer. When
    # a separate voice model is configured, cap the shared limit at the
    # smaller of the two so a voice turn can never be sent a payload sized for
    # the (possibly larger) text model's window.
    if config.AUTO_CONTEXT_ADJUST and current_voice_model != current_text_model:
        _voice_limit = await _lookup_other_model_limit(
            current_voice_model, allow_network=auto_context)
        if _voice_limit and _voice_limit < current_context_limit:
            current_context_limit = _voice_limit
    current_reasoning_effort = get_channel_setting(db, channel_name, "reasoning_effort", config.REASONING_LEVEL)
    _raw_temperature = get_channel_setting(db, channel_name, "temperature")
    current_temperature = float(_raw_temperature) if _raw_temperature is not None else config.TEMPERATURE
    _raw_top_k = get_channel_setting(db, channel_name, "top_k")
    current_top_k = int(_raw_top_k) if _raw_top_k is not None else getattr(config, "TOP_K", 0)

    channel_debug_setting = get_channel_setting(
        db, channel_name, "debug_enabled", "0"
    )
    debug_enabled = channel_debug_setting == "1"

    social_mode = is_social_mode(channel_name)
    # Auto mode only means anything in social mode.
    auto_mode = social_mode and is_auto_mode(channel_name)

    return {
        "effective_memory": effective_memory,
        "effective_anchors": effective_anchors,
        "channel_search_enabled": channel_search_enabled,
        "current_text_model": current_text_model,
        "current_voice_model": current_voice_model,
        "current_image_model": current_image_model,
        "current_video_model": current_video_model,
        "current_voice_id": current_voice_id,
        "current_tts_model": current_tts_model,
        "current_text_provider_lock": current_text_provider_lock,
        "current_voice_text_provider_lock": current_voice_text_provider_lock,
        "current_image_provider_lock": current_image_provider_lock,
        "current_video_provider_lock": current_video_provider_lock,
        "current_context_limit": current_context_limit,
        "current_reasoning_effort": current_reasoning_effort,
        "current_temperature": current_temperature,
        "current_top_k": current_top_k,
        "social_mode": social_mode,
        "auto_mode": auto_mode,
        "debug_enabled": debug_enabled,
    }


def context_limit_for_model_max(model_ctx):
    """Effective context limit for a model's advertised maximum context
    window: model max minus a dynamic buffer (≈7% of the max, floored at
    10k tokens) reserved for the response plus estimator drift.

    Single source of truth for the formula — used by auto-adjust seeding in
    _resolve_context_limit AND by context-overflow self-heal
    (prompt.attempt_context_recovery) so the two paths can never drift.
    """
    _reserve = max(10000, int(model_ctx * 0.07))
    return model_ctx - _reserve


# In-process cache of per-model effective context limits for models that are
# NOT the channel's text model (e.g. a separate voice model). The channel's
# persisted context_token_limit row is fingerprinted to the TEXT model, so a
# voice model's limit must never be written there — it lives here instead.
# model -> (effective_limit, epoch_seconds). Bounded by the number of distinct
# models a user configures.
_other_model_limits = {}
_OTHER_MODEL_LIMIT_TTL_SECONDS = 24 * 3600


def note_model_limit(model, limit):
    """Record a (lowered) effective limit for a non-text model, e.g. after a
    context-overflow self-heal on the voice model."""
    if model and limit and limit > 0:
        _other_model_limits[model] = (int(limit), time.time())


async def _lookup_other_model_limit(model, allow_network=True):
    """Effective context limit for `model`, or None when unknown.

    Uses the in-process cache; falls back to a provider lookup only when
    allow_network is True (idle / voice-timer paths pass False and simply skip
    the cap when nothing is cached yet).
    """
    hit = _other_model_limits.get(model)
    if hit and (time.time() - hit[1]) < _OTHER_MODEL_LIMIT_TTL_SECONDS:
        return hit[0]
    if not allow_network:
        return None
    try:
        model_ctx = await provider.get_model_context_length(model)
    except Exception as e:
        print(f"⚠️ Auto-context lookup failed for model {model}: {e}")
        return None
    if model_ctx and model_ctx > 10000:
        limit = context_limit_for_model_max(model_ctx)
        _other_model_limits[model] = (limit, time.time())
        return limit
    return None


async def _resolve_context_limit(db, channel_name, text_model, auto_context=True):
    _max = config.MAX_CONTEXT_TOKENS

    # Engine globals live in main to avoid bloating config.py. Lazy-imported
    # here (inside the function) to avoid the main <-> context circular import
    # at module load time — same pattern vectors.py uses for the embedding
    # model name.
    try:
        from . import main as _main
        _ttl_seconds = getattr(_main, "CONTEXT_LIMIT_REFRESH_TTL_SECONDS", 7 * 24 * 3600)
    except Exception:
        _ttl_seconds = 7 * 24 * 3600

    # Feature disabled entirely → MAX wins, ignore any persisted auto-cache row.
    if not config.AUTO_CONTEXT_ADJUST:
        return _max

    # Feature enabled. A persisted row from a prior successful lookup may
    # still be valid. Validate it against TWO gates before trusting it:
    #   1. Model fingerprint — the stored limit was computed for THIS model.
    #      A mismatch (config default change, companion switch, re-enable
    #      after a feature toggle) invalidates the row so it self-heals.
    #   2. TTL — even with a matching model, force a fresh provider lookup
    #      after CONTEXT_LIMIT_REFRESH_TTL_SECONDS to catch provider-side
    #      context-window changes (deprecation, vendor downgrade, etc.).
    _raw_context_limit = get_channel_setting(db, channel_name, "context_token_limit")
    _raw_context_model = get_channel_setting(db, channel_name, "context_token_model")
    _raw_refreshed_at = get_channel_setting(db, channel_name, "context_limit_refreshed_at")

    if _raw_context_limit is not None and _raw_context_model == text_model:
        try:
            _limit = int(_raw_context_limit)
        except (TypeError, ValueError):
            _limit = None
        if _limit is not None:
            # Fingerprint matches. Check TTL.
            _refreshed_ok = True
            if _raw_refreshed_at is not None:
                try:
                    _age = int(time.time()) - int(_raw_refreshed_at)
                    if _age > _ttl_seconds:
                        _refreshed_ok = False
                        print(f"📐 [{channel_name}] context_token_limit stale (TTL "
                              f"exceeded: {_age}s > {_ttl_seconds}s), re-seeding")
                except (TypeError, ValueError):
                    pass  # unparseable timestamp → trust the row
            if _refreshed_ok:
                return _limit
            # else: fall through to re-seed + lookup
        # else: unparseable limit → fall through
    elif _raw_context_limit is not None and _raw_context_model != text_model:
        print(f"📐 [{channel_name}] context_token_limit stale (model changed "
              f"'{_raw_context_model}' → '{text_model}'), re-seeding")

    # No usable persisted row, OR fingerprint mismatch, OR TTL expired.
    # Callers that opt out of network lookups (idle / voice timer paths)
    # fall back to MAX_CONTEXT_TOKENS — the same value the interactive path
    # (auto_context=True) uses when a provider lookup fails. This keeps the
    # two paths consistent: both trust the operator-configured global when
    # the true per-model limit is unknown. If MAX exceeds the model's actual
    # context window, the downstream API will return a 400 and the error-
    # surfacing layer (idle/llm_loop/provider) will log + notify Discord.
    if not auto_context:
        print(f"⚠️ [{channel_name}] auto_context=False with no usable persisted limit — "
              f"using MAX_CONTEXT_TOKENS ({_max:,}); will error if MAX exceeds "
              f"model {text_model} true context window")
        return _max

    # Caller allows a lookup — seed from the fallback and refine from the
    # provider if it reports a context length.
    current_context_limit = _max
    try:
        _model_ctx = await provider.get_model_context_length(text_model)
        if _model_ctx and _model_ctx > 10000:
            current_context_limit = context_limit_for_model_max(_model_ctx)
            set_channel_setting(db, channel_name, "context_token_limit", str(current_context_limit))
            set_channel_setting(db, channel_name, "context_token_model", text_model)
            set_channel_setting(db, channel_name, "context_limit_refreshed_at", str(int(time.time())))
            _applied_reserve = _model_ctx - current_context_limit
            print(f"📐 [{channel_name}] Auto-set context limit to {current_context_limit:,} "
                  f"(model {text_model} max {_model_ctx:,} − {_applied_reserve:,} buffer)")
    except Exception as _e:
        print(f"⚠️ [{channel_name}] Auto-context lookup failed: {_e}")
    return current_context_limit


@dataclass
class ChannelContext:
    channel_name: str
    guild_name: str
    db: Any
    active_companion: str
    effective_memory: bool
    effective_anchors: bool
    channel_search_enabled: bool
    current_text_model: str
    current_voice_model: str
    current_image_model: str
    current_video_model: str
    current_voice_id: str
    current_tts_model: str
    current_context_limit: int
    current_reasoning_effort: str
    current_temperature: float
    current_top_k: int
    current_text_provider_lock: str = None
    current_voice_text_provider_lock: str = None
    current_image_provider_lock: str = None
    current_video_provider_lock: str = None
    is_dm: bool = False
    social_mode: bool = False
    auto_mode: bool = False
    debug_enabled: bool = False


async def resolve_channel_context(message, auth_user, memory_enabled, search_references_mode):
    _auth_user = auth_user.lower()
    if message.guild is None:
        if not _auth_user or message.author.name.lower() != _auth_user:
            return None
        guild_name = "dm"
        channel_name = build_dm_key(message.author.name)
    else:
        guild_name = message.guild.name.lower()
        channel_name = build_channel_key(guild_name, str(message.channel))

    active_companion = get_channel_companion(channel_name)
    db = get_db(active_companion)

    settings = await _resolve_settings(db, channel_name, memory_enabled, search_references_mode)

    return ChannelContext(
        channel_name=channel_name,
        guild_name=guild_name,
        db=db,
        active_companion=active_companion,
        is_dm=(message.guild is None),
        **settings,
    )


async def resolve_channel_context_by_key(channel_key, memory_enabled, search_references_mode, companion_name=None):
    if companion_name is None:
        companion_name = get_channel_companion(channel_key)
    db = get_db(companion_name)
    guild_name, _ = parse_channel_key(channel_key)
    is_dm = (guild_name == "dm")

    settings = await _resolve_settings(db, channel_key, memory_enabled, search_references_mode, auto_context=False)

    return ChannelContext(
        channel_name=channel_key,
        guild_name=guild_name or "",
        db=db,
        active_companion=companion_name,
        is_dm=is_dm,
        **settings,
    )


def auto_reroll_delay(channel_name):
    """Seconds until the next auto-mode re-roll: 60 by default (55-65), or the
    channel's `!autoMode delay:n` value +/- AUTO_DELAY_JITTER (never below
    AUTO_DELAY_FLOOR)."""
    custom = get_auto_mode_delay(channel_name)
    if custom is None:
        lo, hi = state.AUTO_DEFAULT_DELAY
    else:
        lo = max(state.AUTO_DELAY_FLOOR, custom - state.AUTO_DELAY_JITTER)
        hi = max(lo, custom + state.AUTO_DELAY_JITTER)
    return random.uniform(lo, hi)


def bot_reply_wait(ctx, chain_count):
    """Seconds to wait before answering a bot: the growing backoff
    (state.bot_reply_delay), but in auto mode never longer than the channel's
    auto-mode delay (55-65s by default, or `!autoMode delay:n` +/- 5)."""
    wait = state.bot_reply_delay(chain_count)
    if getattr(ctx, "auto_mode", False) and ctx.social_mode:
        wait = min(wait, auto_reroll_delay(ctx.channel_name))
    return wait


def arm_auto_reroll(ctx, message):
    """Schedule a re-roll for a message (human or bot) that is not being answered now.

    No-op unless the channel is in auto mode and not suspended by !stop. The
    re-roll itself answers whatever the channel's latest message is, as long
    as it was not written by us.
    """
    if not (getattr(ctx, "auto_mode", False) and ctx.social_mode):
        return
    if ctx.channel_name in state._auto_suspended:
        return
    _guild = getattr(ctx, "guild_name", None)
    if _guild:
        _focus = get_social_mode_focus(_guild)
        if _focus and _focus != ctx.channel_name:
            return  # a silenced channel in a focused guild is never answered
    state._auto_pending[ctx.channel_name] = {
        "message": message,
        "next_at": time.time() + auto_reroll_delay(ctx.channel_name),
    }


async def check_gating(message, ctx, client, auth_user,
                        interjected_replies=False,
                        interjected_replies_odds=10,
                        auto_reply_quiet_minutes=None):
    _auth_user = (auth_user or "").strip().lower()
    # Strip a leading @mention of this bot so that mention-prefixed
    # commands (e.g. "@lani !help") are treated like bare "!help" for
    # gating and authorization purposes. message.mentions is still
    # populated by Discord, so social-mode mention detection is unaffected.
    content = strip_leading_bot_mention(message.content.strip(), client.user.id)
    cmd = content.lower()

    _default_db = get_db("default")
    only_chat_channel = get_global_var(_default_db, "only_chat_channel")
    if only_chat_channel and only_chat_channel != ctx.channel_name:
        if not cmd.startswith("!onlychathere"):
            return GateResult(allowed=False)

    # Default-deny: when an authorized user is configured, a guild channel
    # that is not in social mode answers ONLY that user (every message, no
    # mention needed). Everyone else — humans and other bots — is ignored and
    # not saved. With AUTHORIZED_HUMAN_DISCORD_USERNAME blank this block is
    # skipped entirely and the bot answers everyone, as it always did.
    # !amIAuthorized stays open so anyone can ask whether they are authorized.
    if (_auth_user and message.guild is not None and not ctx.social_mode
            and message.author.name.lower() != _auth_user
            and cmd.split(maxsplit=1)[:1] != ["!amiauthorized"]):
        return GateResult(allowed=False)

    # Social-mode focus: when a channel on a guild is set as the social-mode
    # focus, all other channels on that guild are silenced — not answered and
    # not saved (they would only eat history space). The focus channel
    # keeps its normal social_mode behavior (mentions/replies, interjections, and lone-counterpart auto-replies). The owner
    # may still issue !socialmode/!nosocialmode from any channel on the guild
    # to manage state.
    if message.guild is not None and ctx.guild_name:
        _focus = get_social_mode_focus(ctx.guild_name)
        if _focus and _focus != ctx.channel_name:
            if cmd not in ("!socialmode", "!nosocialmode"):
                return GateResult(allowed=False)

    # A human message re-engages the bot: reset the bot-to-bot chain counter
    # and stamp the time so a bot-to-bot reply that is still sleeping through
    # its backoff delay can tell it went stale. This runs BEFORE the address
    # check, so any human message counts — not only those addressed to us.
    if not message.author.bot:
        state.bot_chain_reset(ctx.channel_name)
        state._last_human_msg_ts_by_channel[ctx.channel_name] = time.time()
        # !stop is lifted by the next real prompt (not a command) from the
        # authorized user — or from any human if no authorized user is set.
        if (ctx.channel_name in state._auto_suspended and not content.startswith("!")
                and (not _auth_user or message.author.name.lower() == _auth_user)):
            state._auto_suspended.discard(ctx.channel_name)
            print(f"▶️ [{ctx.channel_name}] Auto mode / replies resumed by {message.author.display_name}")

    _auto = bool(getattr(ctx, "auto_mode", False) and ctx.social_mode)
    _forced = message.id in state._auto_forced

    # !stop: no replies to other bots (and no auto-mode re-rolls) until the
    # next human prompt. The message is still kept as context.
    if (ctx.social_mode and message.author.bot and not cmd.startswith("!")
            and ctx.channel_name in state._auto_suspended):
        print(f"🛑 [{ctx.channel_name}] Message from {message.author.display_name} not answered — "
              f"stopped by !stop until the next human prompt")
        return GateResult(allowed=False, save_context=True)

    _addressed_to_bot = False
    _auto_reply = False
    _interjected = False
    if (config.DIRECT_REPLIES_ONLY or ctx.social_mode) and not content.startswith("!"):
        is_mentioned = client.user in message.mentions
        is_reply_to_bot = False
        ref = None
        ref_author_id = None
        ref_unknown = False
        if message.reference is not None:
            ref = message.reference.resolved
            if ref is None:
                try:
                    ref = await message.channel.fetch_message(message.reference.message_id)
                except Exception:
                    ref = None
            # A reply to a deleted message resolves to DeletedReferencedMessage,
            # which has no .author — treat the author as unknown, never crash.
            _ref_author = getattr(ref, "author", None)
            if _ref_author is not None:
                ref_author_id = _ref_author.id
            else:
                ref_unknown = True
            is_reply_to_bot = ref_author_id == client.user.id
        if not (is_mentioned or is_reply_to_bot):
            _addresses_other = bool(message.mentions) or (ref is not None)
            if _auto and (message.author.bot or _forced):
                # Auto mode: every bot message is eligible, mentioned or not,
                # and so is any message (human too) that won a re-roll. It is
                # marked like an interjection so the model knows it was
                # handed an optional opening rather than a request; for bots
                # the single flat roll further down decides whether we answer.
                _interjected = True
            else:
                if ctx.social_mode and message.author.bot:
                    # Bots: flat, higher odds, no halving for "addresses someone else".
                    _odds = state.BOT_INTERJECT_ODDS
                else:
                    _odds = interjected_replies_odds * 2 if _addresses_other else interjected_replies_odds
                if (ctx.social_mode and auto_reply_quiet_minutes
                        and await _is_lone_counterpart_turn(
                            message, client, ref_author_id, ref_unknown, auto_reply_quiet_minutes)):
                    _auto_reply = True
                elif interjected_replies and random.randint(1, _odds) == round(_odds / 2):
                    _interjected = True
                else:
                    return GateResult(allowed=False, save_context=True)
        # Reached only when the message was addressed to us, we are the lone
        # counterpart of the sender, or an interjected-reply pass allowed it
        # through. Threading this out so main.py can surface an `@[you]`
        # marker to the LLM in social mode — without it, the leading
        # <@BOT_ID> mention stripped by strip_leading_bot_mention would be
        # invisible to the model, and it would sometimes treat the turn as
        # overheard context (see _SOCIAL_MODE_INDICATOR rule #5) and not
        # respond. Interjected turns get their own marker instead.
        _addressed_to_bot = is_mentioned or is_reply_to_bot or _auto_reply

    if _auth_user and cmd.startswith("!") and message.author.name.lower() != _auth_user:
        # !amIAuthorized is intentionally open to everyone — it only reports
        # whether the caller is the configured authorized user.
        _first_token = cmd.split(maxsplit=1)[0]
        if _first_token != "!amiauthorized":
            return GateResult(allowed=False)

    # Bot-authored traffic limiters. Humans and ! commands are never subject
    # to them (a lively human conversation must not trip a bot-loop guard).
    # After BOT_TO_BOT_MAX_EXCHANGES consecutive bot-to-bot replies (in ANY
    # channel), further bot messages are dropped (context still saved) until
    # a human speaks or the chain has been silent long enough to reset; in
    # social mode the cooldown counter also caps overall bot-triggered volume.
    if message.author.bot and not cmd.startswith("!"):
        _chain = state.bot_chain_count(ctx.channel_name)
        # Auto mode has no exchange cap: it runs until !noAutoMode or !stop.
        if _chain >= state.BOT_TO_BOT_MAX_EXCHANGES and not _auto:
            print(f"🛑 [{ctx.channel_name}] Exchange chain stopped after "
                  f"{_chain} exchanges "
                  f"(author={message.author.display_name}, waiting for human intervention)")
            return GateResult(allowed=False, save_context=True)

    if ctx.social_mode and message.author.bot and not cmd.startswith("!"):
        # Decreasing odds of answering a bot as the exchange count grows
        # (state.BOT_REPLY_CHANCE_BY_EXCHANGE). A skipped message does not
        # advance the chain count, so the next one rolls at the same odds.
        if _auto:
            # Flat chance instead of the decreasing exchange schedule. A
            # re-rolled message already won its roll in the tick task.
            _chance = 1.0 if _forced else state.AUTO_REROLL_CHANCE
        else:
            _chance = state.bot_reply_chance(state.bot_chain_count(ctx.channel_name))
        if _chance < 1.0 and random.random() >= _chance:
            print(f"🎲 [{ctx.channel_name}] Reply skipped{' (auto mode)' if _auto else ''} — {_chance:.4g} chance at exchange "
                  f"#{state.bot_chain_count(ctx.channel_name) + 1} "
                  f"(author={message.author.display_name})")
            return GateResult(allowed=False, save_context=True)

        if state._bot_cooldown_by_channel[ctx.channel_name] > state.SOCIAL_MODE_COOLDOWN_MAX:
            print(f"🧊 [{ctx.channel_name}] Message dropped — social-mode cooldown "
                  f"(counter={state._bot_cooldown_by_channel[ctx.channel_name]}, "
                  f"author={message.author.display_name})")
            return GateResult(allowed=False, save_context=True)

    return GateResult(allowed=True, addressed_to_bot=_addressed_to_bot,
                      auto_reply=_auto_reply, interjected=_interjected)


# ── Multi-part (chunked) bot message coalescing ────────────────────────────

def forget_bot_message_if_other_author(channel_name, author_id):
    """Any message from a different author breaks a continuation chain."""
    rec = state._last_bot_msg_by_channel.get(channel_name)
    if rec is not None and rec["author_id"] != author_id:
        state._last_bot_msg_by_channel.pop(channel_name, None)


def track_bot_message(message, channel_name, gate):
    """Classify a social-mode bot/webhook message after gating.

    Returns:
      "absorbed" — continuation of a reply that is being answered; the part was
                   queued on its root, which merges it into one turn. The
                   caller must stop processing this message (save nothing).
      "context"  — continuation of a message that was only saved as context
                   (or whose root already started replying); the caller should
                   save it as plain context and stop.
      None       — an ordinary message; carry on with the gate's decision.
    """
    if not (gate.allowed or gate.save_context):
        state._last_bot_msg_by_channel.pop(channel_name, None)
        return None

    ts = message.created_at.timestamp()
    length = len(message.content or "")
    rec = state._last_bot_msg_by_channel.get(channel_name)
    is_cont = (
        rec is not None
        and rec["author_id"] == message.author.id
        and rec["root_id"] != message.id  # a re-dispatched message is not its own continuation
        and 0 <= ts - rec["ts"] <= state.CONTINUATION_MAX_GAP_SECONDS
        and rec["length"] >= state.CONTINUATION_MIN_PREV_CHARS
    )
    if is_cont:
        state._last_bot_msg_by_channel[channel_name] = {**rec, "ts": ts, "length": length}
        entry = state._continuations_by_root.get(rec["root_id"])
        if rec["fate"] == "processed" and entry is not None and not entry["closed"]:
            entry["parts"].append(message)
            entry["last_ts"] = time.monotonic()
            return "absorbed"
        return "context"

    fate = "processed" if gate.allowed else "context"
    state._last_bot_msg_by_channel[channel_name] = {
        "author_id": message.author.id, "root_id": message.id,
        "ts": ts, "length": length, "fate": fate,
    }
    if fate == "processed":
        state._continuations_by_root[message.id] = {
            "parts": [], "closed": False, "last_ts": time.monotonic(),
        }
    return None


async def collect_continuations(root_id):
    """Wait for a still-arriving multi-part message to settle, then close the
    root's queue and return the absorbed parts (oldest first).

    Called by the root's handler after its backoff delay. Parts that arrive
    later find the queue closed and are saved as plain context instead.
    """
    entry = state._continuations_by_root.get(root_id)
    if entry is None:
        return []
    waited = 0.0
    while waited < state.CONTINUATION_SETTLE_MAX_EXTRA_SECONDS:
        idle = time.monotonic() - entry["last_ts"]
        if idle >= state.CONTINUATION_SETTLE_SECONDS:
            break
        pause = state.CONTINUATION_SETTLE_SECONDS - idle
        await asyncio.sleep(pause)
        waited += pause
    entry["closed"] = True
    state._continuations_by_root.pop(root_id, None)
    return list(entry["parts"])


async def wait_for_others_to_stop_typing(channel_id, channel_name, yield_before=None, typing_ctl=None):
    """Hold until nobody else has been typing in the channel for a few polls.

    Counts humans and other bots (see state._is_other_typing for how two bots
    avoid waiting on each other). Returns True once quiet (immediately if
    nobody is typing), or False if someone was still typing when
    SOCIAL_TYPING_MAX_WAIT_SECONDS ran out.

    typing_ctl: our own utils.PausableTyping, if its indicator is on. It is
    switched off while we hold (we are not composing, and others shouldn't
    wait for us), back on afterwards, and its started_at replaces
    yield_before for the yield-to-earlier-bots rule.
    """
    deadline = time.monotonic() + state.SOCIAL_TYPING_MAX_WAIT_SECONDS
    seen_typing = False
    quiet_polls = 0
    while True:
        _yield = typing_ctl.started_at if typing_ctl is not None else yield_before
        if state._is_other_typing(channel_id, time.time(), _yield):
            if not seen_typing:
                print(f"⌨️ [{channel_name}] Someone is typing — holding my reply")
                if typing_ctl is not None:
                    await typing_ctl.pause()
            seen_typing = True
            quiet_polls = 0
        elif not seen_typing:
            return True
        else:
            quiet_polls += 1
            if quiet_polls >= state.SOCIAL_TYPING_QUIET_POLLS:
                if typing_ctl is not None:
                    await typing_ctl.resume()
                return True
        if time.monotonic() >= deadline:
            if seen_typing and typing_ctl is not None:
                await typing_ctl.resume()
            return False
        await asyncio.sleep(state.SOCIAL_TYPING_POLL_SECONDS)
