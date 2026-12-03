# ============================================
# Alcove — voice_utils.py
# Shared audio conversion and playback utilities
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import asyncio
import os
import subprocess
import tempfile

import discord


async def _quiet_typing_exit(cm):
    # Cancel a discord Typing context manager without letting cleanup
    # errors escape (the indicator is cosmetic; a failure to stop it
    # must never break the TTS path that owns it).
    try:
        await cm.__aexit__(None, None, None)
    except Exception:
        pass


class TTSTypingIndicator:
    # Keeps a Discord "typing..." indicator alive in a text channel while
    # a spoken reply's TTS audio downloads and converts — the text reply
    # has already been posted, so without this the channel looks idle for
    # the seconds the voice model takes to synthesize.
    #
    # Used as an async context manager (`async with TTSTypingIndicator(ch):`),
    # with an extra sync `stop()` handed to the playback-start callback
    # (play_pcm_on_voice_client's on_play_start) so the indicator turns off
    # the moment the audio actually starts playing rather than when the
    # whole playback wait finishes. Failure/early-return paths stop it via
    # the normal context exit. A None channel (programmatic callers)
    # disables it entirely.

    def __init__(self, channel):
        self._channel = channel
        self._cm = None

    async def __aenter__(self):
        if self._channel is None:
            return self
        try:
            cm = self._channel.typing()
            await cm.__aenter__()
            self._cm = cm
        except Exception as e:
            # Cosmetic feature — never let a typing failure (missing
            # permission, dead channel) break the voice reply itself.
            print(f"⚠️ typing indicator failed to start: {e}")
            self._cm = None
        return self

    def stop(self):
        # Sync stop for the playback-start callback: null our reference
        # first (idempotent — a later context exit becomes a no-op) and
        # schedule the async CM teardown on the running event loop.
        cm, self._cm = self._cm, None
        if cm is not None:
            try:
                asyncio.get_running_loop().create_task(_quiet_typing_exit(cm))
            except RuntimeError:
                pass

    async def __aexit__(self, *exc):
        cm, self._cm = self._cm, None
        if cm is not None:
            await _quiet_typing_exit(cm)


def mp3_to_pcm(mp3_bytes):
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp_in:
        tmp_in.write(mp3_bytes)
        tmp_in_path = tmp_in.name

    tmp_out_path = tmp_in_path.replace(".mp3", ".wav")

    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", tmp_in_path, "-f", "wav",
             "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2",
             tmp_out_path],
            capture_output=True, check=True
        )
        with open(tmp_out_path, "rb") as f:
            return f.read()
    except subprocess.CalledProcessError as e:
        print(f"⚠️ ffmpeg error: {e.stderr.decode()[:300]}")
        return None
    finally:
        os.unlink(tmp_in_path)
        if os.path.exists(tmp_out_path):
            os.unlink(tmp_out_path)


async def play_pcm_on_voice_client(voice_client, wav_bytes, log_prefix="", on_play_start=None):
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(wav_bytes)
        tmp_path = tmp.name

    try:
        waited = 0
        while voice_client.is_playing():
            await asyncio.sleep(0.1)
            waited += 0.1
            if waited > 300:
                print(f"⚠️ {log_prefix}play_audio: timed out waiting for prior playback to finish")
                return False

        audio_source = discord.FFmpegPCMAudio(tmp_path)
        done_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _after_playing(error):
            if error:
                print(f"⚠️ {log_prefix}playback error: {error}")
            try:
                loop.call_soon_threadsafe(done_event.set)
            except RuntimeError:
                pass

        voice_client.play(audio_source, after=_after_playing)
        # Notify the caller of the exact moment playback actually started
        # in Discord (used by live voice to anchor the tool-call delay).
        if on_play_start is not None:
            try:
                on_play_start()
            except Exception:
                pass
        try:
            await asyncio.wait_for(done_event.wait(), timeout=300)
        except asyncio.TimeoutError:
            print(f"⚠️ {log_prefix}play_audio: timed out waiting for playback to complete (after callback never fired)")
            return False
    finally:
        await asyncio.sleep(0.2)
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except Exception:
            pass

    return True
