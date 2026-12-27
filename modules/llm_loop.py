# ============================================
# Alcove — llm_loop.py
# LLM response loop with tool-round handling
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

from dataclasses import dataclass, field

import config
from . import state
from .attachments import resolve_reference_media
from .tool_rounds import ToolRounds
from . import idle
from .directives import process_response
from .llm_prompt_builder import (
    _is_context_overflow_error,
    _context_overflow_user_message,
    attempt_context_recovery,
    get_ai_response, get_image_response, get_video_response,
)
from .database import get_channel_setting
from .utils import send_spoilered_code_blocks, safe_send, safe_send_chunked, reply_kwargs, estimate_tokens, msg_tokens


@dataclass
class LLMLoopResult:
    display_text: str = ""
    response_text: str = ""
    voice_text_parts: list = field(default_factory=list)
    pending_saves: list = field(default_factory=list)
    is_voice_message: bool = False
    had_journal_write: bool = False
    tts_text: str | None = None
    tts_voice_id: str | None = None
    dropped_reason: str | None = None


async def run_llm_loop(full_messages, ctx, message, is_voice_message,
                        reference_image_msgs_by_channel,
                        consecutive_reacts_by_channel,
                        client, history_end_idx=0,
                        reference_video_msgs_by_channel=None, reply_ref=None,
                        presend_check=None):
    result = LLMLoopResult(is_voice_message=is_voice_message)

    response_model = ctx.current_voice_model if is_voice_message else ctx.current_text_model
    response_provider_lock = ctx.current_voice_text_provider_lock if is_voice_message else ctx.current_text_provider_lock

    thinking_msg = None
    if ctx.current_reasoning_effort and ctx.current_reasoning_effort.lower() != "off":
        try:
            thinking_msg = await safe_send(message.channel,
                f"🧠 *thinking ({ctx.current_reasoning_effort} effort)…*"
            )
        except Exception:
            thinking_msg = None

    response_text, thinking_text = await get_ai_response(
        full_messages, model=response_model,
        reasoning_effort=ctx.current_reasoning_effort,
        temperature=ctx.current_temperature, top_k=ctx.current_top_k,
        channel_key=ctx.channel_name,
        provider_lock=response_provider_lock,
        debug_enabled=ctx.debug_enabled,
    )

    if _is_context_overflow_error(response_text):
        print(f"🚫 [{ctx.channel_name}] Context window exceeded: {response_text[:200]}")
        # Self-heal: parse the endpoint's true limit + requested token count
        # from the error, snap channel calibration to the observed truth,
        # correct the channel limit downward if the endpoint proves it
        # smaller than configured, and re-trim the payload — then retry
        # exactly once.
        recovered, history_end_idx = attempt_context_recovery(
            full_messages, history_end_idx, ctx, response_text,
            model=response_model,
        )
        if recovered:
            print(f"🔁 [{ctx.channel_name}] Retrying once after context-overflow "
                  f"self-heal…")
            response_text, thinking_text = await get_ai_response(
                full_messages, model=response_model,
                reasoning_effort=ctx.current_reasoning_effort,
                temperature=ctx.current_temperature, top_k=ctx.current_top_k,
                channel_key=ctx.channel_name,
                provider_lock=response_provider_lock,
                debug_enabled=ctx.debug_enabled,
            )
        if _is_context_overflow_error(response_text):
            print(f"🚫 [{ctx.channel_name}] Context window still exceeded after "
                  f"self-heal: {response_text[:200]}")
            try:
                await safe_send_chunked(message.channel, _context_overflow_user_message())
            except Exception:
                pass
            result.response_text = response_text
            return result

    state.LAST_INTERACTION_CHANNEL = ctx.channel_name

    # Social mode: last typing check before anything is sent. presend_check is
    # an async callable returning (action, reason, note):
    #   "send"  - go ahead;
    #   "drop"  - say nothing (the caller keeps the turn as context);
    #   "regen" - the channel moved while we generated, so append `note`
    #             (the new messages) and generate once more, then re-check
    #             (a second "regen" is not honored).
    if presend_check is not None:
        action, reason, note = await presend_check(True)
        if action == "regen" and note is not None:
            print(f"🔁 [{ctx.channel_name}] New messages arrived while composing — regenerating the reply once")
            full_messages.append(note)
            response_text, thinking_text = await get_ai_response(
                full_messages, model=response_model,
                reasoning_effort=ctx.current_reasoning_effort,
                temperature=ctx.current_temperature, top_k=ctx.current_top_k,
                channel_key=ctx.channel_name,
                provider_lock=response_provider_lock,
                debug_enabled=ctx.debug_enabled,
            )
            action, reason, note = await presend_check(False)
        if action == "drop":
            if thinking_msg is not None:
                try:
                    await thinking_msg.delete()
                except Exception:
                    pass
            result.dropped_reason = reason or "held back"
            return result

    if thinking_msg is not None:
        try:
            await thinking_msg.delete()
        except Exception:
            pass

    reasoning_no_display = get_channel_setting(ctx.db, ctx.channel_name, "reasoning_no_display")
    if thinking_text and not reasoning_no_display:
        try:
            effort_label = ctx.current_reasoning_effort or "unknown"
            await send_spoilered_code_blocks(
                message.channel, thinking_text,
                header=f"🧠 thinking ({effort_label} effort):"
            )
        except Exception as e:
            print(f"⚠️ Failed to send thinking content: {e}")

    total_ctx = sum(msg_tokens(m, channel_key=ctx.channel_name) for m in full_messages) + estimate_tokens(response_text, channel_key=ctx.channel_name)
    print(f"📊 [{ctx.channel_name}] Context: ~{total_ctx:,} tokens (budget: {ctx.current_context_limit:,})")

    # Reference-media POINTERS (channel -> (channel_id, message_id)), not
    # payloads: the handlers refetch the pointered message on demand (fresh
    # signed CDN URLs — never a stale/expired copy) only when a
    # <createimage>/<createvideo use="reference"> directive actually fires.
    # A missing/deleted message resolves to [] with one console warning and
    # the generation proceeds without references (never an error).
    _ref_img_ptr = reference_image_msgs_by_channel.get(ctx.channel_name)
    async def channel_image_handler(prompt, reference_images=None):
        refs = reference_images
        if refs is None and _ref_img_ptr is not None:
            refs = await resolve_reference_media(client, _ref_img_ptr, "image")
        return await get_image_response(prompt, model=ctx.current_image_model, reference_images=refs, provider_lock=ctx.current_image_provider_lock)

    _ref_vid_ptr = (reference_video_msgs_by_channel or {}).get(ctx.channel_name)
    async def channel_video_handler(prompt, reference_images=None, reference_videos=None, seconds=None):
        refs_img = reference_images
        if refs_img is None and _ref_img_ptr is not None:
            refs_img = await resolve_reference_media(client, _ref_img_ptr, "image")
        refs_vid = reference_videos
        if refs_vid is None and _ref_vid_ptr is not None:
            refs_vid = await resolve_reference_media(client, _ref_vid_ptr, "video")
        return await get_video_response(prompt, model=ctx.current_video_model,
                                          reference_images=refs_img, reference_videos=refs_vid,
                                          seconds=seconds, provider_lock=ctx.current_video_provider_lock)

    rounds = ToolRounds(full_messages, ctx, response_model, history_end_idx)
    token_budget = rounds.budget()
    ch_reacts = consecutive_reacts_by_channel[ctx.channel_name]

    # Videos delivered this turn (path -> mtime); used to suppress duplicate
    # re-attachments of a video createvideo already posted to the channel.
    delivered_videos = {}

    # TTS transcript parts, in display order. Initialized BEFORE the first
    # process_response call: with inline text flushing, conversational text
    # is posted to the channel during process_response (ahead of each
    # directive) and returned as inline_display_text, appended here per call
    # so voice output still covers it.
    voice_text_parts = []

    display_text, tool_results, had_react, react_was_posted, had_journal_write, inline_display_text = await process_response(
        response_text, message.channel,
        image_handler=channel_image_handler, video_handler=channel_video_handler, token_budget=token_budget,
        db=ctx.db, user_message=message, consecutive_reacts=ch_reacts,
        active_companion=ctx.active_companion, send_func=safe_send,
        channel_name=ctx.channel_name,
        anchor_review_ctx=ctx, delivered_videos=delivered_videos,
        client=client, reply_ref=reply_ref,
    )
    if inline_display_text:
        voice_text_parts.append(inline_display_text)
    result.had_journal_write = had_journal_write

    if not had_react:
        consecutive_reacts_by_channel[ctx.channel_name] = 0
    elif react_was_posted:
        consecutive_reacts_by_channel[ctx.channel_name] = ch_reacts + 1
    else:
        consecutive_reacts_by_channel[ctx.channel_name] = max(0, ch_reacts - 1)

    if tool_results and config.MAX_TOOL_ROUNDS > 0 and display_text:
        await safe_send_chunked(message.channel, display_text, **reply_kwargs(reply_ref))
        voice_text_parts.append(display_text)
        display_text = ""

    def record(reply, tool_text):
        result.pending_saves.extend((("assistant", reply, None), ("user", tool_text, "system")))

    async def notify_overflow():
        await safe_send_chunked(message.channel, _context_overflow_user_message())

    async def follow_up(budget, summary):
        reply, _ = await get_ai_response(
            full_messages, model=response_model, reasoning_effort=ctx.current_reasoning_effort,
            temperature=ctx.current_temperature, top_k=ctx.current_top_k,
            channel_key=ctx.channel_name, provider_lock=response_provider_lock,
            debug_enabled=ctx.debug_enabled,
        )
        display, results, _, _, journal_write, inline = await process_response(
            reply, message.channel, image_handler=channel_image_handler,
            video_handler=channel_video_handler, token_budget=budget,
            db=ctx.db, user_message=message, suppress_reacts=True,
            consecutive_reacts=consecutive_reacts_by_channel[ctx.channel_name],
            active_companion=ctx.active_companion, send_func=safe_send,
            channel_name=ctx.channel_name, delivered_videos=delivered_videos,
            anchor_review_ctx=ctx, execute_tools=not summary,
            client=client, reply_ref=reply_ref,
        )
        result.had_journal_write |= journal_write
        if inline:
            voice_text_parts.append(inline)
        if display:
            await safe_send_chunked(message.channel, display, **reply_kwargs(reply_ref))
            voice_text_parts.append(display)
        return reply, results

    response_text = await rounds.run(response_text, tool_results, record=record,
                                     follow_up=follow_up, notify_overflow=notify_overflow)

    if rounds.count > 0:
        full_response_text = "\n\n".join(voice_text_parts)
        display_text = ""
    else:
        # No tool rounds: full_response_text is the displayed text. A reply
        # containing only "quiet" directives (journal/react/etc. — no
        # tool_results) had its text flushed inline during process_response,
        # so display_text is empty and voice_text_parts holds it.
        full_response_text = display_text or "\n\n".join(voice_text_parts)

    result.display_text = display_text
    result.response_text = response_text
    result.voice_text_parts = voice_text_parts

    # Compute TTS text: only for voice messages when voice manager is connected
    from .voice import voice_manager
    result.tts_text = full_response_text if (is_voice_message and voice_manager.is_connected(guild=message.guild)) else None
    result.tts_voice_id = ctx.current_voice_id

    # Record whether this reply was spoken via TTS, so the idle-loop
    # random-thought follow-up can decide whether to also speak itself.
    # Only user-driven replies set this; spontaneous idle/dream/note/random
    # responses intentionally do NOT (per the random-thought feature spec).
    state.LAST_REPLY_WAS_VOICE_BY_CHANNEL[ctx.channel_name] = bool(result.tts_text)

    # Random Thoughts: re-arm the idle timer now that the bot has finished
    # responding to a user-driven message. (Spontaneous idle/dream/note
    # responses intentionally do NOT re-arm, per the feature spec.)
    if getattr(state, "RANDOM_THOUGHTS_ENABLED", False):
        try:
            idle._reset_random_thought_counter(ctx.db)
        except Exception as _e:
            print(f"⚠️ random-thought reset failed: {_e}")

    return result
