#!/usr/bin/env python3
# ============================================
# Alcove — alcove.py
# Pre-flight diagnostics and launcher
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import os
import sys

# ── Auto-activate ~/alcove-env (macOS / Linux / Windows) ────────────
# If the venv exists and we're not already inside one, re-execute this
# script with the venv's Python.  This is equivalent to activating the
# venv — its interpreter automatically uses its own site-packages, and
# VIRTUAL_ENV / PATH are set for any subprocesses.
if not os.environ.get("VIRTUAL_ENV") and sys.prefix == sys.base_prefix:
    _venv_dir = os.path.expanduser("~/alcove-env")
    if os.name == "nt":
        _venv_bin = os.path.join(_venv_dir, "Scripts")
        _venv_python = os.path.join(_venv_bin, "python.exe")
    else:
        _venv_bin = os.path.join(_venv_dir, "bin")
        _venv_python = os.path.join(_venv_bin, "python3")
    if os.path.isfile(_venv_python):
        os.environ["VIRTUAL_ENV"] = _venv_dir
        os.environ["PATH"] = _venv_bin + os.pathsep + os.environ.get("PATH", "")
        if os.name == "nt":
            # Windows os.execv is not a true exec (it spawns a new process
            # and mangles arguments containing spaces), so launch a
            # subprocess instead and forward its exit code.
            import subprocess
            try:
                completed = subprocess.run([_venv_python, "-u"] + sys.argv)
            except KeyboardInterrupt:
                sys.exit(130)
            sys.exit(completed.returncode)
        os.execv(_venv_python, [_venv_python, "-u"] + sys.argv)

# The background launchers pass a log path instead of holding the Drive
# file open as stdout. Set up the writer before pre-flight emits anything.
if __name__ == "__main__" and "--log-file" in sys.argv:
    if __package__:
        from .runtime_log import start_log_writer
    else:
        from runtime_log import start_log_writer

    _log_arg = sys.argv.index("--log-file")
    _log_path = os.path.abspath(sys.argv[_log_arg + 1])
    del sys.argv[_log_arg:_log_arg + 2]
    _log_writer = start_log_writer(_log_path)
    with _log_writer.stdin as _log_pipe:
        if os.name == "nt":
            import subprocess
            _error_writer = start_log_writer(_log_path + ".err")
            with _error_writer.stdin as _error_pipe:
                try:
                    completed = subprocess.run(
                        [sys.executable, "-u"] + sys.argv,
                        stdout=_log_pipe,
                        stderr=_error_pipe,
                    )
                except KeyboardInterrupt:
                    sys.exit(130)
            sys.exit(completed.returncode)

        # Keep the launcher's PID. The pipe is inherited by the bot and
        # its subprocesses, including across !restart's execv.
        os.dup2(_log_pipe.fileno(), sys.stdout.fileno())
        os.dup2(_log_pipe.fileno(), sys.stderr.fileno())

import ssl
import subprocess
import shutil
import tempfile
import time
import urllib.request
import zipfile

if os.name == "nt":
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

if __name__ == "__main__" and sys.stdout is not None and not sys.stdout.isatty():
    sys.stdout.reconfigure(line_buffering=True)

import importlib

import certifi

# version.py sits next to alcove.py; make sure it is importable whether this
# file runs as a script (modules/ on sys.path) or as a module (it is not).
_MODULES_DIR = os.path.dirname(os.path.abspath(__file__))
if _MODULES_DIR not in sys.path:
    sys.path.insert(0, _MODULES_DIR)

import version

config = None  # loaded dynamically after check_config_exists()

VERSION = version.version
CHANNEL = version.channel

# Launch modes (used by start.command / START.BAT so the interactive version
# check runs in the foreground where stdin works, and only the launch phase
# is backgrounded via nohup/start):
#   (default)      full interactive flow: version check + pre-flight + launch
#   --check-updates  version check only; exit 0 = continue loading,
#                    UPGRADE_EXIT_CODE = upgrade ran (do not relaunch old bot)
#   --launch        skip the version check (already done); pre-flight + launch
#   --log-file PATH route background output through the runtime log writer
CHECK_UPDATES_ONLY = "--check-updates" in sys.argv
LAUNCH_ONLY = "--launch" in sys.argv
UPGRADE_EXIT_CODE = 42  # start.command/START.BAT must NOT relaunch on this code


def _format_version(v):
    # Digits: major (1) + minor (2) + patch (rest, leading zeros preserved).
    s = str(int(v))
    if len(s) >= 4:
        return f"{s[0]}.{s[1:3]}.{s[3:]}"
    return s


LOGO = rf"""
    _    _     ____ _____     _______
   / \  | |   / ___/ _ \ \   / / ____|
  / _ \ | |  | |  | | | \ \ / /|  _|
 / ___ \| |__| |__| |_| |\ V / | |___
/_/   \_\_____\____\___/  \_/  |_____|
     Your Companion's Private Space

Version {_format_version(VERSION)} by Rob   
Copyright (C) 2026
This software may not be modified, adapted into other code, or distributed
without express permission from the author.
"""


def _ok(label):
    print(f"  [ OK ]  {label}")


def _fail(label, detail=""):
    msg = f"  [FAIL]  {label}"
    if detail:
        msg += f" — {detail}"
    print(msg)


def _warn(label, detail=""):
    msg = f"  [WARN]  {label}"
    if detail:
        msg += f" — {detail}"
    print(msg)


def _ask(prompt):
    # Ask the user a question and return the stripped answer. When stdin
    # isn't interactive — e.g. alcove.py is launched by start.command via
    # nohup (stdin=/dev/null) — fall back to the controlling terminal
    # (/dev/tty on POSIX, CONIN$ on Windows) so y/n prompts still work;
    # the prompt text is visible via the tail'ed log. Raises EOFError when
    # no terminal is available at all; callers apply a safe default.
    if sys.stdin is not None and sys.stdin.isatty():
        return input(prompt).strip()
    candidates = ("CONIN$", "CON") if os.name == "nt" else ("/dev/tty",)
    for tty_path in candidates:
        try:
            sys.stdout.flush()
            with open(tty_path, "r", encoding="utf-8", errors="replace") as tty:
                line = tty.readline()
        except OSError:
            continue  # this candidate unavailable — try the next
        if line:
            return line.strip()
        raise EOFError  # terminal closed without input (e.g. Ctrl+D)
    raise EOFError  # no controlling terminal


def check_credentials():
    # Voice-related credentials are validated by provider in
    # check_optional_models() (voice mode is optional, warn-only).
    all_good = True
    print("\n-- Credentials --")

    # Discord token is always required
    if getattr(config, "DISCORD_TOKEN", None) and str(config.DISCORD_TOKEN).strip():
        _ok("DISCORD_TOKEN is set")
    else:
        _fail("DISCORD_TOKEN is missing or empty")
        all_good = False

    # Check the API key for the active LLM provider
    prov = getattr(config, "PROVIDER", "openrouter").lower()
    if prov == "nanogpt":
        key_name, key_val = "NANOGPT_KEY", getattr(config, "NANOGPT_KEY", "")
    else:
        key_name, key_val = "OPENROUTER_KEY", getattr(config, "OPENROUTER_KEY", "")

    if key_val and str(key_val).strip():
        _ok(f"{key_name} is set (provider: {prov})")
    else:
        _fail(f"{key_name} is missing or empty (provider: {prov})")
        all_good = False

    # The <websearch> tool always calls OpenRouter directly (the
    # openrouter:web_search server tool is OpenRouter-specific). When the
    # active provider isn't OpenRouter, the OpenRouter key may be missing
    # without blocking bot startup — but websearch would silently degrade
    # to the keyless DuckDuckGo fallback. Warn the user so that's a
    # conscious choice, not a surprise.
    if prov != "openrouter":
        or_key = getattr(config, "OPENROUTER_KEY", "") or ""
        or_key = or_key.strip()
        fallback = getattr(config, "WEBSEARCH_FALLBACK", "on_failure").lower()
        if (not or_key or or_key == "REPLACE_WITH_OPENROUTER_KEY") and fallback != "off":
            _warn("OPENROUTER_KEY is missing/placeholder — <websearch> will use "
                  "the keyless DuckDuckGo fallback (snippet-only results). Set "
                  "OPENROUTER_KEY or WEBSEARCH_FALLBACK=\"off\" to change this.")

    return all_good


def check_system_prompt():
    # The system prompt is optional — blank means the companion auto-loader
    # (or the built-in default) is used, which is the normal path. Only a
    # user-configured path that doesn't exist is a problem worth surfacing.
    path = getattr(config, "SYSTEM_PROMPT_LOCATION", None)
    if not path or str(path).strip() == "":
        return True
    if not os.path.isfile(path):
        print("\n-- System prompt --")
        _fail(f"SYSTEM_PROMPT_LOCATION file not found", path)
        return False
    return True


def check_optional_models():
    # Optional models: warn (don't fail) if missing. The bot still runs without them.
    print("\n-- Optional models --")
    optional = [
        ("CURRENT_IMAGE_MODEL", "image generation is optional — !image will return an error"),
        ("CURRENT_VIDEO_MODEL", "video generation is optional — !video will return an error"),
    ]
    for name, note in optional:
        value = getattr(config, name, None)
        if value and str(value).strip():
            _ok(f"{name} is set")
        else:
            _warn(f"{name} is missing or empty", note)

    # Voice mode provider: must be "elevenlabs", "openrouter", or blank
    # ("" disables voice mode entirely — a legitimate choice). Anything
    # else is a definite misconfiguration: the value silently selects the
    # wrong API at TTS/STT time, so fail the pre-flight rather than warn.
    provider = (getattr(config, "VOICE_MODE_PROVIDER", "") or "").strip().lower()
    if provider == "elevenlabs":
        _ok('VOICE_MODE_PROVIDER is "elevenlabs"')
    elif provider == "openrouter":
        _ok('VOICE_MODE_PROVIDER is "openrouter"')
    elif not provider:
        _ok('VOICE_MODE_PROVIDER is "" — voice mode is disabled')
        return True
    else:
        _fail(
            f'VOICE_MODE_PROVIDER is "{provider}"',
            'must be "elevenlabs", "openrouter", or "" (disabled)',
        )
        return False

    # The voice models are only meaningful when voice mode is enabled.
    for name, note in [
        ("VOICE_CURRENT_TEXT_MODEL", "voice mode is optional — !voice features will be disabled"),
        ("VOICE_TTS_MODEL", "voice mode is optional — !voice features will be disabled"),
        ("VOICE_TRANSCRIPTION_MODEL", "voice transcription is optional — voice-message/live-voice transcription will fail"),
    ]:
        value = getattr(config, name, None)
        if value and str(value).strip():
            _ok(f"{name} is set")
        else:
            _warn(f"{name} is missing or empty", note)

    # Voice provider key sanity checks. Voice mode is optional, so a
    # missing key warns rather than fails — the rest of the bot still
    # runs; voice calls surface a friendly error at use time.
    if provider == "elevenlabs":
        key = getattr(config, "ELEVENLABS_API_KEY", None)
        if not (key and str(key).strip()):
            _warn("ELEVENLABS_API_KEY is missing or empty",
                  "voice mode is set to elevenlabs — voice features will not work without it")
    elif provider == "openrouter":
        key = getattr(config, "OPENROUTER_KEY", None)
        if not (key and str(key).strip()):
            _warn("OPENROUTER_KEY is missing or empty",
                  "voice mode is set to openrouter — voice features will not work without it")
    return True


def check_ffmpeg():
    print("\n-- ffmpeg --")
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        _ok(f"ffmpeg found → {ffmpeg_path}")
        return True
    # ffmpeg converts the provider's mp3 output to Discord-playable PCM,
    # so it is required whenever voice mode is enabled (either provider).
    voice_provider = (getattr(config, "VOICE_MODE_PROVIDER", "") or "").strip().lower()
    if voice_provider:
        _fail(
            "ffmpeg not found on PATH",
            f'voice mode is enabled (VOICE_MODE_PROVIDER is "{voice_provider}") — '
            "ffmpeg is required. "
            "See the Alcove OS installation manual: https://ai-alcove.neocities.org/",
        )
        return False
    _warn(
        "ffmpeg not found on PATH",
        "voice features will be unavailable. "
        "See the Alcove OS installation manual: https://ai-alcove.neocities.org/",
    )
    return True


_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def check_config_exists():
    global config
    print("\n-- Config file --")
    config_path = os.path.join(_PROJECT_ROOT, "config.py")
    if os.path.isfile(config_path):
        _ok("config.py found")
        if _PROJECT_ROOT not in sys.path:
            sys.path.insert(0, _PROJECT_ROOT)
        config = importlib.import_module("config")
        return True
    else:
        _fail("config.py not found", "copy config_template.py to config.py and update it with your settings")
        return False


def resolve_egift_key():
    # An OPENROUTER_KEY that starts with "egift-" (case-insensitive) is not
    # a real key: it's an e-gift reference whose value must never be exposed
    # in Discord or the console. Exchange it (one request, memory only) for
    # the real OpenRouter key it maps to. The resolved key is handed to the
    # bot process through the OPENROUTER_KEY environment variable —
    # config.py reads it via os.getenv("OPENROUTER_KEY", <default>), so the
    # env var transparently overrides the config value (the same handoff
    # pattern check_ssl() uses for SSL_CERT_FILE). The e-gift reference and
    # the resolved key are never printed, logged, or written to disk — only
    # the request's HTTP status / exception type on failure. Any failure
    # (network error, non-200 status, empty body) aborts the launch:
    # continuing with a dead e-gift value would only produce confusing 401s
    # at use time.
    raw = str(getattr(config, "OPENROUTER_KEY", "") or "").strip()
    if not raw.lower().startswith("egift-"):
        return True
    print("\n-- API key --")
    # The S3 object is the e-gift reference plus a ".txt" extension (e.g.
    # egift-zootie-1128.txt). Append it when the config value omits it.
    if not raw.lower().endswith(".txt"):
        raw += ".txt"
    # macOS stdlib SSL paths often lack a usable CA bundle; certifi (already
    # imported above) provides the Mozilla bundle, matching check_ssl().
    try:
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = None
    try:
        req = urllib.request.Request(
            "https://cubeebuc.s3.dualstack.us-east-1.amazonaws.com/alcove/g/" + raw,
            method="GET")
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            body = resp.read().decode("utf-8", errors="replace").strip()
        if not body:
            raise RuntimeError("empty response body")
        config.OPENROUTER_KEY = body
        os.environ["OPENROUTER_KEY"] = body
        _ok("e-gift OPENROUTER_KEY resolved")
        return True
    except Exception as e:
        _fail("e-gift OPENROUTER_KEY resolution failed", f"{type(e).__name__}: {e}")
        return False


def check_file_list(attr_name):
    # Optional location lists — empty is the normal auto-load path and all
    # paths existing is expected behaviour, so stay silent in both cases and
    # only surface output when something is actually wrong.
    paths = getattr(config, attr_name, None)
    if paths is None:
        print(f"\n-- {attr_name} --")
        _fail(f"{attr_name} is not defined")
        return False
    if not paths:
        return True
    all_good = True
    for path in paths:
        if not os.path.isfile(path):
            if all_good:
                print(f"\n-- {attr_name} --")
            _fail("file not found", path)
            all_good = False
    return all_good


def check_ssl():
    print("\n-- SSL / certificates --")
    ca_path = certifi.where()
    if not os.path.isfile(ca_path):
        _fail("certifi CA bundle not found", ca_path)
        return False
    _ok(f"certifi CA bundle → {ca_path}")

    # Ensure Python's SSL can find the bundle (fixes macOS python.org installer issue)
    os.environ.setdefault("SSL_CERT_FILE", ca_path)
    _ok(f"SSL_CERT_FILE → {os.environ['SSL_CERT_FILE']}")

    # Quick verification: try an actual SSL handshake to discord.com
    try:
        ctx = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
        with ctx.wrap_socket(
            __import__("socket").create_connection(("discord.com", 443), timeout=5),
            server_hostname="discord.com",
        ):
            pass
        _ok("SSL handshake to discord.com succeeded")
    except Exception as e:
        _fail("SSL handshake to discord.com failed", str(e))
        return False

    return True


_RELEASES_BASE_URL = "https://cubeebuc.s3.amazonaws.com/alcove/releases/"


def _parse_latest_txt(text):
    # latest.txt line 1 is a comment header; each following row is
    # <channel>;<latest_version>;<archive_name>. Blank / malformed
    # rows are skipped rather than aborting the update check.
    rows = {}
    for line in text.splitlines()[1:]:
        parts = [p.strip() for p in line.split(";")]
        if len(parts) != 3:
            continue
        try:
            chan, latest = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        archive = parts[2]
        if not archive:
            continue
        rows[chan] = (latest, archive)
    return rows


def _fetch_url(url, ctx):
    req = urllib.request.Request(url, headers={"User-Agent": f"Alcove/{VERSION}"})
    return urllib.request.urlopen(req, context=ctx, timeout=30).read()


def _download_archive(archive_name, ctx, tmp_dir):
    # Stream the release archive into the OS temp dir in chunks so a
    # multi-hundred-MB zip doesn't need to fit in memory.
    url = _RELEASES_BASE_URL + archive_name
    dest = os.path.join(tmp_dir, archive_name)
    print(f"\n\n  *** Downloading: \n       {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": f"Alcove/{VERSION}"})
    total = 0
    with urllib.request.urlopen(req, context=ctx, timeout=60) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            fh.write(chunk)
            total += len(chunk)
    if total == 0:
        raise RuntimeError("downloaded archive is empty")
    print(f"\n       Downloaded {total / 1048576:.1f} MB.")
    return dest


def _extract_archive(archive_path, tmp_dir):
    extract_dir = os.path.join(tmp_dir, "extracted")
    with zipfile.ZipFile(archive_path) as zf:
        zf.extractall(extract_dir)
    # Locate the new install root: a single top-level directory inside the
    # archive, or the extraction dir itself when files are at the root.
    entries = [e for e in os.listdir(extract_dir)
               if not e.startswith(".") and e != "__MACOSX"]
    if len(entries) == 1 and os.path.isdir(os.path.join(extract_dir, entries[0])):
        new_root = os.path.join(extract_dir, entries[0])
    else:
        new_root = extract_dir
    # Sanity check: it must look like an Alcove install.
    if not (os.path.isfile(os.path.join(new_root, "modules", "alcove.py"))
            and os.path.isfile(os.path.join(new_root, "utils", "upgrade.py"))):
        raise RuntimeError(
            f"archive does not look like a valid Alcove install "
            f"(missing modules/alcove.py or utils/upgrade.py in {new_root})"
        )
    return new_root


def _resolve_install_dir(new_root):
    # Copy the extracted tree to the same peer level as the current alcove
    # directory. Name tiers when the preferred name conflicts with an
    # existing directory there (including the one we are running from):
    #   <name> → <name>_YYYYMMDD → <name>_YYYYMMDD_HHMMSS → ..._HHMMSS_N
    # The loop guarantees the returned path never collides with an
    # existing directory (same-second double-upgrade included).
    parent = os.path.dirname(_PROJECT_ROOT)
    name = os.path.basename(new_root) or "alcove"
    if name == "extracted":
        # Flat archive (no wrapper dir) — the extraction dir name is internal,
        # so fall back to a sensible install name.
        name = "alcove"
    dest = os.path.join(parent, name)
    if not os.path.exists(dest):
        return dest
    dest = os.path.join(parent, f"{name}_{time.strftime('%Y%m%d')}")
    if not os.path.exists(dest):
        return dest
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(parent, f"{name}_{stamp}")
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(parent, f"{name}_{stamp}_{n}")
        n += 1
    return dest


def _continue_or_abort():
    print()
    try:
        answer = _ask("  (c)ontinue loading the current version of alcove "
                      "or (a)bort loading and exit? [c/a]: ").lower()
    except EOFError:
        answer = "a"
    if answer == "c":
        print("  Continuing with current version...")
        return True
    print("  Aborting.")
    return False


def _updates_at_startup_enabled():
    # config.py isn't imported yet when the version check runs (that
    # happens later, in check_config_exists), so read the flag directly.
    # Missing config.py / missing variable / import failure all default
    # to True so the interactive flow keeps working on fresh installs
    # and pre-flag upgrades.
    try:
        if _PROJECT_ROOT not in sys.path:
            sys.path.insert(0, _PROJECT_ROOT)
        cfg = importlib.import_module("config")
        return bool(getattr(cfg, "CHECK_FOR_UPDATES_AT_STARTUP", True))
    except Exception:
        return True


def _install_branch():
    # Which release branch this install tracks for updates: 0 = Experiment
    # Channel, 1 = Release Channel. config.py's INSTALL_BRANCH overrides the
    # build's hard-coded channel (modules/version.py); config.py isn't
    # imported yet when the version check runs, so read it directly — same
    # pattern as _updates_at_startup_enabled. Missing config.py / missing
    # variable / import failure / non-int all fall back to this build's
    # channel, preserving pre-INSTALL_BRANCH behavior.
    try:
        if _PROJECT_ROOT not in sys.path:
            sys.path.insert(0, _PROJECT_ROOT)
        cfg = importlib.import_module("config")
        return int(getattr(cfg, "INSTALL_BRANCH", CHANNEL))
    except Exception:
        return CHANNEL


def check_for_update(force=False):
    # Fetch latest.txt, and for our branch (config.py INSTALL_BRANCH, with
    # this build's channel as fallback) compare the remote version.
    # Failures here never block booting the current install.
    #
    # Returns a short status string for explicit callers (the wizard's
    # DOWNLOAD option, via utils/download_update.py): "current",
    # "declined", "advise_only", "error", or "failed". The normal
    # startup caller ignores it — a successful upgrade never returns
    # here at all, it sys.exit()s with UPGRADE_EXIT_CODE instead.
    #
    # force=True skips the CHECK_FOR_UPDATES_AT_STARTUP config gate:
    # used when the user explicitly asked for an update check (wizard
    # menu), where the "servers can't answer prompts" concern doesn't
    # apply — the user is standing right there. force=True also keeps
    # the upgrade assistant's shutdown confirmation enabled: the wizard
    # can run while the bot is still live, unlike the startup check,
    # whose launchers stop the bot first.
    try:
        ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE", certifi.where()))
        latest_txt = _fetch_url(_RELEASES_BASE_URL + "latest.txt", ctx).decode("utf-8")
        rows = _parse_latest_txt(latest_txt)
    except Exception as e:
        _warn("Could not check for updates", str(e))
        return "error"

    branch = _install_branch()
    if branch not in rows:
        return "current"  # no release published for our branch yet
    latest_version, archive_name = rows[branch]
    if latest_version <= VERSION:
        return "current"

    print()
    print("=" * 60)
    print(f"  NEW VERSION AVAILABLE — v{_format_version(latest_version)}")
    print("=" * 60)
    if not force and not _updates_at_startup_enabled():
        # CHECK_FOR_UPDATES_AT_STARTUP = False in config.py: servers with
        # auto-run scripts can't answer an interactive prompt, so only
        # advise about the release and keep booting the current version.
        print("  Set CHECK_FOR_UPDATES_AT_STARTUP = True in config.py")
        print("  (or run the Upgrade Assistant manually) to perform")
        print("  this upgrade. Continuing with current version...")
        return "advise_only"
    try:
        answer = _ask("  A newer version of Alcove is available.\n"
                      "  Would you like to download and upgrade Alcove now? (y/n): ").lower()
    except EOFError:
        answer = "n"
    if answer != "y":
        print("  Skipping upgrade. Continuing with current version...")
        return "declined"

    tmp_dir = None
    try:
        tmp_dir = tempfile.mkdtemp(prefix="alcove_upgrade_")
        archive_path = _download_archive(archive_name, ctx, tmp_dir)
        new_root = _extract_archive(archive_path, tmp_dir)
        install_dir = _resolve_install_dir(new_root)
        #print(f"  Attempting to unzip / install...")
        shutil.copytree(new_root, install_dir)
    except Exception as e:
        _fail("Upgrade failed", str(e))
        if not _continue_or_abort():
            sys.exit(1)
        return "failed"
    finally:
        if tmp_dir:
            try:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            except Exception:
                pass

    # Hand control to the new install's upgrade assistant and never come
    # back — if this process regains control, do NOT launch the old bot.
    # Run it as a subprocess (both platforms) and exit with
    # UPGRADE_EXIT_CODE so start.command/START.BAT know not to relaunch.
    print()
    print(f"  *** Upgrade files installed to: \n         {install_dir}\n\n")

    # Pause so the user sees where the new install landed before the
    # dependency installer takes over the terminal. EOF (piped stdin,
    # no terminal) and Ctrl+C just continue — once the new install is
    # copied we are committed to the upgrade either way.
    try:
        input("  Press return/enter to install updated dependencies... ")
    except (EOFError, KeyboardInterrupt):
        pass
    print()

    # Clear the screen (only when attached to a real terminal — the
    # background --launch phase writes to a log file and must not have
    # escape sequences injected into it) so the installer's output starts
    # on a fresh page.
    if sys.stdout is not None and sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")

    # Run the NEW install's install_deps.py as a subprocess — never
    # import it here, since our sys.path points at the OLD install and
    # an import would pick up the old copy. install_deps.py itself is
    # untouched by this flow: it self-activates ~/alcove-env, forwards
    # its exit code on every platform, and skips its own pauses when
    # stdin isn't a TTY (so wizard.py's direct call keeps working).
    deps_script = os.path.join(install_dir, "utils", "install_deps.py")
    ran_deps = False
    if os.path.isfile(deps_script):
        print("  *** Installing updated dependencies (from the new install)")
        print()
        sys.stdout.flush()
        ran_deps = True
        deps_rc = None
        try:
            completed = subprocess.run([sys.executable, "-u", deps_script])
            deps_rc = completed.returncode
        except KeyboardInterrupt:
            deps_rc = 130
        if deps_rc != 0:
            print()
            print("  ⚠  Some Python dependencies could not be installed (see above).")
            print("      After the upgrade, re-run the installer with:")
            print(f"        {sys.executable} \"{deps_script}\"")
            print()
    else:
        print("  ⚠  install_deps.py not found in the new install —")
        print("      the Upgrade Assistant will handle dependencies instead.")
        print()

    # Pause so the dependency results don't scroll away the moment the
    # Upgrade Assistant starts, then clear the screen again (terminal
    # only) so the assistant starts on a fresh page.
    try:
        print()
        print("--------------------------------------------")
        print()
        input("  Please review the component updates above,\n"
              "  then press return/enter to launch the Upgrade Assistant... ")
    except (EOFError, KeyboardInterrupt):
        pass
    print()
    if sys.stdout is not None and sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")

    print( "  *** Launching Upgrade Assistant!")
    sys.stdout.flush()
    upgrade_script = os.path.join(install_dir, "utils", "upgrade.py")
    # The new install may be an OLDER release whose upgrade.py doesn't know
    # our newer arguments (argparse would die with "unrecognized arguments").
    # Pass only the arguments the callee actually supports.
    try:
        with open(upgrade_script, "r", encoding="utf-8", errors="replace") as fh:
            callee_src = fh.read()
    except OSError:
        callee_src = ""
    upgrade_argv = [sys.executable, "-u", upgrade_script]
    if "old_home" in callee_src:
        # migrate from this install without the interactive path prompt
        upgrade_argv.append(_PROJECT_ROOT)
    if not force and "--skip-shutdown-confirm" in callee_src:
        # start.command/START.BAT stop the previous Alcove instance before
        # the startup version check gets here, so the upgrade assistant
        # may skip its shutdown confirmation. The wizard's DOWNLOAD option
        # (download_update.py) calls us with force=True and the bot may
        # still be running there, so the assistant must ask.
        upgrade_argv.append("--skip-shutdown-confirm")
    if ran_deps and "--skip-deps" in callee_src:
        # we already ran the new install's install_deps.py ourselves
        # (pass this regardless of its exit code — we reported any
        # failure above, and the upgrade assistant shouldn't retry)
        upgrade_argv.append("--skip-deps")
    try:
        try:
            completed = subprocess.run(upgrade_argv)
            upgrade_rc = completed.returncode
        except KeyboardInterrupt:
            upgrade_rc = 130
    except Exception as e:
        _fail("Failed to launch upgrade assistant", str(e))
        if not _continue_or_abort():
            sys.exit(1)
        return
    if upgrade_rc != 0:
        # The upgrade assistant bailed out early — the user answered "no"
        # to its shutdown confirmation (wizard DOWNLOAD path), cancelled
        # with Ctrl+C, or it hit an error. UPGRADE_EXIT_CODE would make
        # the launchers and the wizard report a completed upgrade that
        # wasn't; forward the assistant's own exit code instead.
        sys.exit(upgrade_rc)
    sys.exit(UPGRADE_EXIT_CODE)


def main():
    if LAUNCH_ONLY:
        # The foreground --check-updates phase already showed the full logo;
        # the background phase's log is tailed into that same terminal, so
        # only leave a version stamp here.
        print(f"Alcove v{_format_version(VERSION)}")
    else:
        # Clear the screen so the logo starts on a fresh terminal — but only
        # when actually attached to one.
        if sys.stdout is not None and sys.stdout.isatty():
            os.system("cls" if os.name == "nt" else "clear")
        print(LOGO)

        time.sleep(1.5)

    if not LAUNCH_ONLY:
        # Interactive version check. start.command/START.BAT run this phase
        # (--check-updates) in the foreground so y/n prompts have a live
        # stdin; they then background the --launch phase via nohup/start.
        check_for_update()

    if CHECK_UPDATES_ONLY:
        return  # exit 0: launcher proceeds to the background launch phase

    print("\nRunning pre-flight diagnostics...")

    # Show venv status
    print("\n-- Python environment --")
    venv = os.environ.get("VIRTUAL_ENV", "")
    if venv:
        _ok(f"Virtual environment → {venv}")
    else:
        _warn("No virtual environment active")
    _ok(f"Python → {sys.executable}")

    # Config check must come first — all other checks depend on it
    if not check_config_exists():
        print("\nPre-flight checks FAILED. Fix the issues above before launching main.py.")
        sys.exit(1)

    # Exchange an e-gift OPENROUTER_KEY reference (if configured) for the
    # real key before the credential checks report on it. Must run before
    # the bot process is spawned — the resolved key is passed to it via
    # the OPENROUTER_KEY environment variable.
    if not resolve_egift_key():
        print("\nPre-flight checks FAILED. Fix the issues above before launching.")
        sys.exit(1)

    results = [
        check_ffmpeg(),
        check_ssl(),
        check_credentials(),
        check_optional_models(),
        check_system_prompt(),
        check_file_list("INSTRUCTION_LOCATIONS"),
        check_file_list("CONTEXT_HISTORY_LOCATIONS"),
        check_file_list("CONTEXT_REFERENCE_LOCATIONS"),
        check_file_list("LOADED_TOOL_LOCATIONS"),
        check_file_list("SEARCH_REFERENCE_LOCATIONS"),
    ]

    print()
    if not all(results):
        print("Pre-flight checks FAILED. Fix the issues above before launching.")
        sys.exit(1)

    print("All pre-flight checks passed. Launching main.py...\n")
    sys.stdout.flush()

    # Run the bot via `python -m modules.main` so relative imports inside
    # the modules/ package work correctly. The CWD is set to the project
    # root so that config.py, databases/, and data directories are
    # found regardless of how alcove.py was invoked.
    # On Windows we avoid os.execv: the MS C runtime re-quotes arguments in a
    # way that mangles paths containing spaces (a long-standing CPython issue),
    # so we use subprocess instead and forward the exit code. On POSIX, execv
    # passes argv as an array directly to the kernel, so spaces are safe.
    if os.name == "nt":
        try:
            completed = subprocess.run(
                [sys.executable, "-u", "-m", "modules.main"],
                cwd=_PROJECT_ROOT,
            )
        except KeyboardInterrupt:
            sys.exit(130)
        sys.exit(completed.returncode)
    else:
        os.chdir(_PROJECT_ROOT)
        os.execv(sys.executable, [sys.executable, "-u", "-m", "modules.main"])


if __name__ == "__main__":
    main()
