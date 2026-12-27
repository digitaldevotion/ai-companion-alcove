# ============================================
# Alcove — voice.py
# Voice channel management and TTS/STT
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
import aiohttp
import asyncio
import base64
import config
import discord
import re
import time
# Defensive reads: any of these may be commented out of config.py
# without crashing this module at import time (voice mode degrades
# gracefully — callers guard against empty values).
ELEVENLABS_API_KEY = getattr(config, "ELEVENLABS_API_KEY", "")
OPENROUTER_KEY = getattr(config, "OPENROUTER_KEY", "")
VOICE_ID = getattr(config, "VOICE_ID", "")
VOICE_TRANSCRIPTION_MODEL = getattr(config, "VOICE_TRANSCRIPTION_MODEL", "")
from . import state
from .utils import HTTP_PIN, strip_truncation_marker, OPENROUTER_ATTRIBUTION
from .voice_utils import mp3_to_pcm, play_pcm_on_voice_client

_ELEVENLABS_TIMEOUT = aiohttp.ClientTimeout(total=120)
_OPENROUTER_TIMEOUT = aiohttp.ClientTimeout(total=120)
_OPENROUTER_BASE = "https://openrouter.ai/api/v1"


class ElevenLabsError(Exception):
    # Raised when a voice-provider API call fails, whichever provider is
    # active (ElevenLabs direct or OpenRouter's audio endpoints — the
    # class name is historical). `friendly` is a short, human-readable
    # one-liner safe to post in a Discord channel; `status`/`detail`
    # carry the raw HTTP status and response body for console logging at
    # the call sites.
    def __init__(self, friendly, status=None, detail=""):
        super().__init__(friendly)
        self.friendly = friendly
        self.status = status
        self.detail = detail


def voice_provider():
    # Normalized VOICE_MODE_PROVIDER: "elevenlabs", "openrouter", or ""
    # (voice mode disabled). Any other value is a config error — surfaced
    # by the alcove.py startup check and defensively by the dispatchers
    # below.
    return (getattr(config, "VOICE_MODE_PROVIDER", "") or "").strip().lower()


def _friendly_openrouter_error(status, body=""):
    # Map an OpenRouter audio-endpoint HTTP status to a short user-facing
    # one-liner. Error bodies are JSON: {"error": {"code": N, "message": ...}}.
    if status == 401:
        return "invalid OpenRouter API key (401)"
    if status == 402:
        return "out of OpenRouter credits (402) — try !credits"
    if status in (400, 404):
        return f"invalid request or unknown model ({status})"
    if status == 429:
        return "rate limited (429) — try again shortly"
    if status is not None and status >= 500:
        return f"OpenRouter server error ({status})"
    return f"OpenRouter error ({status})"


def _friendly_elevenlabs_error(status, voice_id=None, body=""):
    # Map an ElevenLabs HTTP status to a short user-facing one-liner.
    # `body` is the raw (truncated) response body, used to distinguish a
    # 401 from a genuinely bad key vs. a good key that simply lacks the
    # scoped permission for the operation (ElevenLabs returns 401 with
    # "missing_permissions" for the latter).
    if status == 401:
        if "missing_permissions" in body or "missing the permission" in body:
            m = re.search(r"permission (\w+) to execute", body)
            perm = f" ({m.group(1)})" if m else ""
            return f"API key lacks permission{perm} for this operation (401)"
        return "invalid ElevenLabs API key (401)"
    if status == 402:
        return "out of ElevenLabs credits (402) — try !credits"
    if status in (400, 404, 422):
        # A bad voice ID comes back as 400 with "voice_not_found" in the
        # body (voices endpoint) or as 404/422 (TTS endpoint).
        if voice_id and ("voice_not_found" in body or status in (404, 422)):
            return f'voice ID "{voice_id}" not found ({status}) — fix with !voiceModelID'
        return f"invalid request ({status})"
    if status == 429:
        return "rate limited (429) — try again shortly"
    if status is not None and status >= 500:
        return f"ElevenLabs server error ({status})"
    return f"ElevenLabs error ({status})"


async def validate_elevenlabs_voice_id(voice_id):
    # Cheaply verify a voice ID exists (GET /v1/voices/{id} costs no TTS
    # credits). Returns one of:
    #   (True,  voice_name)      — ID confirmed valid
    #   (False, friendly_error)  — ID confirmed invalid (don't save it)
    #   (None,  friendly_reason)  — couldn't verify (key lacks voices:read,
    #                              no key configured, or network failure).
    #                              TTS may still work with the ID, so callers
    #                              should warn rather than block.
    if not str(ELEVENLABS_API_KEY or "").strip():
        return None, "no ElevenLabs API key configured"
    url = f"https://api.elevenlabs.io/v1/voices/{voice_id}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(
                url,
                headers={"xi-api-key": ELEVENLABS_API_KEY, **HTTP_PIN},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return True, data.get("name") or voice_id
                body = await resp.text()
                print(f"⚠️ ElevenLabs voice ID validation error {resp.status}: {body[:300]}")
                if resp.status == 401 and (
                    "missing_permissions" in body or "voices_read" in body
                ):
                    return None, "API key lacks the voices:read permission"
                return False, _friendly_elevenlabs_error(
                    resp.status, voice_id=voice_id, body=body[:300],
                )
    except Exception as e:
        print(f"⚠️ ElevenLabs voice ID validation request failed: {e}")
        return None, f"couldn't reach ElevenLabs ({e})"


async def get_elevenlabs_subscription():
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(
                "https://api.elevenlabs.io/v1/user/subscription",
                headers={"xi-api-key": ELEVENLABS_API_KEY, **HTTP_PIN},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    used = int(data.get("character_count", 0))
                    limit = int(data.get("character_limit", 0))
                    remaining = max(limit - used, 0)
                    tier = data.get("tier", "?")
                    return {
                        "tier": tier,
                        "used": used,
                        "limit": limit,
                        "remaining": remaining,
                        "error": None,
                    }
                else:
                    body = (await resp.text())[:120]
                    return {
                        "tier": None, "used": 0, "limit": 0, "remaining": 0,
                        "error": f"error {resp.status} — {body}",
                    }
    except Exception as e:
        return {
            "tier": None, "used": 0, "limit": 0, "remaining": 0,
            "error": f"request failed — {e}",
        }


async def get_openrouter_credits():
    # Fetch the OpenRouter balance directly with OPENROUTER_KEY, independent
    # of the active LLM provider (provider.get_credits() routes by PROVIDER
    # and would hit nanoGPT's balance endpoint when PROVIDER=nanogpt). Used
    # by !credits/!diag/voice pre-flight when VOICE_MODE_PROVIDER is
    # "openrouter". /credits is account-wide, so a spend-limited key (e.g.
    # an e-gift key) reports the KEY's own usage/limit via /key instead,
    # falling back to /credits for unlimited keys and on any /key failure.
    #
    # Returns a dict:
    #   {"remaining": float, "used": float, "total": float, "error": None}
    def _safe_float(v, default=0.0):
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    result = {"remaining": 0.0, "used": 0.0, "total": 0.0, "error": None}
    if not str(OPENROUTER_KEY or "").strip():
        result["error"] = "no OpenRouter API key configured"
        return result
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            key_data = None
            try:
                async with session.get(
                    f"{_OPENROUTER_BASE}/key",
                    headers={
                        "Authorization": f"Bearer {OPENROUTER_KEY}",
                        **OPENROUTER_ATTRIBUTION,
                        **HTTP_PIN,
                    },
                ) as resp:
                    if resp.status == 200:
                        key_data = (await resp.json()).get("data", {}) or {}
            except Exception:
                key_data = None  # any /key hiccup → account-wide fallback
            if key_data is not None and key_data.get("limit") is not None:
                # Key-scoped: this key has its own spend limit.
                total = _safe_float(key_data.get("limit"))
                used = _safe_float(key_data.get("usage"))
                result["total"] = total
                result["used"] = used
                result["remaining"] = _safe_float(
                    key_data.get("limit_remaining"),
                    max(total - used, 0.0),
                )
            else:
                async with session.get(
                    f"{_OPENROUTER_BASE}/credits",
                    headers={
                        "Authorization": f"Bearer {OPENROUTER_KEY}",
                        **OPENROUTER_ATTRIBUTION,
                        **HTTP_PIN,
                    },
                ) as resp:
                    if resp.status == 200:
                        data = (await resp.json()).get("data", {}) or {}
                        total = _safe_float(data.get("total_credits"))
                        used = _safe_float(data.get("total_usage"))
                        result["total"] = total
                        result["used"] = used
                        result["remaining"] = total - used
                    else:
                        body = (await resp.text())[:120]
                        result["error"] = f"error {resp.status} — {body}"
    except Exception as e:
        result["error"] = f"request failed — {e}"
    return result


def _voice_disabled_error():
    # Shared error for call sites that reach the dispatcher while voice
    # mode is disabled. Normally !join/!joinLive are gated before any
    # TTS call happens; this is the defensive backstop.
    return ElevenLabsError(
        "voice mode is disabled (VOICE_MODE_PROVIDER is blank in config.py)"
    )


def _invalid_provider_error(provider):
    return ElevenLabsError(
        f'VOICE_MODE_PROVIDER "{provider}" is invalid — use "elevenlabs", '
        f'"openrouter", or "" to disable voice mode'
    )


# ============================================
# TEXT TO SPEECH (dispatch: ElevenLabs | OpenRouter)
# ============================================
async def text_to_speech(text, voice_id=None, model=None):
    # Convert text to audio bytes (mp3) via the configured voice provider.
    # `voice_id` lets callers override the default voice on a per-call
    # basis (e.g. channel-specific overrides from main.py). For
    # "elevenlabs" it is an ElevenLabs voice ID; for "openrouter" it is
    # the provider's voice identifier — a named voice (e.g. "george") or
    # any elevenlabs.io voice ID for ElevenLabs models.
    # `model` lets callers override the configured TTS model on a
    # per-call basis (e.g. the per-channel !voiceModel override resolved
    # in context.py). Falls back to VOICE_TTS_MODEL when not provided.
    # The truncation marker is display/DB-only metadata — never spoken.
    text = strip_truncation_marker(text)
    provider = voice_provider()
    effective_model = (model or "").strip() or getattr(config, "VOICE_TTS_MODEL", "")
    if provider == "elevenlabs":
        return await _tts_elevenlabs(text, voice_id, effective_model)
    if provider == "openrouter":
        return await _tts_openrouter(text, voice_id, effective_model)
    if not provider:
        raise _voice_disabled_error()
    raise _invalid_provider_error(provider)


async def _tts_elevenlabs(text, voice_id=None, model=None):
    # ElevenLabs direct API path. `voice_id` lets callers override the
    # default ElevenLabs voice on a per-call basis (e.g. channel-specific
    # overrides from main.py). `model` is the ElevenLabs TTS model id
    # (e.g. eleven_v4_turbo) — resolved by the dispatcher.
    effective_voice_id = voice_id or VOICE_ID
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{effective_voice_id}"
    headers = {
        "xi-api-key": ELEVENLABS_API_KEY,
        "Content-Type": "application/json",
        **HTTP_PIN,
    }
    payload = {
        "text": text,
        "model_id": model,
        "voice_settings": {
            "stability": 0.2,
            "similarity_boost": 0.2,
            "style": 0.3,
            "use_speaker_boost": True,
            "speed": 1.1,
        }
    }

    try:
        async with aiohttp.ClientSession(timeout=_ELEVENLABS_TIMEOUT) as session:
            async with session.post(url, headers=headers, json=payload) as response:
                if response.status == 200:
                    audio_bytes = await response.read()
                    return audio_bytes
                error = await response.text()
                print(f"⚠️ ElevenLabs TTS error {response.status}: {error[:300]}")
                raise ElevenLabsError(
                    _friendly_elevenlabs_error(
                        response.status,
                        voice_id=effective_voice_id,
                        body=error[:300],
                    ),
                    status=response.status,
                    detail=error[:300],
                )
    except ElevenLabsError:
        raise
    except Exception as e:
        print(f"⚠️ ElevenLabs TTS request failed: {e}")
        raise ElevenLabsError(f"couldn't reach ElevenLabs ({e})", detail=str(e))


async def _tts_openrouter(text, voice_id=None, model=None):
    # OpenRouter TTS path: POST /api/v1/audio/speech returns a raw audio
    # bytestream in the requested format. We request mp3 so the rest of
    # the pipeline (mp3_to_pcm → Discord playback, "response.mp3"
    # uploads) works unchanged for either provider. `model` is the
    # OpenRouter TTS model id (e.g. elevenlabs/eleven-v4-turbo) —
    # resolved by the dispatcher.
    # https://openrouter.ai/docs/api/api-reference/tts/create-speech
    effective_voice_id = voice_id or VOICE_ID
    if not str(OPENROUTER_KEY or "").strip():
        raise ElevenLabsError("no OpenRouter API key configured")
    url = f"{_OPENROUTER_BASE}/audio/speech"
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        **OPENROUTER_ATTRIBUTION,
        **HTTP_PIN,
    }
    payload = {
        "model": model,
        "input": text,
        "response_format": "mp3",
    }
    # `voice` is optional in the API (provider default) — only send it
    # when one is configured so an empty VOICE_ID doesn't 400.
    if str(effective_voice_id or "").strip():
        payload["voice"] = effective_voice_id

    try:
        async with aiohttp.ClientSession(timeout=_OPENROUTER_TIMEOUT) as session:
            async with session.post(url, headers=headers, json=payload) as response:
                if response.status == 200:
                    audio_bytes = await response.read()
                    return audio_bytes
                error = await response.text()
                print(f"⚠️ OpenRouter TTS error {response.status}: {error[:300]}")
                raise ElevenLabsError(
                    _friendly_openrouter_error(response.status, body=error[:300]),
                    status=response.status,
                    detail=error[:300],
                )
    except ElevenLabsError:
        raise
    except Exception as e:
        print(f"⚠️ OpenRouter TTS request failed: {e}")
        raise ElevenLabsError(f"couldn't reach OpenRouter ({e})", detail=str(e))

# ============================================
# SPEECH TO TEXT (dispatch: ElevenLabs | OpenRouter)
# ============================================
async def speech_to_text(audio_bytes, filename="audio.ogg"):
    # Transcribe audio bytes to text via the configured voice provider.
    provider = voice_provider()
    if provider == "elevenlabs":
        return await _stt_elevenlabs(audio_bytes, filename)
    if provider == "openrouter":
        return await _stt_openrouter(audio_bytes, filename)
    if not provider:
        raise _voice_disabled_error()
    raise _invalid_provider_error(provider)


async def _stt_elevenlabs(audio_bytes, filename="audio.ogg"):
    # Transcribe audio bytes to text via ElevenLabs STT.
    url = "https://api.elevenlabs.io/v1/speech-to-text"
    headers = {
        "xi-api-key": ELEVENLABS_API_KEY,
        **HTTP_PIN,
    }

    # Derive content-type from the filename extension so callers can pass
    # wav/mp3/ogg without the server having to sniff (most common cases:
    # voice messages arrive as .ogg, !joinLive captures arrive as .wav).
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "ogg"
    content_type = {
        "wav": "audio/wav",
        "mp3": "audio/mpeg",
        "ogg": "audio/ogg",
        "m4a": "audio/mp4",
    }.get(ext, "audio/ogg")
    form = aiohttp.FormData()
    form.add_field("file", audio_bytes, filename=filename, content_type=content_type)
    form.add_field("model_id", VOICE_TRANSCRIPTION_MODEL)
    form.add_field("tag_audio_events", "true")

    try:
        async with aiohttp.ClientSession(timeout=_ELEVENLABS_TIMEOUT) as session:
            async with session.post(url, headers=headers, data=form) as response:
                if response.status == 200:
                    data = await response.json()
                    return data.get("text", "")
                error = await response.text()
                print(f"⚠️ ElevenLabs STT error {response.status}: {error[:300]}")
                raise ElevenLabsError(
                    _friendly_elevenlabs_error(response.status, body=error[:300]),
                    status=response.status,
                    detail=error[:300],
                )
    except ElevenLabsError:
        raise
    except Exception as e:
        print(f"⚠️ ElevenLabs STT request failed: {e}")
        raise ElevenLabsError(f"couldn't reach ElevenLabs ({e})", detail=str(e))


def _audio_format_for_filename(filename):
    # Map a filename extension to OpenRouter's input_audio "format" field.
    # The common in-the-wild cases here: Discord voice messages arrive as
    # .ogg, !joinLive captures arrive as .wav — both supported.
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "ogg"
    return {
        "wav": "wav",
        "mp3": "mp3",
        "ogg": "ogg",
        "oga": "ogg",
        "m4a": "m4a",
        "flac": "flac",
        "aac": "aac",
    }.get(ext, "ogg")


async def _stt_openrouter(audio_bytes, filename="audio.ogg"):
    # OpenRouter STT path: POST /api/v1/audio/transcriptions takes the
    # audio base64-encoded in a JSON body and returns {"text": ...}.
    # https://openrouter.ai/docs/api/api-reference/stt/create-transcription
    if not str(OPENROUTER_KEY or "").strip():
        raise ElevenLabsError("no OpenRouter API key configured")
    url = f"{_OPENROUTER_BASE}/audio/transcriptions"
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        **OPENROUTER_ATTRIBUTION,
        **HTTP_PIN,
    }
    payload = {
        "model": VOICE_TRANSCRIPTION_MODEL,
        "input_audio": {
            "data": base64.b64encode(audio_bytes).decode("ascii"),
            "format": _audio_format_for_filename(filename),
        },
    }

    try:
        async with aiohttp.ClientSession(timeout=_OPENROUTER_TIMEOUT) as session:
            async with session.post(url, headers=headers, json=payload) as response:
                if response.status == 200:
                    data = await response.json()
                    return data.get("text", "")
                error = await response.text()
                print(f"⚠️ OpenRouter STT error {response.status}: {error[:300]}")
                raise ElevenLabsError(
                    _friendly_openrouter_error(response.status, body=error[:300]),
                    status=response.status,
                    detail=error[:300],
                )
    except ElevenLabsError:
        raise
    except Exception as e:
        print(f"⚠️ OpenRouter STT request failed: {e}")
        raise ElevenLabsError(f"couldn't reach OpenRouter ({e})", detail=str(e))

# ============================================
# VOICE CHANNEL MANAGEMENT
# ============================================
class VoiceManager:
    # Manages the bot's voice channel connection and audio playback.

    def __init__(self):
        self.voice_client = None
        # Inactivity timeout (push-to-talk mode). Mirrors LiveVoiceSession's
        # _idle_watchdog: after LIVEVOICE_INACTIVITY_TIMEOUT_MIN minutes with
        # no successful TTS playback, auto-disconnect. Activity is tracked as
        # the timestamp of the last voice reply (play_audio() success).
        self.text_channel = None
        self._inactivity_task = None
        self._last_voice_reply_ts = 0.0

    async def join(self, channel, text_channel=None):
        # `text_channel` is the Discord text channel the !join command was
        # issued from; used to post the inactivity-disconnect notice. May be
        # None (programmatic joins) — in that case the watchdog still runs
        # but disconnects silently.
        try:
            guild_vc = channel.guild.voice_client

            if guild_vc and guild_vc.is_connected():
                self.voice_client = guild_vc
                if self.voice_client.channel == channel:
                    pass
                else:
                    try:
                        await self.voice_client.move_to(channel)
                    except Exception:
                        await guild_vc.disconnect(force=True)
                        self.voice_client = None
                        self.voice_client = await channel.connect()

            elif guild_vc and not guild_vc.is_connected():
                await guild_vc.disconnect(force=True)
                self.voice_client = None
                self.voice_client = await channel.connect()

            elif self.voice_client and self.voice_client.is_connected():
                if self.voice_client.channel == channel:
                    pass
                else:
                    await self.voice_client.move_to(channel)

            else:
                self.voice_client = await channel.connect()

        except discord.ClientException as e:
            if "Already connected" in str(e):
                guild_vc = channel.guild.voice_client
                if guild_vc:
                    await guild_vc.disconnect(force=True)
                self.voice_client = None
                self.voice_client = await channel.connect()
            else:
                import traceback
                print(f"⚠️ Failed to join voice channel: {e}")
                traceback.print_exc()
                return False
        except Exception as e:
            import traceback
            print(f"⚠️ Failed to join voice channel: {e}")
            traceback.print_exc()
            return False
        print(f"🔊 Joined voice channel: {channel.name}")

        # (Re)start the inactivity watchdog for this connection. A successful
        # join counts as activity, so the clock starts fresh here. Re-joins /
        # moves also reset the clock so a stale task from a prior session
        # doesn't fire prematurely.
        self.text_channel = text_channel
        self._last_voice_reply_ts = time.time()
        await self._restart_inactivity_watchdog()
        return True

    async def leave(self, guild=None):
        guild_vc = guild.voice_client if guild else None
        vc = self.voice_client if (self.voice_client and self.voice_client.is_connected()) else guild_vc
        # Cancel the inactivity watchdog regardless of whether a vc is found,
        # so a stale task from a torn-down connection doesn't linger.
        await self._cancel_inactivity_watchdog()
        self.text_channel = None
        if vc:
            channel_name = getattr(vc.channel, 'name', 'unknown')
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
            self.voice_client = None
            print(f"🔇 Left voice channel: {channel_name}")
            return True
        self.voice_client = None
        return False

    def is_connected(self, guild=None):
        if self.voice_client and self.voice_client.is_connected():
            return True
        if guild and guild.voice_client and guild.voice_client.is_connected():
            self.voice_client = guild.voice_client
            return True
        return False

    async def play_audio(self, mp3_bytes, on_play_start=None):
        if not self.is_connected():
            print("⚠️ Not connected to a voice channel")
            return False

        wav_bytes = mp3_to_pcm(mp3_bytes)
        if wav_bytes is None:
            return False

        # `on_play_start` (from the TTS callers) lets a "typing..." indicator
        # in the text channel turn off the moment the audio starts playing
        # in Discord rather than when the whole playback wait completes.
        ok = await play_pcm_on_voice_client(self.voice_client, wav_bytes,
                                            on_play_start=on_play_start)
        # A successful playback counts as a voice reply — reset the
        # inactivity clock so the watchdog doesn't fire right after the
        # bot spoke. Mirrors LiveVoiceSession._last_interaction_ts.
        if ok:
            self._last_voice_reply_ts = time.time()
        return ok

    async def _restart_inactivity_watchdog(self):
        await self._cancel_inactivity_watchdog()
        self._inactivity_task = asyncio.create_task(self._inactivity_watchdog())

    async def _cancel_inactivity_watchdog(self):
        task = self._inactivity_task
        self._inactivity_task = None
        if task is None:
            return
        try:
            task.cancel()
        except Exception:
            pass
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def _inactivity_watchdog(self):
        # Auto-disconnect after LIVEVOICE_INACTIVITY_TIMEOUT_MIN of no voice
        # replies (i.e. no successful play_audio() calls). Mirrors
        # LiveVoiceSession._idle_watchdog (voice_live.py:252). Runs on the
        # event loop, so reading/writing _last_voice_reply_ts is safe.
        try:
            timeout_sec = getattr(state, "LIVEVOICE_INACTIVITY_TIMEOUT_MIN", 30) * 60
            while self.is_connected():
                await asyncio.sleep(15)
                idle_sec = time.time() - self._last_voice_reply_ts
                if idle_sec > timeout_sec:
                    print(f"⏰ [voice] inactive for {idle_sec:.0f}s — auto-disconnect")
                    if self.text_channel is not None:
                        try:
                            await self.text_channel.send(
                                f"*🎙️ Voice inactive for "
                                f"{getattr(state, 'LIVEVOICE_INACTIVITY_TIMEOUT_MIN', 30)} "
                                f"min — disconnected.*"
                            )
                        except Exception:
                            pass
                    # Null our own task reference BEFORE calling leave(), so
                    # leave()._cancel_inactivity_watchdog() sees None and
                    # returns immediately instead of trying to cancel/await
                    # the very task we're currently running in (which would
                    # deadlock).
                    self._inactivity_task = None
                    await self.leave()
                    return
        except asyncio.CancelledError:
            return

# Singleton instance
voice_manager = VoiceManager()
