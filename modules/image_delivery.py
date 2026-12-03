# ============================================
# Alcove — image_delivery.py
# Image delivery: local save + Discord post
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import base64
import io
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

import aiohttp
import discord

import config
from .utils import HTTP_PIN

_PROJECT_ROOT = Path(__file__).parent.parent

# Extensions deliver_image may save — matches the set <readimage> and the
# createimage/createvideo source resolution can read back, so saved files
# are always reusable as inputs for further tool steps.
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def _slugify(text, max_len=40):
    """Make a filesystem-safe slug from prompt text."""
    slug = re.sub(r"[^\w\s-]", "", text or "image").strip().lower()
    slug = re.sub(r"[-\s]+", "-", slug)
    return slug[:max_len] or "image"


def _resolve_image_dir():
    """Resolve the output directory for saved images."""
    configured = getattr(config, "IMAGE_OUTPUT_DIR", "")
    if configured and str(configured).strip():
        return Path(configured)
    return _PROJECT_ROOT / "output" / "images"


def _ext_for(result, image_bytes):
    """Pick a save extension for a generated image. Prefer the URL path's
    extension (url results), then sniff magic bytes, then fall back to .png."""
    if result.get("type") == "url":
        path_part = unquote(urlsplit(result["url"]).path)
        ext = os.path.splitext(path_part)[1].lower()
        if ext in _IMAGE_EXTS:
            return ext
    if image_bytes[:8].startswith(b"\x89PNG"):
        return ".png"
    if image_bytes[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if image_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return ".webp"
    return ".png"


def _save_local(image_bytes, slug, ext):
    """Save image bytes to output/images/<timestamp>_<slug><ext>. Never overwrites."""
    out_dir = _resolve_image_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"{ts}_{slug}{ext}"
    path = out_dir / name
    # Avoid clobbering if two land in the same second
    i = 1
    while path.exists():
        path = out_dir / f"{ts}_{slug}_{i}{ext}"
        i += 1
    with open(path, "wb") as f:
        f.write(image_bytes)
    return path


async def _fetch_url_bytes(url, headers=None):
    """Download bytes from a URL (120s timeout).
    The Accept-Encoding pin is always merged in so downloads never negotiate
    encodings this environment can't decode (broken brotli class of failures).
    Returns (bytes, content_type) or raises.
    """
    merged = dict(headers or {})
    merged.update(HTTP_PIN)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
        async with session.get(url, headers=merged) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            content_type = resp.headers.get("Content-Type", "") or ""
            return await resp.read(), content_type


def _fmt_size(n):
    """Human-readable byte size."""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


async def deliver_image(channel, result, prompt_slug, send_func=None):
    """
    Deliver a generated image to Discord. Always saves a local copy to the
    configured image output directory (retained for IMAGE_RETENTION_DAYS).

    result = {"type":"base64","data":...} | {"type":"url","url":...} | {"type":"error","text":...}

    Returns the local Path the image was saved to, or None if no local copy
    exists (generation/retrieval failure or local save failure).
    """
    if send_func is None:
        send_func = channel.send

    # Error — pass through
    if result is None:
        await send_func("*No response from image model. Check console for details.*")
        return None
    if result.get("type") == "error":
        await send_func(result.get("text", "*Image generation failed.*"))
        return None

    # Resolve image bytes + how to display them in Discord
    display_file = None
    display_url = None
    try:
        if result["type"] == "base64":
            image_bytes = base64.b64decode(result["data"])
            if not image_bytes:
                await send_func("*Image model returned empty data.*")
                return None
            display_file = True
        elif result["type"] == "url":
            url = result["url"]
            try:
                image_bytes, content_type = await _fetch_url_bytes(url)
            except Exception as e:
                # Download failed for the local save — still show the user
                # the hosted URL (mirrors the old send_image_result behavior)
                # but no local copy exists.
                await send_func(url)
                await send_func(f"*⚠️ Failed to save image locally: {e}*")
                return None
            if not image_bytes:
                await send_func("*Image model returned empty data.*")
                return None
            display_url = url
        else:
            await send_func(f"*Unexpected image result type: {result.get('type')}*")
            return None
    except Exception as e:
        await send_func(f"*Failed to retrieve image data: {e}*")
        return None

    # Always save locally
    slug = _slugify(prompt_slug)
    ext = _ext_for(result, image_bytes)
    local_path = None
    try:
        local_path = _save_local(image_bytes, slug, ext)
        print(f"🎨 image saved locally: {local_path} ({_fmt_size(len(image_bytes))})")
    except Exception as e:
        print(f"⚠️ Failed to save image locally: {e}")

    # Post to Discord — file upload for base64 results, raw URL for url
    # results (so Discord unfurls/renders the hosted image).
    posted = False
    try:
        if display_file:
            file = discord.File(io.BytesIO(image_bytes), filename="image.png")
            await send_func(file=file)
        else:
            await send_func(display_url)
        posted = True
    except Exception as e:
        print(f"⚠️ Image Discord post failed ({_fmt_size(len(image_bytes))}): {e}")
        await send_func(f"*⚠️ Failed to post image to Discord: {e}*")

    if local_path:
        await send_func(
            f"*💾 Saved to output directory: `{local_path.name}` in `{local_path.parent}` "
            f"(retained for {getattr(config, 'IMAGE_RETENTION_DAYS', 7)} days)*"
        )
    elif posted:
        await send_func("*⚠️ No local copy was saved — the image is only available at the URL above.*")
    return local_path
