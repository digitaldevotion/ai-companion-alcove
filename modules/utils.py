# ============================================
# Alcove — utils.py
# Shared helper utilities (e.g. Discord sending & chunking)
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import asyncio
from datetime import datetime, timedelta, timezone
import importlib
import re

import discord

from .prompt_sections import begin, end


# ── Bot-local clock ────────────────────────────────────────────────────────
# Single source of truth for "now, in bot-local time" across every module
# (prompt timestamps, cron ticks, journal stamps, task displays). Callers rely
# on the historical convention: the returned datetime is tz-aware (UTC
# tzinfo) but its WALL CLOCK is bot-local, so naive-local comparisons and
# strftime formatting keep working unchanged. Naive variants strip tzinfo at
# the call site (cron._local_now_naive, database._bot_local_now_iso).

def local_now():
    """Now in bot-local time, tz-aware (tzinfo=UTC, wall clock = local).

    config.TIMEZONE_OFFSET semantics:
      - "local" (case-insensitive string): use the server's own timezone via
        the OS clock (datetime.now().astimezone()). DST transitions are
        handled by the OS timezone, so cron hour fields stay on local wall
        time year-round. NOTE: this is the timezone of the MACHINE RUNNING
        ALCOVE, not necessarily the user's.
      - numeric (int/float): legacy fixed offset — UTC now + offset hours.
        Fixed offsets ignore DST (a -6 offset drifts an hour off local US
        Central time for half the year).
      - anything else: soft-fail to UTC (offset 0) with a console warning.
    """
    try:
        import config as _config
        offset = getattr(_config, "TIMEZONE_OFFSET", 0)
    except Exception:
        offset = 0
    if isinstance(offset, str):
        if offset.strip().lower() == "local":
            return datetime.now().astimezone().replace(tzinfo=timezone.utc)
        print(f"⚠️ [utils] TIMEZONE_OFFSET {offset!r} is not 'local' or a number "
              f"— falling back to UTC. Fix config.py.")
        return datetime.now(tz=timezone.utc)
    try:
        return datetime.now(tz=timezone.utc) + timedelta(hours=offset)
    except TypeError:
        print(f"⚠️ [utils] TIMEZONE_OFFSET {offset!r} is not a valid number "
              f"— falling back to UTC. Fix config.py.")
        return datetime.now(tz=timezone.utc)


# ── Voice-mode tag for the latest user turn ───────────────────────────────
# Single source of truth for the "(live_voice_mode)" / "(ptt_recorded_voice_mode)"
# tag that follows the timestamp on the current user turn, optionally carrying
# config.VOICE_MODE_INJECTION_PROMPT as a short directive:
#   (live_voice_mode - keep your response more brief ...)
# The directive is whitespace-collapsed and stripped of parentheses so it can
# never break out of the tag. Returns "" when mode is falsy (non-voice turn).
# Used by main.py (text channel / PTT voice message) and voice_turn.py (spoken live
# voice) so both paths always stay in sync with the system-prompt description.
def build_voice_mode_tag(mode, channel_key=None, db=None):
    """mode: "live" | "ptt" | falsy. Returns e.g. "(live_voice_mode - ...)".

    channel_key (+ optional db) enables the !noVoicePrompt per-channel
    override: when the channel's voice_prompt_injection setting is "0"
    the injection directive is dropped (tag is just "(live_voice_mode)").
    """
    if mode == "live":
        name = "live_voice_mode"
    elif mode == "ptt":
        name = "ptt_recorded_voice_mode"
    else:
        return ""
    import config  # local import to avoid config circularity at module load
    injection = getattr(config, "VOICE_MODE_INJECTION_PROMPT", "") or ""
    if channel_key and injection:
        # !noVoicePrompt override — local import avoids the database↔utils
        # circular import; soft-fail so a settings error can never break
        # the prompt build.
        try:
            from .database import get_channel_setting
            _override_db = db
            if _override_db is None:
                from .database import get_db
                _override_db = get_db()
            if get_channel_setting(_override_db, channel_key,
                                   "voice_prompt_injection") == "0":
                injection = ""
        except Exception as e:
            print(f"⚠️ failed to read voice_prompt_injection for "
                  f"{channel_key}: {e}")
    injection = " ".join(str(injection).split()).replace("(", "").replace(")", "")
    return f"({name} - {injection})" if injection else f"({name})"


# ── HTTP content-encoding pin ─────────────────────────────────────────────
# aiohttp advertises "br"/"zstd" in Accept-Encoding whenever brotli/zstd
# modules are IMPORTABLE in the interpreter — but an importable-yet-broken
# install (e.g. conda base's old brotlipy shadowing Google's Brotli, or a
# clobbered C extension) then fails on real payloads with
# "Can not decode content-encoding: br", breaking provider connectivity
# for metadata endpoints (credits, model lists, auto-context lookups).
# Pinning Accept-Encoding to codecs aiohttp can ALWAYS decode natively
# (zlib is compiled into CPython itself) makes Alcove's HTTP behavior
# identical in every environment, regardless of what optional packages
# other software has left in site-packages.
HTTP_PIN = {"Accept-Encoding": "gzip, deflate"}


# ── File-byte decoding ────────────────────────────────────────────────────
# Control characters that are legitimate in text files. Any OTHER C0 control
# in a cp1252 decode means the bytes are binary junk (cp1252 maps nearly
# every byte, so strict decoding alone cannot catch binary files).
_TEXT_CONTROL_CHARS = frozenset("\t\n\r\f\v\b")

# Codec names reported by decode_file_bytes.
CODEC_UTF8 = "utf-8"
CODEC_CP1252 = "cp1252"


def decode_file_bytes(raw):
    """Decode file bytes to text. Returns (text, codec) where codec is the
    name of the encoding that succeeded ("utf-8" or "cp1252"), or
    (None, None) when the bytes cannot be decoded safely.

    Order: UTF-32 BOM, UTF-16 BOM, strict UTF-8 (BOM tolerated), then a
    strict cp1252 fallback gated by a control-character heuristic. The
    fallback exists so legacy Windows-1252 files (smart quotes, em-dashes,
    accented letters) decode faithfully instead of being skipped. There is
    deliberately still NO lossy fallback (errors="replace"/"ignore"):
    strict cp1252 fails on the 5 bytes it leaves undefined (0x81, 0x8D,
    0x8F, 0x90, 0x9D), and the heuristic rejects binary junk.
    """
    import codecs
    if not raw:
        return "", CODEC_UTF8
    try:
        if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            return raw.decode("utf-32"), CODEC_UTF8
        if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return raw.decode("utf-16"), CODEC_UTF8
        if b"\x00" in raw:
            return None, None  # NUL bytes without a UTF-16/32 BOM => binary file
        try:
            return raw.decode("utf-8-sig"), CODEC_UTF8
        except UnicodeDecodeError:
            text = raw.decode("cp1252")  # strict: raises on undefined bytes
            if any(
                (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in _TEXT_CONTROL_CHARS
                for ch in text
            ):
                return None, None  # control characters => binary junk
            return text, CODEC_CP1252
    except UnicodeDecodeError:
        return None, None


def _probe_compression_module(names):
    """Classify an optional HTTP-compression backend.

    Returns (state, module_name) where state is:
      "ok"     — importable and passes a compress→decompress round-trip
      "broken" — importable but the round-trip fails (the state that makes
                 aiohttp negotiate encodings it cannot actually decode)
      "absent" — not importable (aiohttp never advertises it; harmless)
    """
    for name in names:
        try:
            mod = importlib.import_module(name)
        except Exception:
            continue
        try:
            sample = b"alcove-compression-probe" * 4
            compress = getattr(mod, "compress", None)
            decompress = getattr(mod, "decompress", None)
            if callable(compress) and callable(decompress):
                ok = decompress(compress(sample)) == sample
                return ("ok" if ok else "broken"), name
            if hasattr(mod, "ZstdCompressor") and hasattr(mod, "ZstdDecompressor"):
                # zstandard/stdlib-style API (no module-level compress/decompress)
                obj = mod.ZstdDecompressor().decompressobj()
                out = obj.decompress(mod.ZstdCompressor().compress(sample))
                ok = (out + obj.flush()) == sample
                return ("ok" if ok else "broken"), name
            # Importable but no recognizable round-trip API — report presence
            # without claiming it is broken (avoids false warnings).
            return "present", name
        except Exception:
            return "broken", name
    return "absent", None


def compression_env_state():
    """Fingerprint of the runtime's HTTP compression environment for !diag.

    Never raises — every probe is exception-guarded so diagnostics cannot
    themselves take the bot down on a machine with exotic breakage.
    """
    brotli_state, brotli_name = _probe_compression_module(("brotli", "brotlicffi"))
    zstd_state, zstd_name = _probe_compression_module(
        ("compression.zstd", "backports.zstd", "zstandard")
    )
    try:
        import aiohttp
        aiohttp_ver = aiohttp.__version__
    except Exception:
        aiohttp_ver = "?"
    return {
        "brotli": brotli_state, "brotli_module": brotli_name,
        "zstd": zstd_state, "zstd_module": zstd_name,
        "aiohttp": aiohttp_ver,
    }


# Matches a leading Discord mention of a specific user id: <@123> or <@!123>.
_LEADING_MENTION_RE = re.compile(r"^\s*<@!?(\d+)>")


def strip_leading_bot_mention(content, bot_user_id):
    """If content starts with a Discord mention of bot_user_id, remove it.

    Returns the stripped content (with leading whitespace trimmed). If the
    leading mention does not target this bot, returns the original content
    unchanged (so a message addressing another bot is not mangled).
    """
    if not content or bot_user_id is None:
        return content
    m = _LEADING_MENTION_RE.match(content)
    if not m:
        return content
    if int(m.group(1)) != int(bot_user_id):
        return content
    return content[m.end():].lstrip()


BYTES_PER_TOKEN = 4

_channel_calibration = {}


def update_token_calibration(channel_key, prompt_bytes, actual_tokens, force=False):
    """Blend a bytes-per-token observation into the channel's running average.

    force=True REPLACES the average instead of blending (n reset to 1) —
    used by context-overflow self-heal, where the provider has just
    reported the exact token count for the failing payload and the
    running average may be polluted by prior bad samples.
    """
    if not channel_key or actual_tokens <= 0:
        return
    observed = prompt_bytes / actual_tokens
    if force or channel_key not in _channel_calibration:
        _channel_calibration[channel_key] = (observed, 1)
    else:
        avg, n = _channel_calibration[channel_key]
        new_n = n + 1
        new_avg = avg + (observed - avg) / new_n
        _channel_calibration[channel_key] = (new_avg, new_n)


def get_bytes_per_token(channel_key=None):
    if channel_key and channel_key in _channel_calibration:
        return _channel_calibration[channel_key][0]
    return BYTES_PER_TOKEN


def tokens_to_bytes(tokens, channel_key=None):
    return int(tokens * get_bytes_per_token(channel_key))


def bytes_to_tokens(byte_len, channel_key=None):
    return int(byte_len / get_bytes_per_token(channel_key))


def estimate_tokens(text, channel_key=None):
    if text is None:
        return 0
    return bytes_to_tokens(len(text.encode("utf-8")), channel_key=channel_key)


def tool_result_cap(token_budget, channel_key=None, clamp=False):
    """Max bytes of a single tool result (runcmd, readfile, readweb, ...) fed
    back to the model.

    - config.MAXIMIZE_AVAILABLE_CONTEXT on:  the full remaining budget.
    - off: the LARGER of config.TOOL_RESULT_MIN_BYTES (default 64 KiB) and
      config.TOOL_RESULT_BUDGET_FRACTION (default 15%) of the remaining budget.
    - token_budget None (unknown): the minimum.

    clamp=True additionally never returns more than the remaining budget —
    used by executors that must not overfill the context window. The final
    formatting backstop leaves it off so a momentarily tiny budget can't
    blank a result that its executor already sized correctly.
    """
    import config  # local import to avoid config circularity at module load
    min_bytes = int(getattr(config, "TOOL_RESULT_MIN_BYTES", 64 * 1024))
    fraction = float(getattr(config, "TOOL_RESULT_BUDGET_FRACTION", 0.15))
    if token_budget is None:
        return min_bytes
    budget_bytes = tokens_to_bytes(token_budget, channel_key=channel_key)
    if getattr(config, "MAXIMIZE_AVAILABLE_CONTEXT", False):
        return budget_bytes
    cap = max(min_bytes, int(budget_bytes * fraction))
    return min(cap, budget_bytes) if clamp else cap


def msg_tokens(msg, channel_key=None):
    c = msg.get("content", "")
    if isinstance(c, str):
        return estimate_tokens(c, channel_key=channel_key)
    if isinstance(c, list):
        total = 0
        for b in c:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "text":
                total += estimate_tokens(b.get("text", ""), channel_key=channel_key)
            elif btype == "image_url":
                url = b.get("image_url", {}).get("url", "")
                payload = url.split(",", 1)[1] if "," in url else url
                total += max(85, len(payload) // 1333)
            elif btype == "input_audio":
                data = b.get("input_audio", {}).get("data", "")
                total += max(100, len(data) // 1333)
        return total
    return 0


def msg_content_bytes(msg):
    """Content-only UTF-8 byte length of a message — the exact basis
    estimate_tokens/msg_tokens measure. Used for token-ratio calibration
    (see provider.chat_completion) so the calibrated bytes-per-token ratio
    is derived from the same byte counts the estimator uses, instead of
    JSON-serialized bytes (role labels, quotes, escaping) the estimator
    never sees. Text blocks only; multimodal payloads are excluded
    (calibration is gated to pure-text prompts anyway).
    """
    c = msg.get("content", "")
    if c is None:
        return 0
    if isinstance(c, str):
        return len(c.encode("utf-8"))
    if isinstance(c, list):
        total = 0
        for b in c:
            if isinstance(b, dict) and b.get("type") == "text":
                total += len(b.get("text", "").encode("utf-8"))
        return total
    return 0


def build_channel_key(guild_name, channel_name):
    return f"{guild_name.lower()}:::{channel_name.lower()}"


def build_dm_key(username):
    return f"dm:::{username.lower()}"


def parse_channel_key(channel_key):
    if not channel_key or ":::" not in channel_key:
        return None, None
    return channel_key.split(":::", 1)


# ── Response truncation marker ─────────────────────────────────────────────
# Appended by provider.py when finish_reason == "length" (the provider cut
# the reply at the output-token limit). It rides inside the content, so it
# reaches the Discord post, the DB-persisted history, and the model's own
# view of its previous reply on later turns. strip_truncation_marker()
# removes it for text-to-speech so the companion never says it aloud.
RESPONSE_TRUNCATED_MARKER = "\n\n*[⚠️ response truncated — output token limit reached]*"


def strip_truncation_marker(text):
    """Remove the truncation marker from text destined for text-to-speech."""
    if not isinstance(text, str) or RESPONSE_TRUNCATED_MARKER not in text:
        return text
    return text.replace(RESPONSE_TRUNCATED_MARKER, "").rstrip()


async def safe_send(channel, content, timeout=30, **kwargs):
    try:
        return await asyncio.wait_for(channel.send(content, **kwargs), timeout=timeout)
    except asyncio.TimeoutError:
        print(f"[safe_send] timed out ({timeout}s) to #{getattr(channel, 'name', '?')} "
              f"at {datetime.now():%H:%M:%S} -- gateway may be disconnected")
        return None
    except discord.HTTPException as e:
        # Rate limits (429), "cannot send an empty message" (400), size
        # rejections, Discord 5xx, etc. Returning None (like the timeout
        # path) keeps the caller alive instead of raising through it and
        # losing every remaining chunk of an otherwise complete reply.
        print(f"[safe_send] Discord HTTP error to #{getattr(channel, 'name', '?')} "
              f"at {datetime.now():%H:%M:%S}: {e}")
        return None


def _chunk_text(text, limit):
    if not text:
        return
    if len(text) <= limit:
        yield text
        return
    remaining = text
    while len(remaining) > limit:
        sp = remaining[:limit].rfind('\n')
        if sp == -1:
            sp = remaining[:limit].rfind(' ')
        # No break point found — or one sits at index 0 (chunk starts with
        # whitespace and has no other break within `limit` chars), which
        # would yield an EMPTY chunk that Discord rejects with a 400 and
        # (pre-fix) killed the whole reply. Hard-split at the limit instead.
        if sp <= 0:
            sp = limit
        yield remaining[:sp]
        remaining = remaining[sp:].lstrip()
    if remaining:
        yield remaining


async def safe_send_chunked(channel, text, limit=2000, timeout=30, **kwargs):
    first = True
    for chunk in _chunk_text(text, limit):
        if not first:
            kwargs.pop("reference", None)
        await safe_send(channel, chunk, timeout=timeout, **kwargs)
        first = False


async def send_spoilered_code_blocks(channel, text, header=None, limit=2000, timeout=30):
    if not text:
        return
    if header:
        await safe_send(channel, header, timeout=timeout)
    chunk_budget = limit - 11
    for chunk in _chunk_text(text, chunk_budget):
        await safe_send(channel, f"||```\n{chunk}\n```||", timeout=timeout)


def format_tool_results(tool_results, token_budget, channel_key=None):
    """
    Format unified tool_results dicts (from process_response) into the
    fenced "TOOL RESPONSES" block fed back into the LLM context and
    persisted to the database. Returns (tool_user_text, attached_image_urls).

    Results are grouped by type in a fixed order (runcmd, readfile, readweb,
    websearch, readimage, readskill, video, image, haptic, toolchain, directive_error) so output is stable regardless of the
    order the directives appeared in the response. readimage successes contribute
    image URLs to attached_image_urls for data-URI embedding by the caller.
    """

    result_lines = []
    # One shared cap for every text-returning tool (max of 64 KiB and 15% of
    # the remaining budget, or the full budget under MAXIMIZE_AVAILABLE_CONTEXT).
    runcmd_cap = readweb_cap = websearch_cap = tool_result_cap(token_budget, channel_key=channel_key)
    # readfile's executor already sized its output to the cap; the small
    # allowance keeps this backstop from clipping its header/continuation hint.
    readfile_cap = runcmd_cap + 2048
    attached_image_urls = []

    def _cap(text, cap):
        return text if len(text) <= cap else text[:cap] + "... (truncated)"

    for rtype in ("runcmd", "readfile", "readweb", "websearch", "readimage", "readskill", "video", "image", "haptic", "toolchain", "directive_error"):
        for r in tool_results:
            if r.get("type") != rtype:
                continue
            status = "SUCCESS" if r["success"] else "FAILED"
            if rtype == "runcmd":
                result_lines.append(f"$ {r['command']}\n[{status}]\n{_cap(r['output'], runcmd_cap)}")
            elif rtype == "readfile":
                result_lines.append(f"📄 {r['path']}\n[{status}]\n{_cap(r['output'], readfile_cap)}")
            elif rtype == "readweb":
                result_lines.append(f"🌐 {r['url']}\n[{status}]\n{_cap(r['output'], readweb_cap)}")
            elif rtype == "websearch":
                result_lines.append(f"🔍 {r['query']}\n[{status}]\n{_cap(r['output'], websearch_cap)}")
            elif rtype == "readimage":
                if r["success"]:
                    result_lines.append(f"🖼️ {r['source']}\n[SUCCESS]\n(image attached below)")
                    attached_image_urls.append(r["image_url"])
                else:
                    result_lines.append(f"🖼️ {r['source']}\n[FAILED]\n{r['error']}")
            elif rtype == "readskill":
                result_lines.append(f"📖 {r['path']}\n[{status}]\n{r['output']}")
            elif rtype == "video":
                if r["success"]:
                    result_lines.append(
                        f"🎬 Video generated: {r['path']}\n[SUCCESS]\n"
                        f"(Video already delivered to the user above — do NOT "
                        f"re-attach or re-post it. Use this path only as input "
                        f"for further processing, e.g. runcmd/ffmpeg.)"
                    )
                else:
                    result_lines.append(f"🎬 Video generation\n[FAILED]\n{r.get('error') or 'unknown error'}")
            elif rtype == "image":
                if r["success"]:
                    result_lines.append(
                        f"🎨 Image generated: {r['path']}\n[SUCCESS]\n"
                        f"(Image already delivered to the user above — do NOT "
                        f"re-attach or re-post it. Use this path only as input "
                        f"for further steps, e.g. <createimage source=\"...\"> "
                        f"or <createvideo source=\"...\"> to build on it, "
                        f"<readimage> to view it, or <runcmd> to process it.)"
                    )
                else:
                    result_lines.append(f"🎨 Image generation\n[FAILED]\n{r.get('error') or 'unknown error'}")
            elif rtype == "toolchain":
                note = (r.get("note") or "").strip()
                result_lines.append(
                    "⛓️ Tool chain active\n[SUCCESS]\n"
                    + (f"Plan: {note}\n" if note else "")
                    + "(Multi-step request acknowledged. Review the results above, then "
                    "continue with the next step's tool call(s). When every step is "
                    "done, reply with plain text and no tool calls.)"
                )
            elif rtype == "directive_error":
                # Unparseable directive opening tag: nothing ran. The output
                # carries the received tag and the corrected-syntax hint.
                result_lines.append(f"⚠️ <{r.get('tag', '?')}> directive could not be parsed\n[FAILED]\n{r['output']}")
            elif rtype == "haptic":
                # Haptic outputs are small by design (status lines or the
                # device roster) — no cap needed.
                result_lines.append(
                    f"💠 {r.get('action', 'haptic')}\n[{status}]\n{r['output']}"
                )

    results_summary = "\n\n".join(result_lines)
    tool_user_text = f"{begin('TOOL RESPONSES')}\n\n{results_summary}\n{end('TOOL RESPONSES')}"
    return tool_user_text, attached_image_urls


def tool_limit_notice(max_rounds):
    """Tool-round limit notice shared across delivery modes.

    It is appended AFTER the formatted results of the final executed round, so it
    must describe reality: the tool calls in the model's last reply WERE executed
    (their results are in the same message), and no further calls will run.
    """
    return (
        f"Alcove Notice: Tool-call limit reached: you've used your {max_rounds} tool rounds "
        f"for this request. The tool calls in your last reply WERE executed and their results "
        f"are shown above. No further tool calls will be executed for this request, so do not "
        f"emit any more tool directives. Please explain to your user that you've hit the tool "
        f"round limit, give them a concise update on what progress you've made so far and what "
        f"you believe is left to do if they wish to continue (all they have to do is ask)."
    )


# Tool-result types whose success means the media was already delivered to
# the user in this turn (posted to Discord during process_response) — a
# follow-up "summary" LLM round would only narrate the delivery.
SUMMARY_SKIP_TOOL_TYPES = ("image", "video")


def should_skip_summary_round(tool_results, tool_round):
    """
    Decide whether a tool-round loop should SKIP its follow-up ("summary")
    LLM call. True only when ALL of the following hold:
      - it is the FIRST tool round (the model's response contained exactly
        one tool call — later rounds mean a chain/retry is in progress and
        still gets its confirmation round),
      - there is exactly ONE tool result,
      - it is a successful image/video creation (SUMMARY_SKIP_TOOL_TYPES).
    The media is already posted to Discord, and the caller has still
    recorded the tool output into the conversation/DB, so the only thing a
    summary round would add is restating the delivery.
    Never skips when the model declared a multi-step request with a
    <toolchain> directive (a "toolchain" tool result is present): the media
    is only step one and the loop must keep going.
    Never skips on failure — the summary round is the model's error-recovery
    channel. Never skips when other tool types ran or when 2+ media files
    were created in one response (the model gets a round to wrap up).
    """
    if any(r.get("type") == "toolchain" for r in tool_results):
        return False
    return (
        tool_round == 1
        and len(tool_results) == 1
        and tool_results[0].get("type") in SUMMARY_SKIP_TOOL_TYPES
        and tool_results[0].get("success") is True
    )
