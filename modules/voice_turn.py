# Copyright (C) 2026 Robert Shea. See LICENSE.md for distribution terms.
"""Handle a spoken turn; voice_live owns Discord capture and playback."""

import asyncio
import io
import re

import config
import discord

from . import state
from .attachments import build_input_stream_content
from .context import resolve_channel_context_by_key
from .database import get_channel_setting, save_message
from .directives import _parse_groupchat_turns, parse_directives, process_response
from .idle import reset_idle_counters_for_companion, _reset_random_thought_counter
from .input_streams import process_input_stream
from .llm_prompt_builder import (
    PayloadCannotFitError, SystemBlockOversizedError, _context_overflow_user_message,
    _is_context_overflow_error, _is_error_response, attempt_context_recovery,
    build_llm_main_prompt, build_trimmed_history_for_payload, compose_full_messages,
    get_ai_response, get_image_response, get_video_response, retrim_history_for_tool_round,
    apply_reminder_to_user_turn,
)
from .search import inject_search_context
from .tool_rounds import ToolRounds
from .utils import build_voice_mode_tag, local_now, safe_send, safe_send_chunked
from .voice import ElevenLabsError, speech_to_text, text_to_speech
from .voice_utils import TTSTypingIndicator


async def process_live_voice_utterance(wav_bytes, member, channel_name, text_channel, client=None):
    session = state.LIVE_VOICE_SESSION
    if session is None or not session.is_active():
        return

    # Clear any stale playback-barge-in flag. The caller holds
    # session.utterance_lock, so no spoken turn is in flight here and a flag
    # still set belongs to audio this handler doesn't own — e.g. a barge-in
    # over a text-channel reply's TTS (main.py), which nothing else consumes.
    # Left set, it would wrongly abort this turn's tool calls or save a bogus
    # "interrupted" marker at the first _consume_barge_in() checkpoint.
    session._was_interrupted = False

    ctx = await resolve_channel_context_by_key(
        channel_name, state.MEMORY_ENABLED, state.SEARCH_REFERENCES_MODE,
    )
    reset_idle_counters_for_companion(ctx.active_companion, source="live_voice")

    # --- helpers shared across the first call and each tool-chain round ---

    async def _save_interrupted_marker(extra_note=None):
        # Write the "[Your previous response was interrupted...]" system
        # marker to the DB so the next turn's context reflects the barge-in.
        try:
            _now = local_now()
            _ts = (f"{_now.strftime('%I:%M %p').lstrip('0')} "
                   f"{_now.strftime('%A')} {_now.strftime('%B %d, %Y')}")
            _msg = (f"{_ts}: [Your previous response was interrupted during voice "
                    "playback — the user began speaking before you finished. "
                    "The user may not have heard the full response.]")
            if extra_note:
                _msg += f" {extra_note}"
            save_message(ctx.db, channel_name, "system", _msg)
        except Exception as e:
            print(f"⚠️ [livevoice] failed to save interrupted marker: {e}")

    async def _save_followup_interrupted_marker():
        try:
            _now = local_now()
            _ts = (f"{_now.strftime('%I:%M %p').lstrip('0')} "
                   f"{_now.strftime('%A')} {_now.strftime('%B %d, %Y')}")
            save_message(ctx.db, channel_name, "system",
                         f"{_ts}: [You were generating a follow-up response "
                         "after executing tool calls when the user began speaking "
                         "again. Your follow-up may not have been delivered to "
                         "the user. Your prior response was delivered in full; "
                         "the tool results above remain in context.]")
        except Exception as e:
            print(f"⚠️ [livevoice] failed to save followup interrupted marker: {e}")

    def _consume_barge_in():
        # Read-and-clear the playback-barge-in flag set by the sink
        # (voice_live.py). Returns True when the user interrupted the
        # current response's playback — callers halt the tool chain.
        if getattr(session, "_was_interrupted", False):
            session._was_interrupted = False
            return True
        return False

    def _stop_session_playback():
        # Stop ONLY the AudioPlayer (not the listener), mirroring the sink's
        # barge-in stop in voice_live.py. Used when a barge-in cancels an
        # inference that overlapped a still-playing response — the sink only
        # cancels the task, leaving the audio running over the user.
        try:
            player = session.voice_client._player
            if player is not None:
                player.stop()
        except Exception:
            pass

    def _response_display_text(response_text):
        # Parse-only: exactly the text process_response would return as its
        # display_text for this response (send_text_inline=False mode) — all
        # text segments joined with "\n\n", plus malformed <groupchat> bodies
        # (which process_response falls back to plain text). The tool phase
        # below discards process_response's re-parsed display_text, so this
        # must match it or text would be lost.
        parts = []
        has_directives = False
        for seg in parse_directives(response_text):
            if seg["type"] == "text":
                parts.append(seg["content"])
            else:
                has_directives = True
                if seg["type"] == "groupchat" and _parse_groupchat_turns(seg.get("content") or "") is None:
                    parts.append(seg["content"])
        return "\n\n".join(parts), has_directives

    async def _post_and_speak(text):
        # PHASE 1 of a live-voice response: post the text with the 🎙️
        # prefix, generate TTS, post the .mp3, and START playback in the
        # background — playback is NOT awaited here (tool calls run while
        # the audio plays; the task is awaited before the next response
        # speaks). Returns (speak_task, started_event); started_event fires
        # the moment playback actually begins in Discord (on_play_start).
        # Either is None when there is nothing to speak or TTS failed
        # harmlessly.
        if not text:
            return None, None
        try:
            await safe_send_chunked(text_channel, f"🎙️ **{bot_name}**: {text}")
        except Exception as e:
            print(f"⚠️ [livevoice] failed to post text: {e}")
        if not session.is_active():
            return None, None
        # The text reply was just posted above; show a "typing..." indicator
        # in the channel while the TTS audio downloads and converts, turning
        # off the moment playback starts (via _on_play_start below) or on any
        # failure path via the normal context exit.
        async with TTSTypingIndicator(text_channel) as _typing:
            try:
                audio_bytes = await text_to_speech(text, voice_id=ctx.current_voice_id, model=ctx.current_tts_model)
            except ElevenLabsError as e:
                print(f"⚠️ [livevoice] Voice TTS failed: {e.detail or e}")
                try:
                    await text_channel.send(f"*🎙️ Voice unavailable: {e.friendly}.*")
                except Exception:
                    pass
                return None, None
            except Exception as e:
                print(f"⚠️ [livevoice] TTS failed: {e}")
                return None, None
            if not audio_bytes:
                return None, None
            try:
                file = discord.File(io.BytesIO(audio_bytes), filename="response.mp3")
                await text_channel.send(file=file)
            except Exception as e:
                print(f"⚠️ [livevoice] TTS mp3 upload failed: {e}")
            started_event = asyncio.Event()

            def _on_play_start():
                started_event.set()
                _typing.stop()

            speak_task = asyncio.create_task(
                session.play_audio_bytes(audio_bytes, on_play_start=_on_play_start)
            )
            # Give the playback task a chance to run its on_play_start (and
            # so stop the indicator) before this context exits; the task
            # itself keeps playing in the background either way.
            await asyncio.sleep(0)
        return speak_task, started_event

    async def _await_tool_delay(speak_task, started_event):
        # PHASE 1 → PHASE 2 bridge (voice tool delay): wait until the spoken
        # audio has ACTUALLY started playing in Discord, then hold this
        # response's tool calls for VOICE_TOOL_DELAY_SECONDS while the audio
        # keeps playing (playback completion is never awaited here). If the
        # audio never starts (TTS failure, session ended, playback task
        # exited early), tools run immediately.
        if started_event is None:
            return
        started_waiter = asyncio.ensure_future(started_event.wait())
        try:
            if speak_task is None:
                await started_waiter
            else:
                # Wake as soon as the audio starts OR the playback task exits
                # without ever starting (no multi-minute stall on failure).
                await asyncio.wait({started_waiter, speak_task},
                                   return_when=asyncio.FIRST_COMPLETED)
                if not started_event.is_set():
                    print("⚠️ [livevoice] audio never started; executing "
                          "tool calls without delay")
                    return
        finally:
            started_waiter.cancel()
        delay = max(0.0, float(getattr(config, "VOICE_TOOL_DELAY_SECONDS", 2.0)))
        if delay > 0:
            await asyncio.sleep(delay)

    async def _await_playback_done(speak_task):
        # Audio is a serial resource: wait for the previous response's
        # playback to finish (or be stopped by barge-in) before speaking
        # the next one. play_audio_bytes returns rather than raising on
        # failure, but guard anyway so a dead playback task can never
        # abort the turn.
        if speak_task is None:
            return
        try:
            await speak_task
        except Exception as e:
            print(f"⚠️ [livevoice] playback task failed: {e}")

    async def _infer():
        # One cancellable inference call (barge-in cancels the task via
        # session._inference_task) with context-overflow self-heal, matching
        # llm_loop.run_llm_loop: on an overflow error, snap calibration /
        # correct the channel limit / re-trim, then retry exactly once.
        # Returns (response_text, overflow_failed). When overflow_failed is
        # True the user-facing notice has already been posted (text only,
        # nothing spoken) and the caller must abort without saving or
        # speaking response_text. CancelledError propagates untouched so the
        # call sites' existing barge-in handling still runs.

        async def _call():
            task = asyncio.create_task(get_ai_response(
                full_messages,
                model=ctx.current_voice_model,
                reasoning_effort=ctx.current_reasoning_effort,
                temperature=ctx.current_temperature,
                top_k=ctx.current_top_k,
                channel_key=channel_name,
                provider_lock=ctx.current_voice_text_provider_lock,
                debug_enabled=ctx.debug_enabled,
            ))
            session._inference_task = task
            try:
                text, _ = await task
                return text
            finally:
                session._inference_task = None

        response_text = await _call()
        if not _is_context_overflow_error(response_text):
            return response_text, False

        print(f"🚫 [livevoice] Context window exceeded: {response_text[:200]}")
        recovered = False
        try:
            recovered, rounds.history_end_idx = attempt_context_recovery(
                full_messages, rounds.history_end_idx, ctx, response_text,
                model=ctx.current_voice_model,
            )
        except PayloadCannotFitError:
            print("🚫 [livevoice] Context-overflow self-heal: payload cannot fit "
                  "even after re-trim")
        if recovered:
            print("🔁 [livevoice] Retrying once after context-overflow self-heal…")
            response_text = await _call()
        if _is_context_overflow_error(response_text):
            print(f"🚫 [livevoice] Context window still exceeded after "
                  f"self-heal: {response_text[:200]}")
            try:
                await text_channel.send(_context_overflow_user_message())
            except Exception:
                pass
            return response_text, True
        return response_text, False

    # "Typing..." indicator spans STT + LLM inference so it's clear
    # something is happening. Stops on completion, barge-in cancellation,
    # or any early return (STT failure, empty transcript, LLM error).
    async with text_channel.typing():
        # pycord may hand us a bare discord.Object (with only .id) when
        # SSRC→user mapping hasn't resolved yet. Try display_name/name first;
        # if missing, resolve the full Member from the guild by id (cache
        # first, API fallback) so multi-user sessions get real names too.
        member_name = (getattr(member, "display_name", None)
                       or getattr(member, "name", None))
        if not member_name:
            _uid = getattr(member, "id", None)
            if _uid is not None:
                try:
                    resolved = await text_channel.guild.get_or_fetch(
                        discord.Member, _uid, default=None,
                    )
                    member_name = getattr(resolved, "display_name", None)
                except Exception:
                    pass
            if not member_name:
                member_name = f"<user {_uid if _uid is not None else '?'}>"
        # 1. Transcribe.
        try:
            transcript = await speech_to_text(wav_bytes, filename="livevoice.wav")
        except ElevenLabsError as e:
            print(f"⚠️ [livevoice] Voice STT failed: {e.detail or e}")
            try:
                await text_channel.send(f"*🎙️ Transcription unavailable: {e.friendly}.*")
            except Exception:
                pass
            return
        except Exception as e:
            print(f"⚠️ [livevoice] STT failed: {e}")
            return
        transcript = (transcript or "").strip()
        if not transcript:
            return

        print(f"🎙️ [livevoice] {member_name}: {transcript}")

        # INPUT_KEEP_DATA / INPUT_TEMP_DATA: harvest the per-turn input
        # stream (input/<companion>/) once, here — before the transcript
        # saves below, so the keep text's row id sorts under the before_id
        # cutoff used at the history load (landing it in this utterance's
        # payload AND every future load). The temp text is stashed for
        # the ephemeral append later in this handler. Empty strings no-op
        # both chunks. !noInputs channels skip the harvest entirely;
        # eligible events are channel-filtered inside
        # process_input_stream, with the companion's default input
        # channel resolving <default> tags.
        if get_channel_setting(ctx.db, channel_name, "inputs_enabled", "1") != "0":
            _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = await process_input_stream(
                ctx.active_companion, channel_name,
                get_channel_setting(ctx.db, "_global", "default_input_channel"))
        else:
            _input_keep_data, _input_temp_data, _input_keep_images, _input_temp_images = "", "", [], []
        if _input_keep_data:
            save_message(ctx.db, channel_name, "user", _input_keep_data, "system")

        # --- Accumulate-until-activation mode ------------------------------
        # When LIVEVOICE_SEND_PHRASE is set, every utterance is saved to the
        # DB as a normal user turn but inference is suppressed until an
        # utterance contains the phrase (whole-word, case-insensitive). On
        # trigger, the phrase is stripped from the transcript; if a remainder
        # is left it's saved as the trigger turn, otherwise inference runs
        # purely on the accumulated history. When unset, behavior is
        # unchanged (immediate inference after every utterance).
        _send_phrase = state.LIVEVOICE_SEND_PHRASE
        transcript_msg = None
        if _send_phrase:
            _phrase_re = re.compile(r"\b" + re.escape(_send_phrase) + r"\b", re.IGNORECASE)
            if _phrase_re.search(transcript):
                # Trigger phrase detected — strip it and run inference on
                # the accumulated history.
                _stripped = re.sub(r"\s+", " ", _phrase_re.sub("", transcript)).strip()
                print(f"[livevoice] SEND PHRASE triggered (voice) "
                      f"stripped='{_stripped}'")
                # Post the transcript line for what was actually said, plus
                # divider (inference follows).
                try:
                    transcript_msg = await text_channel.send(
                        f"🎙️ **{member_name}**: {transcript}")
                    await text_channel.send("━━━━━━━━━━━━━━━━━━")
                except Exception:
                    pass
                if _stripped:
                    _latest_user_msg_id = save_message(
                        ctx.db, channel_name, "user", _stripped, member_name,
                    )
                    transcript = _stripped
                else:
                    # Bare phrase — don't save a trigger turn; let the
                    # history load pull everything accumulated so far.
                    _latest_user_msg_id = None
                    transcript = ""  # skip the turn-append below
            else:
                # No trigger phrase — accumulate as a normal user turn, no
                # inference. Post the transcript line so the user sees it
                # was captured; skip the divider (no response follows).
                try:
                    transcript_msg = await text_channel.send(
                        f"🎙️ **{member_name}**: {transcript}")
                except Exception:
                    pass
                save_message(ctx.db, channel_name, "user", transcript, member_name)
                return
        else:
            # Normal mode: post transcript + divider, save, proceed to inference.
            # Capture the transcript Message so it can be passed as user_message
            # to process_response — this enables <react> directives to add emoji
            # reactions to the user's transcript line, just like the text path.
            try:
                transcript_msg = await text_channel.send(
                    f"🎙️ **{member_name}**: {transcript}")
                await text_channel.send("━━━━━━━━━━━━━━━━━━")
            except Exception:
                pass
            # Persist user turn. Pass member_name so the DB row carries the
            # speaker's display name (parity with the text path at main.py:375),
            # and capture the row id so the just-saved turn can be excluded from
            # the history load below and re-appended with a timestamp prefix
            # (parity with main.py:388-420).
            _latest_user_msg_id = save_message(
                ctx.db, channel_name, "user", transcript, member_name,
            )

        # Consume the pending-turn flag: this utterance inference (and its
        # tool/follow-up rounds below) runs over full channel history and
        # therefore subsumes any unprocessed turn(s).
        state.NEEDS_INFERENCE.pop(channel_name, None)

        # 4. Build prompt and call the voice model.
        main_block, _ = build_llm_main_prompt(ctx.db, channel_name, memory_enabled=ctx.effective_memory, anchors_enabled=ctx.effective_anchors, social_mode=ctx.social_mode,
                                              companion_name=ctx.active_companion)
        try:
            history = build_trimmed_history_for_payload(
                ctx.db, channel_name, main_block, context_limit=ctx.current_context_limit,
                channel_key=channel_name, model=ctx.current_voice_model,
                before_id=_latest_user_msg_id,
            )
        except SystemBlockOversizedError as e:
            print(f"🚫 [livevoice] {e}")
            try:
                await safe_send_chunked(text_channel, e.format_user_message())
            except Exception:
                pass
            return
        full_messages = compose_full_messages(main_block, history)
        # len(history), NOT len(full_messages): compose prepends the system
        # block at index 0, so the trimmable-history boundary is the history
        # length. Using len(full_messages) made the first appended
        # current-turn message (accumulated images / the spoken transcript)
        # eligible for FIFO trimming and misplaced the cache breakpoint.
        history_end_idx = len(history)

        # Inject accumulated images (accumulate-until-activation mode) as a
        # separate user message BEFORE the trigger turn, so the model sees
        # them in chronological order. Popped (consumed once) so subsequent
        # triggers don't re-send the same batch. Handles the case where images
        # were accumulated via text, then the trigger phrase is spoken via voice.
        _acc_imgs = state._accumulated_images_by_channel.pop(channel_name, [])
        if _acc_imgs:
            _blocks = [{"type": "text", "text":
                "[The following images were shared earlier in this session, "
                "in chronological order. They correspond to the [image] tags "
                "in the conversation history above.]"}]
            for _uri in _acc_imgs:
                _blocks.append({"type": "image_url", "image_url": {"url": _uri}})
            full_messages.append({"role": "user", "content": _blocks})

        # INPUT_TEMP_DATA: raw data harvested by process_input_stream()
        # earlier in this handler (before the transcript saves), appended
        # as its own user turn AS-IS — the context_out file is already a
        # finished prompt section (hedge line + per-group labeled fences),
        # so no wrapper is applied. NEVER persisted to the messages table —
        # future turns re-read only the model's inference of it from saved
        # history. No-op when the input stream produced nothing.
        if _input_temp_data or _input_keep_images or _input_temp_images:
            # Images (keep + temp) are ephemeral payload content only — never persisted.
            full_messages.append({
                "role": "user", "content": build_input_stream_content(
                    _input_temp_data, [*_input_keep_images, *_input_temp_images])
            })

        # Reference search (parity with main.py's inject_search_context call):
        # same placement — after the ephemeral input-stream block and before
        # the current user turn is appended. Ephemeral, never persisted.
        # Skipped when the transcript is empty (bare send-phrase trigger:
        # inference runs on accumulated history with no fresh query).
        if transcript:
            full_messages = await inject_search_context(
                full_messages, transcript, ctx, state.SEARCH_REFERENCES_MODE)

        # Append the current user turn with a timestamp prefix, mirroring
        # the text path (main.py:393-420). The DB row holds the clean
        # "DisplayName: transcript" form (rendered by get_recent_messages);
        # the in-memory prompt append adds the timestamp the same way the
        # text path does only for the turn being processed right now.
        now = local_now()
        day_name = now.strftime("%A")
        time_str = now.strftime("%I:%M %p").lstrip('0')
        date_str = now.strftime("%B %d, %Y")
        # In accumulate-trigger mode with a bare send phrase, transcript is
        # set to "" — skip the turn-append so inference runs purely on the
        # accumulated DB history (no empty user turn in the payload).
        if transcript:
            _mode_tag = build_voice_mode_tag(
                "live", channel_key=channel_name, db=ctx.db)
            full_messages.append({
                "role": "user",
                "content": f"({time_str} {day_name} {date_str}){_mode_tag}:{member_name}: {transcript}"
            })
            # !reminder: periodic reminder prefixed onto this user turn
            # (payload only — never saved to the DB).
            apply_reminder_to_user_turn(
                full_messages, len(full_messages) - 1, ctx.db, channel_name)

        # Image handler for <createimage> directives. Uses the channel's
        # image model — independent of the voice/text model choice.
        # Reference media are POINTERS (channel -> (channel_id, message_id)),
        # refetched on demand with fresh signed URLs only when a
        # use="reference" directive actually fires; a missing/deleted
        # message resolves to [] with one console warning (never an error).
        from .attachments import resolve_reference_media
        _ref_img_ptr = state._reference_image_msg_by_channel.get(channel_name)
        async def channel_image_handler(prompt, reference_images=None):
            refs = reference_images
            if refs is None and _ref_img_ptr is not None:
                refs = await resolve_reference_media(client, _ref_img_ptr, "image")
            return await get_image_response(prompt, model=ctx.current_image_model, reference_images=refs, provider_lock=ctx.current_image_provider_lock)

        _ref_vid_ptr = state._reference_video_msg_by_channel.get(channel_name)
        async def channel_video_handler(prompt, reference_images=None, reference_videos=None, seconds=None):
            refs_img = reference_images
            if refs_img is None and _ref_img_ptr is not None:
                refs_img = await resolve_reference_media(client, _ref_img_ptr, "image")
            refs_vid = reference_videos
            if refs_vid is None and _ref_vid_ptr is not None:
                refs_vid = await resolve_reference_media(client, _ref_vid_ptr, "video")
            return await get_video_response(prompt, model=ctx.current_video_model, reference_images=refs_img, reference_videos=refs_vid, seconds=seconds, provider_lock=ctx.current_video_provider_lock)

        # Pre-flight context enforcement (parity with main.py and the idle
        # text paths): the accumulated images, INPUT_TEMP_DATA, and the
        # transcript appended above were never budgeted by the history trim.
        # Re-trim the final payload (FIFO over DB history) so the request
        # cannot exceed the channel's limit.
        _lv_pre_idx = history_end_idx
        try:
            history_end_idx = retrim_history_for_tool_round(
                full_messages, history_end_idx, ctx.current_context_limit,
                channel_name, ctx.current_voice_model,
            )
        except PayloadCannotFitError:
            # The spoken turn + system block exceed the window even with
            # zero history and all ephemeral content trimmed — visible
            # failure, never truncating the user's own content.
            print(f"🚫 [livevoice] Assembled payload cannot fit the model's "
                  f"context window even after trimming.")
            try:
                await text_channel.send(_context_overflow_user_message())
            except Exception:
                pass
            return
        if history_end_idx < _lv_pre_idx:
            print(f"✂️ [livevoice] Pre-flight context trim: dropped "
                  f"{_lv_pre_idx - history_end_idx} history message(s) to fit "
                  f"the {ctx.current_context_limit:,}-token limit")

        rounds = ToolRounds(full_messages, ctx, ctx.current_voice_model, history_end_idx)

        # 5. First inference call (cancellable by barge-in).
        try:
            response_text, _overflow_failed = await _infer()
            if _overflow_failed:
                return
        except asyncio.CancelledError:
            print(f"[livevoice] inference aborted by barge-in")
            return
        except Exception as e:
            print(f"⚠️ [livevoice] LLM call failed: {e}")
            try:
                await text_channel.send("*🎙️ (live voice) LLM error — try again.*")
            except Exception:
                pass
            return
        finally:
            session._inference_task = None
    if not response_text:
        return

    state.LAST_INTERACTION_CHANNEL = channel_name
    bot_user = getattr(session.voice_client, "user", None)
    bot_name = getattr(bot_user, "display_name", "Bot")
    delivered_videos = {}
    had_journal_write = False
    speak_task = None

    async def deliver(reply, budget, *, first=False, summary=False):
        nonlocal speak_task, had_journal_write
        if not _is_error_response(reply):
            save_message(ctx.db, channel_name, "assistant", reply)
        if not first:
            # Follow-up inference overlaps the previous reply's playback. Finish
            # that playback and check for an interrupt before speaking again.
            await _await_playback_done(speak_task)
            if _consume_barge_in():
                await _save_followup_interrupted_marker()
                return None
        display, has_directives = _response_display_text(reply)
        speak_task, started = await _post_and_speak(display)
        if not has_directives:
            return []
        await _await_tool_delay(speak_task, started)
        if _consume_barge_in():
            await _save_interrupted_marker("Any tool calls in that response were not executed.")
            return None
        _, results, _, _, journal_write, _ = await process_response(
            reply, text_channel, image_handler=channel_image_handler, video_handler=channel_video_handler,
            token_budget=budget, db=ctx.db, user_message=transcript_msg, suppress_reacts=not first,
            active_companion=ctx.active_companion, send_func=safe_send, channel_name=channel_name,
            delivered_videos=delivered_videos, anchor_review_ctx=ctx,
            send_text_inline=False, execute_tools=not summary,
            client=client,
        )
        had_journal_write |= journal_write
        return results

    tool_results = await deliver(response_text, rounds.budget(), first=True)
    if tool_results is None:
        return

    def record(reply, tool_text):
        # Spoken assistant replies are saved before playback, including interrupted ones.
        save_message(ctx.db, channel_name, "user", tool_text, "system")

    async def interrupted(tool_text):
        if not _consume_barge_in():
            return False
        save_message(ctx.db, channel_name, "user", tool_text, "system")
        await _save_followup_interrupted_marker()
        return True

    async def notify_overflow():
        await text_channel.send(_context_overflow_user_message())

    async def follow_up(budget, summary):
        try:
            reply, overflow_failed = await _infer()
            if overflow_failed:
                return None
        except asyncio.CancelledError:
            _stop_session_playback()
            await _save_followup_interrupted_marker()
            return None
        except Exception as e:
            print(f"⚠️ [livevoice] Follow-up inference failed: {e}")
            if not summary:
                try:
                    await text_channel.send("*🎙️ (live voice) LLM error — try again.*")
                except Exception:
                    pass
            return None

        results = await deliver(reply, budget, summary=summary)
        if results is None:
            return None
        return reply, results

    response_text = await rounds.run(response_text, tool_results, record=record, follow_up=follow_up,
                                     interrupted=interrupted, notify_overflow=notify_overflow)
    if response_text is None:
        return

    # 9. Wait for the final spoken audio to finish (parity with the old
    #     blocking speak — the utterance lock is held until playback ends
    #     or is interrupted), then consume any tail barge-in so its marker
    #     lands chronologically before the anchor review below.
    await _await_playback_done(speak_task)
    speak_task = None
    if _consume_barge_in():
        await _save_interrupted_marker()

    # 10. Fire the anchored-memory review AFTER the main response has been
    #     saved to the DB, so the review turns are appended in correct
    #     chronological order (parity with main.py:461-467).
    if had_journal_write:
        from .anchor_review import run_anchor_review
        await run_anchor_review(
            ctx, text_channel,
            prior_response_text=response_text,
            send_func=safe_send,
        )

    # 11. Random Thoughts: re-arm after a user-driven live-voice response.
    if getattr(state, "RANDOM_THOUGHTS_ENABLED", False):
        try:
            _reset_random_thought_counter(ctx.db)
        except Exception as _e:
            print(f"⚠️ random-thought reset (livevoice) failed: {_e}")
