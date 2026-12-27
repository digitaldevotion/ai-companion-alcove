#!/usr/bin/env python3
# ============================================
# Alcove — install_deps.py
# Check and install Python dependencies
# ============================================
#
# Usage:
#   python3 install_deps.py          (Mac / Linux)
#   python  install_deps.py          (Windows)

import importlib
import importlib.metadata as _ilm
import os
import platform
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error as _urlerr
import urllib.request as _urlreq
import warnings

# urllib3 (pulled in transitively by chromadb -> requests) warns when the
# optional PySocks package is missing. Alcove never uses SOCKS proxies, so
# the warning is noise. Matched by message so urllib3 isn't imported here.
warnings.filterwarnings("ignore", message=r"SOCKS support in urllib3")

# ── Auto-activate ~/alcove-env (macOS / Linux / Windows) ────────────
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
            try:
                completed = subprocess.run([_venv_python] + sys.argv)
            except KeyboardInterrupt:
                sys.exit(130)
            sys.exit(completed.returncode)
        os.execv(_venv_python, [_venv_python] + sys.argv)


# ── Tee logging into <project root>/logs/ ──────────────────────────
# Mirror this script's stdout/stderr into a timestamped log file under
# logs/ (naming convention shared with the launcher logs: alcove_ and
# upgrade_ prefixes). Installed after the venv re-exec block above so
# the log captures the post-re-exec run too (and the pre-exec copy's
# re-exec prints stay on console, which is all it does). The file is
# swept by the daily purge task (modules/purge.py, LOG_RETENTION_DAYS).
#
# The console gets the full-colour UI (ANSI styling, spinner and progress
# redraws); the log gets a clean plain-text transcript of the same run:
# escape codes are stripped and redrawn "\r" frames collapse to the final
# state of each line. Extra detail (full pip error output) is added to the
# log only, via _log_only().
from datetime import datetime as _dt
from pathlib import Path as _Path

_SCRIPT_DIR = _Path(__file__).resolve().parent
_PROJECT_ROOT = _SCRIPT_DIR.parent if _SCRIPT_DIR.name == "utils" else _SCRIPT_DIR
_LOGS_DIR = _PROJECT_ROOT / "logs"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_LOG_SINKS = []          # open log file handles that receive the transcript


def _log_line(line):
    """Reduce one raw console line to what a reader of the log should see:
    only the final state after any "\r" redraws, with ANSI codes removed."""
    if "\r" in line:
        line = line.rsplit("\r", 1)[1]
    return _ANSI_RE.sub("", line).rstrip()


def _log_only(text):
    """Write text to the log file(s) only (never the console)."""
    for fh in _LOG_SINKS:
        try:
            fh.write(text.rstrip("\n") + "\n")
            fh.flush()
        except Exception:
            pass


class _TeeStream:
    """Write-through wrapper: every write goes to the console stream AND
    the shared log file(s), the latter as cleaned plain text (see above).
    Partial lines are buffered until their newline arrives."""

    def __init__(self, stream, log_fhs):
        self._stream = stream
        self._logs = list(log_fhs)
        self._buf = ""

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            self._buf += data.replace("\r\n", "\n")
            if "\n" in self._buf:
                *lines, self._buf = self._buf.split("\n")
                out = "".join(_log_line(ln) + "\n" for ln in lines)
                for fh in self._logs:
                    fh.write(out)
                    fh.flush()
            elif "\r" in self._buf:
                # Animated line (spinner / progress): keep only the latest
                # frame so the buffer cannot grow without bound.
                self._buf = self._buf[self._buf.rfind("\r"):]
        except Exception:
            pass
        return len(data)

    def flush_pending(self):
        """Log a trailing partial line (no newline yet), if any."""
        try:
            if self._buf:
                out = _log_line(self._buf) + "\n"
                self._buf = ""
                for fh in self._logs:
                    fh.write(out)
                    fh.flush()
        except Exception:
            pass

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass
        for fh in self._logs:
            try:
                fh.flush()
            except Exception:
                pass

    def isatty(self):
        try:
            return self._stream.isatty()
        except Exception:
            return False

    def fileno(self):
        return self._stream.fileno()

    def reconfigure(self, **kwargs):
        try:
            self._stream.reconfigure(**kwargs)
        except Exception:
            pass


def _start_tee_log(prefix):
    """Install the tee wrappers; return the log path (or None on failure —
    logging must never break the installer)."""
    try:
        _LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = _LOGS_DIR / f"{prefix}_{_dt.now().strftime('%Y%m%d_%H%M%S')}.log"
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace",
                      buffering=1)
        sinks = [log_fh]
        console_out, console_err = sys.stdout, sys.stderr
        # When imported by upgrade.py, sys.stdout is already upgrade's own
        # tee. Write the console output to the real stream underneath it
        # (so raw ANSI/spinner frames don't land in upgrade's log) and feed
        # upgrade's log file the same cleaned transcript as ours.
        outer_log = getattr(sys.stdout, "_log", None)
        inner = getattr(sys.stdout, "_stream", None)
        if outer_log is not None and inner is not None:
            console_out = inner
            sinks.append(outer_log)
        inner_err = getattr(sys.stderr, "_stream", None)
        if getattr(sys.stderr, "_log", None) is not None and inner_err is not None:
            console_err = inner_err
        _LOG_SINKS[:] = sinks
        sys.stdout = _TeeStream(console_out, sinks)
        sys.stderr = _TeeStream(console_err, sinks)
        return log_path
    except Exception:
        return None


_LOG_PATH = _start_tee_log("install_deps")


def _flush_log():
    """Flush any partial trailing line of the transcript to the log."""
    for s in (sys.stdout, sys.stderr):
        fp = getattr(s, "flush_pending", None)
        if fp:
            fp()


# ============================================================================
# LIVE VOICE STATUS — receiving is shelved until pycord fixes DAVE receive.
# ----------------------------------------------------------------------------
# Alcove uses pycord (py-cord) as its Discord library. Pycord 2.8+ has native
# voice receiving via Sink / start_listening(), which replaces the old
# discord-ext-voice-recv third-party extension we previously used with
# discord.py. However, Discord's DAVE (End-to-End Encryption) protocol for
# voice calls breaks the receive path: pycord's start_listening() currently
# emits a RuntimeWarning that voice reception is broken due to DAVE.
# Tracked at: https://github.com/Pycord-Development/pycord/issues/3139
#
# History (pre-migration to pycord):
#
#   1. discord.py 2.7.1 + latest discord-ext-voice-recv  (initial attempt)
#      → Voice gateway connects fine. The PacketRouter thread inside
#        voice-recv throws `discord.opus.OpusError: corrupted stream` on the
#        FIRST audio frame from the speaker, which kills the decoder thread
#        before any PCM reaches our sink. Result: live voice never sees
#        audio → never finalizes an utterance → never calls STT/LLM/TTS.
#        Upstream-confirmed issue:
#            https://github.com/imayhaveborkedit/discord-ext-voice-recv/issues/53
#        At the time of writing, the issue is open and unresolved.
#
#   2. Pinned discord.py to ==2.6.4 (the last version voice-recv worked
#      against) and added force-reinstall logic to actively downgrade
#      existing 2.7.x installs.
#      → Outcome was WORSE than #1: even normal `!join` push-to-talk stops
#        working. The voice gateway closes the handshake immediately with
#        WebSocket close code **4017** (unsupported encryption mode).
#
#        Why: Discord rolled out DAVE through 2024–2025 and progressively
#        retired the older encryption modes. discord.py 2.7.x added support
#        for the new modes; 2.6.4 predates that work and only knows the
#        retired ones. Discord's servers now reject 2.6.4 outright.
#
#   3. (rollback) Removed the pin. discord.py was left UNPINNED so users
#      always run a version that can at least connect to the voice gateway
#      for `!join` push-to-talk and TTS playback.
#
#   4. Migrated from discord.py to pycord 2.8+. Pycord supports DAVE
#      encryption for SENDING (connect/play/disconnect), so `!join`
#      push-to-talk works. Voice RECEIVING is still broken due to DAVE —
#      pycord issue #3139 is in progress. The livevoice.py module has been
#      rewritten to use pycord's native Sink API, so when the pycord team
#      ships a DAVE-compatible receive pipeline, !joinLive should work
#      without further code changes on our side.
#
# The `livevoice.py` module and the `!joinLive` command are still in the
# codebase but inert: the pycord DAVE receive fix is not yet available, so
# start_listening() will emit a warning and voice reception will not work.
# When pycord #3139 is resolved, live voice should become functional.
#
# The version-aware install logic below (parse_pin / force-reinstall on
# version mismatch) is retained for future use — harmless when no `==`
# spec is present, and useful when a different package needs pinning later.
#
# TEMPORARY (until pycord ships a release containing PR #3159 — the
# `fix/voice-rec-2` branch, which adds DAVE voice-receive support):
# install_deps.py auto-installs the PR build from its git commit when the
# fix is not yet present in the installed pycord. Detection uses the
# lowercase `has_davey` marker that PR #3159 introduced in
# discord.voice.utils.dependencies, so the hack self-disables once a
# pycord release contains the fix (it will NOT backrev a newer fixed
# release). See _PYCORD_PR_SPEC / _ensure_pycord_fix below. Revert those
# and the Phase 0.5 call once pycord publishes the fix.
#
# Pinned commit: 326b72a (Jul 22, 2026). This build has been running in
# production here for months and has a positive field report upstream
# (https://github.com/Pycord-Development/pycord/pull/3159#issuecomment-5060105213
# — rock-solid on iOS/macOS for multi-user 30-min sessions). Newer commits
# on the branch (through f53d394, Sep 2) are only master-merge syncs and
# pre-commit style fixes — no functional voice-receive changes — so the
# pin is intentionally NOT bumped. The PR also has one outstanding
# requested-changes review (vmphase, Jul 26) for a `stop_recording()`
# callback bug when the callback takes no args (`self.after and self.args`
# should be `is not None` checks); that fix is NOT in 326b72a and is not
# worth a pin bump until it lands.
#
# Release ETA: pycord adopted a formal quadrimestrial release schedule
# (RELEASE_SCHEDULE.md, PR #3097): 4-month cycles, feature freeze ≥1 week
# before each RC. PR #3159 is in the 2.9.0rc1 milestone, which was
# nominally due Sep 4, 2026 but at ~10% completion will slip into Q3
# (Oct 2026). Realistic estimates: 2.9.0rc1 ~Oct 2026, 2.9.0 final
# ~Nov 2026. When 2.9.0rc1 ships, the `has_davey` self-detection will
# switch us to the real release automatically; then delete the
# _PYCORD_PR_SPEC / _ensure_pycord_fix block and the Phase 0.5 call.
#
# NOTE: The git+https:// URL requires git to be installed and on PATH.
# On Windows, install Git for Windows (https://git-scm.com/download/win)
# before running this installer.
# ============================================================================


# Mapping: (pip package name [optionally with version spec], import name,
#           description, required)
# - "required" means the bot won't start without it; optional means it
#   will run but with reduced functionality.
# - If the pip name contains an `==X.Y.Z` version spec, install_deps will
#   verify the *installed* version matches and force-reinstall if not
#   (downgrade or upgrade as needed). Specs without a version pin (e.g.
#   "aiohttp") are only installed when the package is missing entirely.
DEPENDENCIES = [
    ("py-cord[voice]", "discord", "Discord bot framework — pycord (with voice support)", True),
    ("aiohttp",      "aiohttp",      "Async HTTP client",                   True),
    ("curl_cffi",    "curl_cffi",    "Browser-impersonating HTTP client (readweb)", True),
    ("certifi",      "certifi",      "SSL certificate bundle",              True),
    ("trafilatura",  "trafilatura",   "Web page content extraction",         True),
    ("elevenlabs",   "elevenlabs",    "ElevenLabs TTS/STT (voice features)", False),
    ("webrtcvad-wheels", "webrtcvad", "Voice activity detection (live voice mode)", False),
    ("chromadb", "chromadb", "Vector database (semantic search)", True),
    ("onnxruntime", "onnxruntime", "ONNX runtime for bge-m3 embedding model", True),
    ("tokenizers", "tokenizers", "Fast tokenizer for bge-m3 ONNX model", True),
    ("croniter", "croniter", "Cron expression parser (scheduled prompts)", True),
    ("cron-descriptor", "cron_descriptor", "Human-readable cron descriptions (task schedules)", False),
    ("buttplug", "buttplug", "Haptic client library (device control) for Intiface", False),
]

# Windows-only packages. Checked and installed ONLY when running on Windows;
# on macOS / Linux they are not listed, checked or installed. The winrt
# packages need Python 3.11+ and are used by the input_repo/test_music agent
# to read the Windows system media session (Spotify, Apple Music, browsers...).
WINDOWS_ONLY_DEPENDENCIES = [
    ("winrt-runtime", "winrt.runtime", "Windows Runtime bridge (music input agent)", False),
    ("winrt-Windows.Media.Control", "winrt.windows.media.control", "Windows media session API (music input agent)", False),
    ("winrt-Windows.Foundation", "winrt.windows.foundation", "Windows Foundation types (music input agent)", False),
    ("winrt-Windows.Foundation.Collections", "winrt.windows.foundation.collections", "Windows collection types (music input agent)", False),
]
_WINRT_MIN_PYTHON = (3, 11)


def active_dependencies():
    """DEPENDENCIES plus the Windows-only extras when running on Windows."""
    deps = list(DEPENDENCIES)
    if os.name == "nt":
        if sys.version_info >= _WINRT_MIN_PYTHON:
            deps += WINDOWS_ONLY_DEPENDENCIES
        else:
            print(f"note: winrt packages (music input agent) need Python "
                  f"{_WINRT_MIN_PYTHON[0]}.{_WINRT_MIN_PYTHON[1]}+; skipping on "
                  f"{sys.version.split()[0]}", file=sys.stderr)
    return deps


# TEMPORARY: install spec for the pycord PR #3159 build (`fix/voice-rec-2`,
# DAVE voice-receive support). Used by _ensure_pycord_fix() when the fix is
# not yet present in the installed pycord. Remove once pycord ships a
# release containing the fix.
_PYCORD_PR_SPEC = (
    "py-cord[voice] @ "
    "git+https://github.com/Pycord-Development/pycord"
    "@326b72acc8d1d952ac002fe07ca65581cf5952bc"
)
# Commit (short) of the PR build above, used to recognize a git/PR install.
_PYCORD_PR_COMMIT_SHORT = "326b72a"


# Regex to peel an `==X.Y.Z` style version spec off a pip name like
# "py-cord[voice]==2.8.0". We ONLY honor `==` (exact pins); other
# operators (>=, <, ~=) are ignored by the version-mismatch check, which
# matches how pip itself treats range specs (no forced reinstall).
_PIN_RE = re.compile(r"^(?P<base>[^=<>!~ ]+(?:\[[^\]]+\])?)\s*==\s*(?P<ver>[^\s,]+)\s*$")


def parse_pin(pip_name):
    """Split a pip name into (base, version) when an exact `==` pin is present.

    Returns (base, version) on a hit, or (pip_name, None) when no pin is
    specified or the spec uses a non-`==` operator.

    The base preserves any extras suffix, e.g. "py-cord[voice]==2.8.0"
    splits to ("py-cord[voice]", "2.8.0"). The extras are kept on the
    base so the canonical-name lookup below still works (we strip them at
    that step).
    """
    m = _PIN_RE.match(pip_name)
    if not m:
        return pip_name, None
    return m.group("base"), m.group("ver")


def get_installed_version(pip_base):
    """Return the installed version string for a pip distribution, or None.

    `pip_base` may include extras (e.g. "py-cord[voice]"); we strip
    those for the metadata lookup since extras aren't part of the
    distribution name.
    """
    name = pip_base.split("[", 1)[0]
    try:
        return _ilm.version(name)
    except _ilm.PackageNotFoundError:
        return None
    except Exception:
        return None


def check_installed(import_name):
    """Return True if the package can be imported."""
    try:
        importlib.import_module(import_name)
        return True
    except ImportError:
        return False


def install_package(pip_name, force_reinstall=False, no_cache=False,
                    timeout=180):
    """Attempt to pip install a package. Returns (success, output).

    `pip_name` may include a version spec (e.g. "py-cord[voice]==2.8.0");
    pip honors it natively. `force_reinstall=True` adds `--force-reinstall`
    so an already-installed wrong-version package is replaced.
    `no_cache=True` adds `--no-cache-dir` (used for git URL installs so a
    stale wheel cache can't shadow the PR build).
    `timeout` is the maximum seconds to wait (default 180; callers may pass
    a higher value for heavy installs like git clones).
    """
    cmd = [sys.executable, "-m", "pip", "install"]
    if force_reinstall:
        cmd.append("--force-reinstall")
    if no_cache:
        cmd.append("--no-cache-dir")
    cmd.append(pip_name)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        else:
            return False, (result.stderr or result.stdout or "").strip()
    except subprocess.TimeoutExpired:
        return False, f"Installation timed out ({timeout}s)"
    except Exception as e:
        return False, str(e)


# ── Windows native-build preflight + MSVC advisory ────────────────────────
# Packages in this set ship compiled C extensions but only publish prebuilt
# wheels for SOME Python versions. webrtcvad-wheels (daanzu fork) tops out
# at cp313 on Windows: on Python 3.14 pip finds no wheel and falls back to
# compiling the sdist, which needs the MSVC C++ toolset — specifically the
# "Desktop development with C++" workload of Visual Studio Build Tools, NOT
# just the Build Tools shell. Without it the build dies with:
#   error: Microsoft Visual C++ 14.0 or greater is required.
# The preflight below detects that situation up front so we can skip the
# doomed compile and print targeted guidance. Revisit the "Python 3.13"
# wording in the advisory if the fork ever ships cp314+ / abi3 wheels.
_NATIVE_OPTIONAL = {"webrtcvad-wheels"}

# Documentation site referenced by the advisory (mirrors README.md).
_DOC_URL = "https://ai-alcove.neocities.org/"

# Setuptools' missing-MSVC message, matched in pip's captured stderr as a
# post-failure backstop (covers any package and vswhere edge cases).
_MSVC_ERROR_SIGNATURE = "Microsoft Visual C++ 14.0 or greater is required"


# ── Console UI ────────────────────────────────────────────────────────────
# Look and feel mirror utils/wizard.py (same palette, gradient logo, rounded
# panels and rule-style section titles). Unlike the wizard menu this is a
# streaming, non-interactive display: it draws on the normal screen (no
# alternate screen, no key input, no extra prompts) so the final result stays
# visible after the script exits — wizard.py shows its own "Press ENTER"
# afterwards.
#
# wizard.py is imported only for its palette/logo constants; if it is missing
# or older (e.g. the updater running an older release's copy) the built-in
# defaults below are used, so the installer can never fail because of the UI.
try:
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    import wizard as _WZ
except Exception:
    _WZ = None


def _wz(name, default):
    return getattr(_WZ, name, default)


C_ACCENT = _wz("C_ACCENT", "38;5;80")
C_OK = _wz("C_OK", "38;5;78")
C_ERR = _wz("C_ERR", "38;5;203")
C_WARN = _wz("C_WARN", "38;5;215")
C_DIM = _wz("C_DIM", "38;5;245")
C_BORDER = _wz("C_BORDER", "38;5;67")
C_TITLE = _wz("C_TITLE", "1;38;5;255")
C_NAME = "1;38;5;255"
GRADIENT = _wz("GRADIENT", ["38;5;51", "38;5;45", "38;5;39", "38;5;75", "38;5;111"])
LOGO = _wz("LOGO", [
    r"    _    _     ____ _____     _______",
    r"   / \  | |   / ___/ _ \ \   / / ____|",
    r"  / _ \ | |  | |  | | | \ \ / /|  _|",
    r" / ___ \| |__| |__| |_| |\ V / | |___",
    r"/_/   \_\_____\____\___/  \_/  |_____|",
])
TAGLINE = "Dependency Installer"

_FANCY = False       # colour + live (spinner / progress) redraws
_WIDTH = 76          # panel width (same rule as wizard.layout())
_NAME_W = 16         # name column in package rows
_SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_ICONS = {
    "ok":   ("✔", C_OK),
    "bad":  ("✖", C_ERR),
    "warn": ("!", C_WARN),
    "info": ("·", C_DIM),
}


def _init_ui():
    """Decide colour/live mode and prepare the console. Safe to call twice."""
    global _FANCY, _WIDTH
    try:
        _FANCY = bool(sys.stdout and sys.stdout.isatty()
                      and os.environ.get("TERM") != "dumb"
                      and os.getenv("NO_COLOR") is None)
    except Exception:
        _FANCY = False
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        if _FANCY:
            os.system("")            # enable VT escape processing
    cols = shutil.get_terminal_size((80, 24)).columns
    _WIDTH = max(48, min(76, cols - 2))


def _s(text, *codes):
    """Style text (no-op when colour is off)."""
    if _FANCY and codes:
        return "\x1b[" + ";".join(codes) + "m" + text + "\x1b[0m"
    return text


def _vlen(text):
    return len(_ANSI_RE.sub("", text))


def _pad(text, width):
    return text + " " * max(0, width - _vlen(text))


def _clip(text, width):
    return text if len(text) <= width else text[:max(0, width - 1)] + "…"


def _wrap(text, width, indent="", hang=None):
    """Word-wrap plain text; paragraphs split on newlines."""
    hang = indent if hang is None else hang
    out = []
    for para in text.split("\n"):
        if not para.strip():
            out.append("")
            continue
        out.extend(textwrap.wrap(para, width, initial_indent=indent,
                                 subsequent_indent=hang, break_long_words=True,
                                 break_on_hyphens=False) or [""])
    return out


def _split_path(value, width):
    """Split a long path/string into chunks of at most `width`, preferring to
    break right after a path separator."""
    chunks = []
    while len(value) > width:
        cut = max(value.rfind("/", 0, width), value.rfind("\\", 0, width)) + 1
        if cut < width // 2:
            cut = width
        chunks.append(value[:cut])
        value = value[cut:]
    chunks.append(value)
    return chunks


def _box(title, lines, code=None):
    """Rounded panel with a title in the top border (as in wizard.py).
    `lines` must already fit the inner width (use _wrap)."""
    code = code or C_BORDER
    inner = _WIDTH - 4
    t = _clip(title, _WIDTH - 8)
    print(_s("╭─ ", code) + _s(t, C_TITLE)
          + _s(" " + "─" * max(1, _WIDTH - 5 - len(t)) + "╮", code))
    for line in lines:
        if _vlen(line) > inner:          # safety net: never break the border
            line = _clip(_ANSI_RE.sub("", line), inner)
        print(_s("│", code) + " " + _pad(line, inner) + " " + _s("│", code))
    print(_s("╰" + "─" * (_WIDTH - 2) + "╯", code))


def _section(title):
    """Rule-style section heading."""
    t = _clip(title, _WIDTH - 6)
    print()
    print(_s("── ", C_BORDER) + _s(t, C_TITLE)
          + _s(" " + "─" * max(1, _WIDTH - 5 - len(t)), C_BORDER))
    print()


def _tag(required):
    return "req" if required else "opt"


def _row(kind, name, desc="", tag="", nw=None):
    """One aligned status row:  ✔ name        description          req"""
    icon, code = _ICONS[kind]
    nw = nw or _NAME_W
    dw = _WIDTH - 2 - 2 - nw - 2 - (4 if tag else 0)
    desc = _clip(desc, dw)
    line = ("  " + _s(icon, code, "1") + " "
            + _s(_clip(name, nw).ljust(nw), C_NAME) + "  ")
    if tag:
        line += desc.ljust(dw) + " " + _s(tag, C_ACCENT if tag == "req" else C_DIM)
    else:
        line += desc
    print(line)


def _sub(text, *codes):
    """Indented, wrapped detail text under a row."""
    for ln in _wrap(text, _WIDTH - 6):
        print("      " + _s(ln, *codes))


def _sub_clip(text, *codes):
    """Indented single line, clipped (used for raw pip output)."""
    print("      " + _s(_clip(text, _WIDTH - 6), *codes))


def _live(text):
    """Redraw the current line in place (console only)."""
    if _FANCY:
        sys.stdout.write("\r\x1b[2K" + text)
        sys.stdout.flush()


def _live_clear():
    if _FANCY:
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()


class _Working:
    """Context manager showing `⠋ name  label  12s` while a blocking step
    runs. Console: animated line replaced by the caller's result row.
    Log / non-colour output: a single "· name  label…" start line, so a run
    that dies mid-step still shows which step it was in."""

    def __init__(self, name, label, nw=None):
        self._name, self._label = name, label
        self._nw = nw or _NAME_W
        self._stop = threading.Event()
        self._thread = None
        self._t0 = 0.0

    def _run(self):
        i = 0
        nw = self._nw
        dw = _WIDTH - nw - 14
        while not self._stop.is_set():
            el = int(time.monotonic() - self._t0)
            suffix = f"  {el}s" if el >= 3 else ""
            _live("  " + _s(_SPIN[i % len(_SPIN)], C_ACCENT) + " "
                  + _s(_clip(self._name, nw).ljust(nw), C_NAME) + "  "
                  + _clip(self._label, dw) + _s(suffix, C_DIM))
            i += 1
            self._stop.wait(0.09)

    def __enter__(self):
        self._t0 = time.monotonic()
        if _FANCY:
            _log_only(f"· {self._name}  {self._label}…")
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        else:
            _row("info", self._name, self._label + "…", nw=self._nw)
        return self

    def __exit__(self, *exc):
        if self._thread is not None:
            self._stop.set()
            self._thread.join()
            _live_clear()
        return False


def _pip(name, label, spec, nw=None, **kw):
    """install_package() with a live indicator."""
    with _Working(name, label, nw=nw):
        return install_package(spec, **kw)


def _fmt_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def _print_header():
    """Logo + info panel (same look as the wizard)."""
    print()
    rows = shutil.get_terminal_size((80, 24)).lines
    if rows >= 22:
        logo_w = max(len(ln) for ln in LOGO)
        for i, ln in enumerate(LOGO):
            print(" " * ((_WIDTH - logo_w) // 2)
                  + _s(ln.ljust(logo_w), GRADIENT[i % len(GRADIENT)], "1"))
        print(" " * max(0, (_WIDTH - len(TAGLINE)) // 2) + _s(TAGLINE, C_DIM))
        print()

    lw = 8
    vw = _WIDTH - 4 - lw

    def kv(label, value):
        chunks = _split_path(value, vw)
        return ([_s(label.ljust(lw), C_DIM) + chunks[0]]
                + [" " * lw + c for c in chunks[1:]])

    lines = kv("Python", f"{sys.version.split()[0]} ({platform.machine()})")
    lines += kv("Path", sys.executable)
    if _LOG_PATH is not None:
        lines += kv("Log", str(_LOG_PATH))
    _box("Install / Update Dependencies", lines)


# ── Windows native-build preflight + MSVC advisory ────────────────────────
def _print_pip_error_tail(output, label="", max_lines=5):
    """Show the tail of a failed pip command's captured output.

    The old print showed only the LAST stderr line truncated to 80 chars,
    which hid the real error behind pip's final "error: failed-wheel-build-
    for-install" wrapper (e.g. the missing-MSVC message inside the
    "N lines of output" block was invisible without re-running pip by hand).
    The console shows the clipped tail; the log gets pip's complete output.
    """
    _log_only(f"--- full pip output{' (' + label + ')' if label else ''} ---\n"
              f"{(output or '(none)').rstrip()}\n--- end pip output ---")
    lines = [ln for ln in (output or "").split("\n") if ln.strip()]
    if not lines:
        _sub("Unknown error", C_ERR)
        return
    for ln in lines[-max_lines:]:
        _sub_clip(ln.strip(), C_DIM)


def _pause_for_acknowledgment():
    """Block until the user presses Enter (C/R), so a critical advisory can't
    scroll past unread before the next installer section starts.

    Skipped automatically when stdin isn't an interactive terminal (piped /
    CI runs never block); EOF continues; Ctrl+C aborts the installer with
    the conventional SIGINT exit code so nothing is left hanging.
    """
    try:
        if not sys.stdin.isatty():
            return
        sys.stdout.write("  " + _s("Review the notice above, then press Enter "
                                    "to continue... ", C_DIM))
        sys.stdout.flush()
        input()
        print()
    except EOFError:
        print()
    except KeyboardInterrupt:
        print()
        print(_s("  Interrupted by user — aborting install.", C_WARN))
        _flush_log()
        sys.exit(130)


def _print_msvc_advisory(pip_name, failed=False):
    """Print targeted guidance for a native package that needs the MSVC C++
    toolset on Windows but cannot find it.

    `failed=True` means a source build was already attempted (the stderr
    trap fired); `failed=False` means the preflight saw it coming and we
    are skipping the install instead.
    """
    py_ver = sys.version.split()[0]
    w = _WIDTH - 4
    lines = []

    def para(text, *codes, indent="", hang=None):
        lines.extend(_s(ln, *codes) for ln in _wrap(text, w, indent, hang))

    para(f"{pip_name}: no prebuilt wheel matches Python {py_ver} on Windows, "
         "and the Microsoft Visual C++ toolset is not installed, so "
         + ("pip's attempt to compile the package from source failed."
            if failed else
            "pip would have to compile it from source. Skipping."))
    lines.append("")
    para("To fix, do ONE of:", "1")
    lines.append("")
    para("1. Install the latest Microsoft C++ Build Tools:", indent="", hang="   ")
    for chunk in _split_path("https://visualstudio.microsoft.com/visual-cpp-build-tools/",
                             w - 3):
        lines.append("   " + _s(chunk, C_ACCENT))
    para("In the installer, tick \"Desktop development with C++\" (keep the MSVC "
         "v143 + Windows 11 SDK defaults), then re-run install_deps.py. NOTE: "
         "installing the Build Tools alone is NOT enough — the \"Desktop "
         "development with C++\" workload checkbox is what actually provides "
         "the compiler.", indent="   ")
    lines.append("")
    para("2. Or run Alcove on Python 3.13, for which this package ships a "
         "prebuilt wheel (no compiler needed at all).", hang="   ")
    if pip_name in _NATIVE_OPTIONAL:
        lines.append("")
        para("This package is optional — live voice (!joinLive) needs it, but "
             "the rest of the bot runs fine without it.", C_WARN)
    lines.append("")
    para("See the Alcove Upgrade Manual:")
    lines.extend(_s(chunk, C_ACCENT) for chunk in _split_path(_DOC_URL, w))
    print()
    _box("Action needed: C++ Build Tools", lines, C_WARN)
    print()
    # Force the user to acknowledge the advisory before the installer moves
    # on — without this, the very next section scrolls it away immediately.
    _pause_for_acknowledgment()


def _native_optional_preflight(pip_name):
    """Pre-install check for native optional packages on Windows.

    Returns "install" when the install should proceed, or "skip" when it
    cannot succeed (no prebuilt wheel AND no MSVC C++ toolset) — in which
    case the advisory has already been printed.

    Non-Windows platforms return "install" unconditionally: macOS/Linux
    ship a usable C compiler (clang/gcc), so a missing wheel just means a
    quick transparent compile, and the stderr trap covers the rare case
    where the compiler is absent there too.
    """
    if os.name != "nt":
        return "install"

    # Probe 1: does a prebuilt wheel match this Python/platform? Metadata-
    # only resolution (--dry-run downloads nothing). pip >= 22.2 supports
    # --dry-run; on older pips the flag itself errors, which we treat as
    # "inconclusive" and let the real install + trap handle it.
    try:
        with _Working(pip_name, "checking for a prebuilt wheel"):
            probe = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--dry-run",
                 "--only-binary=:all:", pip_name],
                capture_output=True, text=True, timeout=90,
            )
        if probe.returncode == 0:
            return "install"  # wheel exists — no compiler needed
        combined = (probe.stdout or "") + "\n" + (probe.stderr or "")
        if "no matching distribution" not in combined.lower():
            return "install"  # probe inconclusive — proceed; trap covers
    except Exception:
        return "install"

    # No wheel: a source build is required. Check for the MSVC C++ toolset
    # with vswhere — the same lookup setuptools' MSVC compiler wrapper
    # uses — so our answer matches what the build would actually see.
    # The component ID below is the one the "Desktop development with C++"
    # workload ticks; a Build Tools install WITHOUT that workload returns
    # nothing here, which is exactly the silent misconfiguration we want
    # to catch.
    vswhere = os.path.join(
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        "Microsoft Visual Studio", "Installer", "vswhere.exe",
    )
    try:
        with _Working(pip_name, "looking for the C++ build tools"):
            result = subprocess.run(
                [vswhere, "-latest", "-products", "*",
                 "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                 "-property", "installationPath"],
                capture_output=True, text=True, timeout=15,
            )
        if result.returncode == 0 and result.stdout.strip():
            return "install"  # toolset present — source build will succeed
    except Exception:
        pass  # vswhere itself missing => no VS product installed at all

    _print_msvc_advisory(pip_name, failed=False)
    return "skip"


def _explain_pip_failure(pip_name, output):
    """Post-failure backstop for the Windows preflight above.

    If a failed pip install's captured stderr carries the missing-MSVC
    signature, print the targeted advisory after the generic error output.
    Returns True when it fired.
    """
    if _MSVC_ERROR_SIGNATURE in (output or ""):
        _print_msvc_advisory(pip_name, failed=True)
        return True
    return False


# ── pycord PR #3159 tracking ──────────────────────────────────────────────
# TEMPORARY. These helpers ensure the installed pycord contains the DAVE
# voice-receive fix (PR #3159, branch `fix/voice-rec-2`). Remove once
# pycord ships a release containing the fix.
def _pycord_fix_present():
    """Return True if the installed pycord already has the DAVE voice-receive
    fix (PR #3159).

    Detected via the lowercase `has_davey` marker that PR #3159 introduced
    in discord.voice.utils.dependencies (renamed from `HAS_DAVEY`). This
    works for BOTH the PR/git build and any future merged pycord release
    that contains the fix — so we never backrev a newer fixed release.
    """
    try:
        import discord.voice.utils.dependencies as _dep
    except Exception:
        return False
    return hasattr(_dep, "has_davey")


def _pycord_is_pr_build():
    """Return True if the installed py-cord distribution looks like a git/PR
    build rather than a clean PyPI release. Used to avoid clobbering a
    hand-installed PR build during namespace-repair reinstalls.
    """
    try:
        ver = _ilm.version("py-cord")
    except Exception:
        return False
    return _PYCORD_PR_COMMIT_SHORT in ver.lower() or "+" in ver


def _ensure_pycord_fix(force_repair=False, nw=None):
    """Ensure the installed pycord has the DAVE voice-receive fix (PR #3159).

    - fix present, force_repair=False -> no-op (idempotent).
    - fix present, force_repair=True  -> leave a git/PR build alone;
      reinstall stock "py-cord[voice]" only when the fixed build is a clean
      release (repairs the discord/ namespace after a conflict removal).
    - fix absent                      -> force-reinstall the PR build from
      the git URL with --no-cache-dir (also repairs the discord/ namespace).

    Prints its own status row. Returns (ok, action) where action is one of
    "present" (nothing to do), "repaired", "installed", or "failed".
    """
    name = "py-cord[voice]"
    fix_present = _pycord_fix_present()
    if fix_present and not force_repair:
        _row("ok", name, "DAVE voice-receive fix present (PR #3159)", "req", nw=nw)
        return True, "present"
    if fix_present and force_repair:
        if _pycord_is_pr_build():
            _row("ok", name, "PR build intact (namespace OK)", "req", nw=nw)
            return True, "present"
        success, output = _pip(name, "re-installing (namespace repair)",
                               "py-cord[voice]", nw=nw, force_reinstall=True)
        if success:
            _row("ok", name, "re-installed (namespace repair)", "req", nw=nw)
            return True, "repaired"
        _row("bad", name, "re-install failed", "req", nw=nw)
        _print_pip_error_tail(output, name)
        _explain_pip_failure("py-cord[voice]", output)
        return False, "failed"
    success, output = _pip(name, "installing PR #3159 (DAVE voice fix)",
                           _PYCORD_PR_SPEC, nw=nw, force_reinstall=True,
                           no_cache=True, timeout=600)
    if success:
        _row("ok", name, "PR #3159 installed (DAVE voice-receive fix)", "req", nw=nw)
        return True, "installed"
    _row("bad", name, "PR #3159 install failed", "req", nw=nw)
    _print_pip_error_tail(output, name)
    _explain_pip_failure("py-cord PR #3159", output)
    return False, "failed"


# ── bge-m3 model download ─────────────────────────────────────────────────
def _fmt_pair(done, total):
    """'29.0/85.8 MB' — both numbers in the unit of the total."""
    for unit, div in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if total >= div:
            prec = 2 if unit == "GB" else 1
            return f"{done / div:.{prec}f}/{total / div:.{prec}f} {unit}"
    return f"{int(done)}/{int(total)} B"


def _progress_line(name, done, total, rate, nw):
    """Build the live download line, dropping detail to fit the width."""
    frac = min(1.0, done / total) if total else 0.0
    barw = 8
    filled = int(barw * frac)
    segs = [
        ("[" + "█" * filled + "░" * (barw - filled) + "]", C_ACCENT),
        (f"{int(frac * 100):>3d}%", C_NAME),
        (_fmt_pair(done, total) if total else _fmt_bytes(done), None),
        (f"{_fmt_bytes(rate)}/s", C_DIM),
    ]
    head = "  " + _s("↓", C_ACCENT, "1") + " " + _s(_clip(name, nw).ljust(nw), C_NAME)
    used = 2 + 2 + nw
    out = head
    for text, code in segs:
        if used + 2 + len(text) > _WIDTH:
            break
        out += "  " + (_s(text, code) if code else text)
        used += 2 + len(text)
    return out


def _download_file(opener, url, dest, expected, nw):
    """Download url -> dest, streaming to dest + ".part" and resuming a
    partial file with an HTTP Range request. The final name only appears once
    the download is complete and its size verified. Returns (ok, message)."""
    part = dest + ".part"
    name = os.path.basename(dest)
    for attempt in (1, 2):
        offset = os.path.getsize(part) if os.path.exists(part) else 0
        req = _urlreq.Request(url)
        if offset:
            req.add_header("Range", f"bytes={offset}-")
        try:
            resp = opener.open(req, timeout=60)
        except _urlerr.HTTPError as e:
            if e.code == 416 and offset and attempt == 1:
                os.remove(part)         # stale / oversized partial: start over
                continue
            return False, f"HTTP {e.code} {e.reason}"
        except Exception as e:
            return False, str(e)

        with resp:
            status = getattr(resp, "status", 200)
            if offset and status != 206:
                offset = 0              # server ignored Range: restart file
            total = None
            content_range = resp.headers.get("Content-Range") or ""
            length = resp.headers.get("Content-Length") or ""
            if status == 206 and "/" in content_range \
                    and content_range.rsplit("/", 1)[1].isdigit():
                total = int(content_range.rsplit("/", 1)[1])
            elif length.isdigit():
                total = offset + int(length)

            done, start, t0, last = offset, offset, time.monotonic(), 0.0
            try:
                with open(part, "ab" if offset else "wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 1024)   # 1MB: never hold 2GB in RAM
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if now - last >= 0.1:
                            last = now
                            rate = (done - start) / max(0.001, now - t0)
                            _live(_progress_line(name, done, total or expected,
                                                 rate, nw))
            except Exception as e:
                _live_clear()
                return False, f"{e} (partial file kept; re-run to resume)"

        _live_clear()
        size = os.path.getsize(part)
        if total is not None and size != total:
            return False, (f"incomplete: {_fmt_bytes(size)} of {_fmt_bytes(total)} "
                           "(re-run to resume)")
        if total is None and size < int(expected * 0.9):
            return False, f"truncated ({size} bytes)"
        os.replace(part, dest)
        return True, _fmt_bytes(size)
    return False, "download failed"


def preload_chromadb_embeddings():
    """Pre-download the bge-m3 ONNX embedding model.

    The model files live on HuggingFace under BAAI/bge-m3/onnx/ and are
    downloaded to ~/.cache/chroma/onnx_models/bge-m3/ (co-located with the
    old all-MiniLM-L6-v2 cache that ChromaDB's DefaultEmbeddingFunction
    used). Files are skip-if-present with size verification, and an
    interrupted download resumes from its .part file, so the 2.27GB
    model.onnx_data survives flaky connections.

    The old ~/.cache/chroma/onnx_models/all-MiniLM-L6-v2/ directory (166MB)
    is left untouched; it can be deleted manually after the first successful
    boot with bge-m3 to reclaim space.
    """
    import os as _os
    import ssl as _ssl

    _BGE_M3_BASE = "https://huggingface.co/BAAI/bge-m3/resolve/main/onnx"
    _CACHE_ROOT = _os.path.expanduser("~/.cache/chroma/onnx_models/bge-m3")
    nw = 24

    # Build an HTTPS opener backed by certifi's CA bundle. macOS system Python
    # ships without root CA certs configured for urllib, which causes
    # CERTIFICATE_VERIFY_FAILED on every HTTPS request. certifi (already a
    # project dependency) provides the Mozilla CA bundle. If certifi isn't
    # importable (shouldn't happen — it's required and installed in Phase 1
    # before this runs), fall back to the default context, then to an
    # unverified context as a last resort (with a warning) so the download
    # at least progresses.
    _ssl_context = None
    try:
        import certifi as _certifi
        _ssl_context = _ssl.create_default_context(cafile=_certifi.where())
    except Exception:
        try:
            _ssl_context = _ssl.create_default_context()
        except Exception:
            _ssl_context = _ssl._create_unverified_context()
            _row("warn", "certifi", "not available — using unverified SSL context",
                 nw=nw)
    _opener = _urlreq.build_opener(_urlreq.HTTPSHandler(context=_ssl_context))

    # (filename, expected_size_bytes). Sizes verified from the HF repo at
    # the time of implementation. The size check is a sanity guard, not a
    # cryptographic verification — it catches truncated downloads.
    _FILES = [
        ("model.onnx", 725_000),                    # ~725 kB (graph)
        ("model.onnx_data", 2_270_000_000),         # ~2.27 GB (weights) — the big one
        ("sentencepiece.bpe.model", 5_070_000),     # ~5.07 MB (SP tokenizer)
        ("tokenizer.json", 17_100_000),             # ~17.1 MB (HF tokenizer)
        ("config.json", 698),                       # 698 B
        ("special_tokens_map.json", 964),           # 964 B
        ("tokenizer_config.json", 1_170),           # ~1.17 kB
        ("Constant_7_attr__value", 65_600),         # ~65.6 kB (ONNX constant)
    ]

    _os.makedirs(_CACHE_ROOT, exist_ok=True)

    # Sort files into "already complete" and "needs downloading". The size
    # check is approximate — the expected sizes are rounded down from the exact
    # HF sizes so a complete file always passes. A final-named file below the
    # 90% threshold is a truncated leftover from an older run (which wrote
    # straight to the final name): keep its bytes as the resume point.
    present, todo = 0, []
    for fname, expected_approx in _FILES:
        dest = _os.path.join(_CACHE_ROOT, fname)
        if _os.path.exists(dest):
            if _os.path.getsize(dest) >= int(expected_approx * 0.9):
                present += 1
                continue
            try:
                if _os.path.exists(dest + ".part"):
                    _os.remove(dest)
                else:
                    _os.replace(dest, dest + ".part")
            except OSError:
                pass
        todo.append((fname, expected_approx))

    _sub("Target directory:", C_DIM)
    for chunk in _split_path(_CACHE_ROOT, _WIDTH - 8):
        print("        " + _s(chunk, C_DIM))
    if not todo:
        _row("ok", "bge-m3 ONNX model", f"all {len(_FILES)} files present", nw=nw)
        return True, None
    remaining = sum(e for _, e in todo)
    _sub(f"Downloading {len(todo)} file(s), ~{_fmt_bytes(remaining)} "
         "(first install only; resumes on interruption)", C_DIM)
    print()
    if present:
        _row("ok", "bge-m3 files", f"{present} of {len(_FILES)} already present", nw=nw)

    all_present = True
    for fname, expected_approx in todo:
        dest = _os.path.join(_CACHE_ROOT, fname)
        url = f"{_BGE_M3_BASE}/{fname}"
        if _FANCY:
            _log_only(f"· {fname}  downloading (~{_fmt_bytes(expected_approx)})…")
        else:
            _row("info", fname, f"downloading (~{_fmt_bytes(expected_approx)})…", nw=nw)
        ok, msg = _download_file(_opener, url, dest, expected_approx, nw)
        if ok:
            _row("ok", fname, f"downloaded  {msg}", nw=nw)
        else:
            _row("bad", fname, "download failed", nw=nw)
            _sub(msg, C_ERR)
            all_present = False

    if all_present:
        _row("ok", "bge-m3 ONNX model", "ready", nw=nw)
        return True, None
    _row("warn", "bge-m3 ONNX model", "incomplete — vector search may not work", nw=nw)
    return False, "incomplete download"


def main(fix_scripts=False):
    _init_ui()
    _print_header()

    to_install = []           # missing entirely
    to_correct_version = []   # installed but wrong pinned version
    failures = []             # (display_name, required, pip_spec) for the summary
    skipped_optional = []     # native optionals skipped by the Windows preflight
    n_already = n_corrected = n_new = 0
    model_ok = True

    # Phase 0: Remove packages that conflict with our current dependencies.
    # py-cord and discord.py both claim the `discord` namespace — having
    # both installed causes import ambiguity. Likewise discord-ext-voice-recv
    # depends on discord.py and is no longer used. Remove them if present.
    # Each entry is (pip_name, reason, needs_pycord_namespace_restore).
    # The third element is True for packages that share the `discord/`
    # namespace with py-cord: removing them can leave stale namespace files
    # (e.g. discord/ext/__init__.py) that require a force-reinstall of
    # py-cord to repair. Packages that only own their own top-level module
    # (e.g. webrtcvad) set it False so their removal does NOT trigger a
    # py-cord force-reinstall — which would clobber a custom/PR py-cord build.
    _CONFLICTS = [
        ("discord.py", "Conflicts with py-cord (same `discord` namespace)", True),
        ("discord-ext-voice-recv", "Superseded by py-cord's native Sink API", True),
        ("webrtcvad", "Replaced by webrtcvad-wheels (maintained fork; the abandoned 2.0.10 breaks on setuptools 81+ via its unconditional `import pkg_resources`)", False),
    ]
    to_remove = []
    for pip_name, reason, _needs_ns_restore in _CONFLICTS:
        if get_installed_version(pip_name) is not None:
            to_remove.append((pip_name, reason, _needs_ns_restore))

    def _record_pycord(ok, action, spec):
        nonlocal n_already, n_new
        if not ok:
            failures.append(("py-cord[voice] (PR #3159)", True, spec))
        elif action == "present":
            n_already += 1
        else:
            n_new += 1

    pycord_handled = False
    if to_remove:
        _section("Removing conflicting packages")
        for pip_name, reason, _needs_ns_restore in to_remove:
            try:
                with _Working(pip_name, "uninstalling", nw=24):
                    result = subprocess.run(
                        [sys.executable, "-m", "pip", "uninstall", "-y", pip_name],
                        capture_output=True, text=True, timeout=60,
                    )
                if result.returncode == 0:
                    _row("ok", pip_name, "removed", nw=24)
                else:
                    _row("warn", pip_name, "uninstall returned non-zero "
                         "(may need manual removal)", nw=24)
                    _log_only((result.stderr or result.stdout or "").strip())
            except Exception as e:
                _row("warn", pip_name, str(e), nw=24)
            _sub(reason, C_DIM)
        # Only force-reinstall py-cord when a removed conflict actually shared
        # the `discord/` namespace with it (discord.py / discord-ext-voice-recv).
        # Removing webrtcvad does NOT touch the `discord/` namespace, so it
        # skips this step — avoiding an unnecessary reinstall that would
        # overwrite a custom/PR py-cord build with the stock PyPI release.
        # Routed through _ensure_pycord_fix() so a PR build (PR #3159) is left
        # intact rather than clobbered by a stock reinstall.
        if any(_needs_ns_restore for _, _, _needs_ns_restore in to_remove):
            pycord_handled = True
            ok, action = _ensure_pycord_fix(force_repair=True, nw=24)
            _record_pycord(ok, action, "py-cord[voice]")

    # Phase 1: Check what's installed (and at the correct version, when pinned)
    _section("Checking installed packages")

    # Phase 0.5: Ensure pycord has the DAVE voice-receive fix (PR #3159).
    # If Phase 0 removed a namespace-sharing conflict, it already invoked
    # _ensure_pycord_fix(force_repair=True) above. Otherwise run it without
    # force_repair — it's a no-op when the fix is already present (PR build
    # or a future merged release) and only installs the PR build when the
    # fix is absent. TEMPORARY — remove once pycord ships the fix.
    if not pycord_handled:
        ok, action = _ensure_pycord_fix(force_repair=False)
        _record_pycord(ok, action, _PYCORD_PR_SPEC)

    for pip_name, import_name, description, required in active_dependencies():
        tag = _tag(required)
        pip_base, pinned_ver = parse_pin(pip_name)

        # pycord is handled by _ensure_pycord_fix above (PR #3159 tracking),
        # so skip it here — the generic loop must not re-evaluate/install it.
        if pip_base == "py-cord[voice]":
            continue

        if not check_installed(import_name):
            _row("bad", pip_name, description, tag)
            to_install.append((pip_name, import_name, description, required))
            continue

        # Importable. If a version is pinned, verify it matches.
        if pinned_ver is not None:
            installed_ver = get_installed_version(pip_base)
            if installed_ver is None:
                # Importable but pip metadata can't find it — odd, but treat
                # as "needs reinstall" to be safe.
                _row("warn", pip_name, "version unverifiable — will reinstall", tag)
                to_correct_version.append(
                    (pip_name, import_name, description, required, "unknown", pinned_ver)
                )
                continue
            if installed_ver != pinned_ver:
                _row("warn", pip_name,
                     f"installed {installed_ver}, need {pinned_ver} — will fix", tag)
                to_correct_version.append(
                    (pip_name, import_name, description, required, installed_ver, pinned_ver)
                )
                continue
            # Match — fall through to "already installed".
            _row("ok", pip_name, f"{description} (== {installed_ver})", tag)
        else:
            _row("ok", pip_name, description, tag)
        n_already += 1

    # Phase 2a: Force-reinstall mismatched pinned versions FIRST.
    # Doing these before fresh installs means a downgrade/upgrade of e.g. py-cord
    # is in place before any package that depends on it gets touched.
    if to_correct_version:
        _section(f"Correcting {len(to_correct_version)} pinned version(s)")
        for entry in to_correct_version:
            pip_name, import_name, description, required, old_ver, new_ver = entry
            tag = _tag(required)
            success, output = _pip(pip_name, f"{old_ver} → {new_ver}", pip_name,
                                   force_reinstall=True)
            if success and check_installed(import_name):
                # Confirm we actually moved to the pinned version.
                pip_base, _ = parse_pin(pip_name)
                actual = get_installed_version(pip_base)
                if actual == new_ver:
                    _row("ok", pip_name, f"{old_ver} → {new_ver}", tag)
                    n_corrected += 1
                else:
                    _row("warn", pip_name,
                         f"installed, but version is {actual}, expected {new_ver}", tag)
                    failures.append((pip_name, required, pip_name))
            else:
                _row("bad", pip_name, "install failed", tag)
                _print_pip_error_tail(output, pip_name)
                _explain_pip_failure(pip_name, output)
                failures.append((pip_name, required, pip_name))

    # Phase 2b: Fresh-install missing packages.
    if to_install:
        _section(f"Installing {len(to_install)} missing package(s)")
        for pip_name, import_name, description, required in to_install:
            tag = _tag(required)
            # Windows preflight for native optional packages (e.g. webrtcvad-
            # wheels): skip the doomed source build when no prebuilt wheel
            # matches and the MSVC C++ toolset is missing. The preflight has
            # already printed the fix-it advisory; the package is optional, so
            # this is NOT a failure — the bot runs without it.
            if (pip_name in _NATIVE_OPTIONAL
                    and _native_optional_preflight(pip_name) == "skip"):
                _row("warn", pip_name, "skipped — see the notice above", tag)
                skipped_optional.append(pip_name)
                continue
            success, output = _pip(pip_name, "installing", pip_name)
            if success:
                if check_installed(import_name):
                    ver = get_installed_version(parse_pin(pip_name)[0])
                    _row("ok", pip_name, f"installed {ver}" if ver else "installed", tag)
                    n_new += 1
                else:
                    _row("warn", pip_name, "installed but import failed", tag)
                    failures.append((pip_name, required, pip_name))
            else:
                _row("bad", pip_name, "install failed", tag)
                _print_pip_error_tail(output, pip_name)
                _explain_pip_failure(pip_name, output)
                failures.append((pip_name, required, pip_name))

    # Phase 2c: Pre-download ChromaDB embedding model.
    # Runs whenever chromadb is importable — whether it was already present,
    # just installed/corrected above, or other packages needed work.
    if check_installed("chromadb"):
        _section("Embedding model (bge-m3 ONNX)")
        model_ok, _msg = preload_chromadb_embeddings()

    if fix_scripts:
        _fix_command_scripts()

    # Phase 3: Summary
    required_failures = [f for f in failures if f[1]]
    optional_failures = [f for f in failures if not f[1]]
    lines = []

    def stat(label, value):
        lines.append(_s(label.ljust(20), C_DIM) + _s(str(value), C_NAME))

    stat("Already correct", n_already)
    stat("Version-corrected", n_corrected)
    stat("Newly installed", n_new)
    if skipped_optional:
        stat("Skipped (optional)", len(skipped_optional))
    if failures:
        stat("Failed", len(failures))
    lines.append("")

    inner = _WIDTH - 4

    def say(icon_kind, text, *codes, indent=""):
        icon, code = _ICONS[icon_kind]
        first = True
        for ln in _wrap(text, inner - 2 - len(indent)):
            lead = _s(icon, code, "1") + " " if first else "  "
            lines.append(indent + lead + _s(ln, *codes))
            first = False

    def bullets(items):
        for item in items:
            lines.append("    " + _s("- " + _clip(item, inner - 6), C_DIM))

    if required_failures:
        say("bad", "REQUIRED packages that failed to install:", C_ERR, "1")
        bullets([f[0] for f in required_failures])
        lines.append("")
        say("info", "The bot will NOT start without these. See the manual "
            "install command below.")
    if optional_failures:
        if required_failures:
            lines.append("")
        say("warn", "Optional packages that failed to install:", C_WARN, "1")
        bullets([f[0] for f in optional_failures])
        lines.append("")
        say("info", "The bot will still run but some features (e.g. voice) "
            "may not work without these.")
    if skipped_optional:
        if failures:
            lines.append("")
        say("warn", "Installation completed WITH WARNINGS:", C_WARN, "1")
        for name in skipped_optional:
            say("info", f"{name} was NOT installed — live voice (!joinLive) "
                "will not work without it.")
        say("info", "See the notice above for how to fix this (C++ Build Tools "
            "workload, or Python 3.13), or the Alcove Upgrade Manual: " + _DOC_URL)
    if not model_ok:
        if failures or skipped_optional:
            lines.append("")
        say("warn", "The bge-m3 embedding model is incomplete — vector search "
            "may not work. Re-run this installer to resume the download.", C_WARN)
    if not failures and not skipped_optional and model_ok:
        if not (n_corrected or n_new):
            say("ok", "All dependencies are already installed at the correct "
                "versions!", C_OK, "1")
        else:
            say("ok", "All dependencies are ready!", C_OK, "1")

    if required_failures:
        border = C_ERR
    elif failures or skipped_optional or not model_ok:
        border = C_WARN
    else:
        border = C_OK
    print()
    _box("Summary", lines, border)
    if required_failures:
        specs = " ".join(f'"{f[2]}"' for f in required_failures)
        print()
        print("  Try installing manually:")
        print(f'    "{sys.executable}" -m pip install {specs}')
    print()
    return 1 if required_failures else 0


def _fix_command_scripts():
    """Ensure *.command scripts are executable and unquarantined on macOS/Linux."""
    if os.name == "nt":
        return
    import glob as _glob
    import stat as _stat

    files = sorted(_glob.glob(os.path.join(str(_PROJECT_ROOT), "*.command")))
    if not files:
        return
    _section("Script permissions")
    n_exec = n_unq = 0
    for cmd_file in files:
        try:
            os.chmod(cmd_file, _stat.S_IRWXU | _stat.S_IRGRP | _stat.S_IXGRP
                     | _stat.S_IROTH | _stat.S_IXOTH)
            n_exec += 1
        except OSError as e:
            _row("warn", os.path.basename(cmd_file), f"chmod failed: {e}")
        if sys.platform == "darwin":
            try:
                # Exit status is non-zero when the file simply has no
                # quarantine attribute — that's fine, and its message is noise.
                r = subprocess.run(["xattr", "-d", "com.apple.quarantine", cmd_file],
                                   capture_output=True, text=True)
                if r.returncode == 0:
                    n_unq += 1
            except Exception:
                pass
    _row("ok", ".command scripts", f"{n_exec} of {len(files)} set executable (755)")
    if sys.platform == "darwin":
        _row("ok", "quarantine",
             f"flag cleared on {n_unq} file(s)" if n_unq else "none flagged")


if __name__ == "__main__":
    try:
        rc = main(fix_scripts=True)
    except KeyboardInterrupt:
        print()
        print(_s("  Interrupted by user — install aborted.", C_WARN))
        rc = 130
    finally:
        _flush_log()
    sys.exit(rc)
