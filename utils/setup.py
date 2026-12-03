#!/usr/bin/env python3
# ============================================
# Alcove — Configuration Setup Wizard
# A full-screen, arrow-key driven wizard that generates 'config.py' from
# utils/config_template.py. Nothing is written until you confirm on the
# review page.
#
# Arrow keys / TAB to move, ENTER to select or continue, ESC to go back,
# number keys to jump in menus, M to toggle the click sounds (in menus).
# Built on wizard.py (same look, keyboard handling and sounds). When there
# is no interactive terminal it falls back to simple line prompts.
# ============================================

import os
import re
import shutil
import sys
import textwrap
import time
from datetime import datetime, timedelta
from pathlib import Path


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
            import subprocess
            try:
                completed = subprocess.run([_venv_python] + sys.argv)
            except KeyboardInterrupt:
                sys.exit(130)
            sys.exit(completed.returncode)
        os.execv(_venv_python, [_venv_python] + sys.argv)

# Sibling module: the shared wizard toolkit (keyboard, sound, ANSI helpers).
sys.path.insert(0, str(Path(__file__).parent.resolve()))
import wizard as W  # noqa: E402


# ============================================================
# Styling (same palette as wizard.py)
# ============================================================

style, pad, center, clip = W.style, W.pad, W.center, W.clip
term_size = W.term_size
C_ACCENT, C_OK, C_ERR, C_WARN = W.C_ACCENT, W.C_OK, W.C_ERR, W.C_WARN
C_DIM, C_BORDER, C_TITLE = W.C_DIM, W.C_BORDER, W.C_TITLE
C_WHITE = "1;38;5;255"
C_TEXT = "38;5;252"
FOCUS = W.FOCUS
INPUT_BG, INPUT_BG_FOCUS = "48;5;236", "48;5;238"
BTN = ("38;5;250", "48;5;238")

TAGLINE = "Configuration Wizard"

NEXT, BACK, QUIT, DONE, RESET = "next", "back", "quit", "done", "reset"

KB = W.Keyboard()
SOUND = W.Sound.__new__(W.Sound)          # replaced by init_sound(); safe early
SOUND.enabled = SOUND.available = False
_last_tick = 0.0

CTX = {}                                  # paths / template, set in main()
PROGRESS = [0, 0]                         # (current step, total steps)


def init_sound():
    global SOUND
    SOUND = W.Sound(extra={"key": [(None, 2, 0.35), (2700, 7, 0.20)]})
    return SOUND


def play(name):
    SOUND.play(name)


def key_tick():
    """Soft typing click, throttled so fast typing/pasting stays quiet."""
    global _last_tick
    now = time.monotonic()
    if now - _last_tick > 0.045:
        _last_tick = now
        SOUND.play("key")


# ============================================================
# Terminal
# ============================================================

_in_alt = False        # leave_screen() must not emit a second 1049l


def enter_screen():
    global _in_alt
    if os.name == "nt":
        os.system("")                                  # enable VT escapes
    sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b]0;Alcove Setup\x07\x1b[2J")
    sys.stdout.flush()
    _in_alt = True


def leave_screen():
    global _in_alt
    sys.stdout.write(W.RST + "\x1b[?25h" + ("\x1b[?1049l" if _in_alt else ""))
    sys.stdout.flush()
    _in_alt = False


def drain_input():
    """Throw away keystrokes typed ahead (e.g. a held-down Enter)."""
    try:
        if os.name == "nt":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def next_key(draw, timeout=0.3):
    """Block for a key; redraws on terminal resize. Never returns None."""
    size = term_size()
    while True:
        key = KB.read_key(timeout)
        if key is None:
            if term_size() != size:
                size = term_size()
                draw()
            continue
        if key == W.KEY_OTHER:
            continue
        return key


def _foot(text):
    if SOUND.available:
        text += "  ·  M: sound " + ("on" if SOUND.enabled else "off")
    return text


def _toggle_sound(key):
    if key in ("m", "M") and SOUND.available:
        SOUND.enabled = not SOUND.enabled
        play("select")
        return True
    return False


# ============================================================
# Text + frame rendering
# ============================================================

def para(text, *codes, width=None):
    """Wrap text (honouring \\n) to the panel width; each line is styled."""
    width = width or W.layout()[1]
    out = []
    for part in text.split("\n"):
        for line in textwrap.wrap(part, max(10, width), break_long_words=True,
                                  break_on_hyphens=False) or [""]:
            out.append(style(line, *codes) if codes else line)
    return out


def progress_lines():
    if not PROGRESS[1]:
        return []
    return [style("Step %d of %d" % tuple(PROGRESS), C_DIM), ""]


def _logo(width):
    logo_w = max(len(l) for l in W.LOGO)
    out = [" " * ((width - logo_w) // 2)
           + style(l.ljust(logo_w), W.GRADIENT[i % len(W.GRADIENT)], "1")
           for i, l in enumerate(W.LOGO)]
    out.append(center(style(TAGLINE, C_DIM), width))
    return out


def _window(lines, focus, room):
    if len(lines) <= room:
        return list(lines)
    room = max(1, room)
    start = max(0, min(focus - room // 2, len(lines) - room))
    view = list(lines[start:start + room])
    if room >= 3:
        if start > 0:
            view[0] = style("  ↑ more", C_DIM)
        if start + room < len(lines):
            view[-1] = style("  ↓ more", C_DIM)
    return view


def render(title, lines, focus=0, tail=(), footer="", logo=True):
    """Draw one full frame: logo, bordered panel, footer.

    `lines` scrolls to keep line `focus` visible; `tail` is always shown. On
    short terminals the spacer lines and then the logo are dropped first."""
    cols, rows = term_size()
    width, inner = W.layout()
    border = lambda t: style(t, C_BORDER)
    t = clip(title, width - 8)
    top = (border("╭─ ") + style(t, C_TITLE)
           + border(" " + "─" * max(1, width - 5 - len(t)) + "╮"))
    bottom = border("╰" + "─" * (width - 2) + "╯")
    boxed = lambda l: border("│") + " " + pad(l, inner) + " " + border("│")
    logo_l = _logo(width)
    foot = [center(style(clip(footer, width), C_DIM), width)] if footer else []
    tail = list(tail)
    attempts = [(True, 1), (True, 0), (False, 1), (False, 0)] if logo \
        else [(False, 1), (False, 0)]
    room, show, gap = 1, False, 1
    for show, gap in attempts:
        fixed = ((len(logo_l) + gap) if show else 0) + 2 + len(tail) \
            + ((gap + len(foot)) if foot else 0)
        room = rows - fixed
        if room >= len(lines):
            break
    view = _window(lines, focus, max(1, room))
    chosen = ((logo_l + [""] * gap) if show else []) + [top] \
        + [boxed(l) for l in view + tail] + [bottom] \
        + (([""] * gap + foot) if foot else [])
    topmargin = max(0, (rows - len(chosen)) // 5) if len(chosen) < rows else 0
    margin = " " * max(0, (cols - width) // 2)
    out = [""] * topmargin + [margin + l for l in chosen]
    sys.stdout.write("\x1b[H" + "\n".join(l + "\x1b[K" for l in out[:rows])
                     + "\x1b[J")
    sys.stdout.flush()


def buttons_line(labels, sel, focused, inner):
    parts = []
    for i, label in enumerate(labels):
        text = "  %s  " % label
        parts.append(style(text, FOCUS) if (focused and i == sel)
                     else style(text, *BTN))
    return center("   ".join(parts), inner)


# ============================================================
# Menus
# ============================================================

def menu_lines(items, focus):
    """Wizard-style menu rows. Returns (lines, index_of_focused_line)."""
    _w, inner = W.layout()
    tag_w = max([len(m.get("tag", "")) for m in items] + [0])
    key_w = max(len(m["key"]) for m in items)
    lines, focus_line = [], 0
    for i, m in enumerate(items):
        if m.get("gap_before") and i:
            lines.append("")
        key = m["key"].rjust(key_w)
        tag = m.get("tag", "").ljust(tag_w)
        label = clip(m["label"], max(8, inner - (tag_w + key_w + 8)))
        if i == focus:
            focus_line = len(lines)
            code = W.FOCUS_DANGER if m.get("danger") else FOCUS
            lines.append(style(pad(" %s  %s  %s" % (key, tag, label), inner), code))
        else:
            tag_code = C_ERR if m.get("danger") else C_ACCENT
            label_style = (C_ERR,) if m.get("danger") else \
                ((C_DIM,) if m.get("dim") else ())
            lines.append(" " + style(key, C_WHITE) + "  "
                         + style(tag, tag_code, "1") + "  "
                         + style(label, *label_style))
    return lines, focus_line


def menu_page(title, head, items, footer="↑↓ move  ·  Enter: select  ·  Esc: back",
              focus=0, esc=None, logo=True):
    """Arrow-key menu under `head` (a list of lines or a callable returning
    one). Returns the chosen index, or `esc` when Esc is pressed."""
    keys = [m["key"] for m in items]
    n = len(items)
    typed, typed_at = "", 0.0

    def draw():
        h = list(head() if callable(head) else head)
        body, fl = menu_lines(items, focus)
        render(title, h + body, len(h) + fl, footer=_foot(footer), logo=logo)

    draw()
    while True:
        key = next_key(draw)
        if key in (W.KEY_UP, W.KEY_LEFT, W.KEY_BACKTAB):
            focus = (focus - 1) % n
            play("move")
        elif key in (W.KEY_DOWN, W.KEY_RIGHT, W.KEY_TAB):
            focus = (focus + 1) % n
            play("move")
        elif key == W.KEY_HOME:
            focus = 0
            play("move")
        elif key == W.KEY_END:
            focus = n - 1
            play("move")
        elif key == W.KEY_ESCAPE:
            play("toggle")
            return esc
        elif _toggle_sound(key):
            pass
        elif isinstance(key, str) and len(key) == 1 and key.isdigit():
            now = time.monotonic()
            typed = (typed + key) if now - typed_at < 1.0 else key
            typed_at = now
            if typed not in keys and key in keys:
                typed = key
            if typed in keys:
                focus = keys.index(typed)
                play("move")
            else:
                play("error")
        elif key == W.KEY_ENTER:
            play("select")
            return focus
        draw()


# ============================================================
# Text input + form page
# ============================================================

class TextInput:
    """A one-line editor with horizontal scrolling."""

    def __init__(self, value="", max_len=300):
        self.max_len = max_len
        self.value = value[:max_len]
        self.pos = len(self.value)
        self.scroll = 0

    def handle(self, key):
        """Returns True if the text changed."""
        v, p = self.value, self.pos
        if key == W.KEY_LEFT:
            self.pos = max(0, p - 1)
        elif key == W.KEY_RIGHT:
            self.pos = min(len(v), p + 1)
        elif key in (W.KEY_HOME, "\x01"):
            self.pos = 0
        elif key in (W.KEY_END, "\x05"):
            self.pos = len(v)
        elif key == W.KEY_BACKSPACE:
            if p:
                self.value, self.pos = v[:p - 1] + v[p:], p - 1
                return True
        elif key == W.KEY_DELETE:
            if p < len(v):
                self.value = v[:p] + v[p + 1:]
                return True
        elif key == "\x15":                            # Ctrl-U: kill to start
            self.value, self.pos = v[p:], 0
            return True
        elif key == "\x0b":                            # Ctrl-K: kill to end
            self.value = v[:p]
            return True
        elif key == "\x17":                            # Ctrl-W: kill word
            j = p
            while j > 0 and v[j - 1] == " ":
                j -= 1
            while j > 0 and v[j - 1] != " ":
                j -= 1
            self.value, self.pos = v[:j] + v[p:], j
            return True
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            if len(v) < self.max_len:
                self.value, self.pos = v[:p] + key + v[p:], p + 1
                return True
        return False

    def view(self, width, focused, placeholder=""):
        """Styled string of exactly `width` visible characters."""
        width = max(4, width)
        bg = INPUT_BG_FOCUS if focused else INPUT_BG
        ph = "38;5;241"
        if not focused:
            if self.value:
                return style(pad(clip(self.value, width), width), C_TEXT, bg)
            return style(pad(clip(placeholder, width), width), ph, bg)
        if not self.value:
            rest = clip(placeholder, width - 1)
            return (style(" ", "30", "48;5;80")
                    + style(pad(rest, width - 1), ph, bg))
        if self.pos < self.scroll:
            self.scroll = self.pos
        if self.pos > self.scroll + width - 1:
            self.scroll = self.pos - width + 1
        seg = self.value[self.scroll:self.scroll + width]
        cur = self.pos - self.scroll
        before, at, after = seg[:cur], seg[cur:cur + 1] or " ", seg[cur + 1:]
        used = len(before) + 1 + len(after)
        return (style(before, C_WHITE, bg) + style(at, "30", "48;5;80")
                + style(after + " " * (width - used), C_WHITE, bg))


class Field:
    def __init__(self, label, value="", hint="", placeholder="", max_len=300):
        self.label, self.hint, self.placeholder = label, hint, placeholder
        self.ti = TextInput(value, max_len)

    @property
    def value(self):
        return self.ti.value.strip()


def form_page(title, intro, fields, validate,
              footer="↑↓/Tab: move  ·  Enter: next  ·  Esc: back"):
    """Labelled text fields plus Back / Continue buttons.

    `intro` is a list of lines or a callable returning one. `validate()`
    returns None or (field_index, message). Returns NEXT or BACK; the caller
    reads the Field values afterwards (kept on Back as well)."""
    state = {"stop": 0, "btn": 1, "err": ""}
    nf = len(fields)

    def draw():
        _w, inner = W.layout()
        lw = max(len(f.label) for f in fields)
        iw = max(8, inner - 2 - lw - 1)
        stop = state["stop"]
        head = progress_lines() + list(intro() if callable(intro) else intro)
        body = []
        for i, f in enumerate(fields):
            focused = stop == i
            mark = style("▸ ", C_ACCENT, "1") if focused else "  "
            lab = style(f.label.ljust(lw), C_WHITE if focused else "38;5;250")
            body.append(mark + lab + " " + f.ti.view(iw, focused, f.placeholder))
        room = max([len(para(f.hint, C_DIM)) for f in fields] + [1])
        if state["err"]:
            msg = para("✖ " + state["err"], C_ERR, "1")
        elif stop < nf:
            msg = para(fields[stop].hint, C_DIM)
        else:
            msg = []
        msg += [""] * (room - len(msg))
        tail = [""] + msg + ["", buttons_line(["Back", "Continue"], state["btn"],
                                              stop == nf, inner)]
        render(title, head + [""] + body, len(head) + 1 + min(stop, nf - 1),
               tail, footer)

    draw()
    while True:
        key = next_key(draw)
        state["err"] = ""
        stop = state["stop"]
        if key == W.KEY_ESCAPE:
            play("toggle")
            return BACK
        if key in (W.KEY_UP, W.KEY_BACKTAB):
            state["stop"] = (stop - 1) % (nf + 1)
            play("move")
        elif key in (W.KEY_DOWN, W.KEY_TAB):
            state["stop"] = (stop + 1) % (nf + 1)
            play("move")
        elif stop < nf:
            if key == W.KEY_ENTER:
                state["stop"] = stop + 1
                play("move")
            elif fields[stop].ti.handle(key):
                key_tick()
        else:
            if key == W.KEY_LEFT:
                state["btn"] = 0
                play("move")
            elif key == W.KEY_RIGHT:
                state["btn"] = 1
                play("move")
            elif _toggle_sound(key):
                pass
            elif key == W.KEY_ENTER:
                if state["btn"] == 0:
                    play("toggle")
                    return BACK
                problem = validate()
                if problem:
                    state["stop"], state["err"] = problem
                    play("error")
                else:
                    play("select")
                    return NEXT
        draw()


# ============================================================
# Answers: defaults, validation, config generation (shared by the
# full-screen UI and the plain-terminal fallback)
# ============================================================

def _detect_local_tz():
    # Human-readable description of the server's own timezone for the
    # wizard prompt, e.g. "CDT, currently UTC-05:00". Soft-fails to a
    # generic phrase so the wizard can never crash on an exotic host clock.
    try:
        local = datetime.now().astimezone()
        offset = local.utcoffset() or timedelta(0)
        total_min = int(offset.total_seconds()) // 60
        sign = "+" if total_min >= 0 else "-"
        absmin = abs(total_min)
        off_str = f"UTC{sign}{absmin // 60:02d}:{absmin % 60:02d}"
        name = local.tzname() or off_str
        return f"{name}, currently {off_str}"
    except Exception:
        return "this server"


def load_template(template_path):
    """Returns (template_text, {text, image, video}) default model names."""
    content = template_path.read_text(encoding="utf-8")

    def grab(name, fallback):
        m = re.search(r'(?<![A-Za-z_])' + name + r'\s*=\s*"([^"]*)"', content)
        return m.group(1) if m else fallback

    return content, {
        "text": grab("CURRENT_TEXT_MODEL", "z-ai/glm-5.3-flash"),
        "image": grab("CURRENT_IMAGE_MODEL", "google/gemini-3.1-flash-image-preview"),
        "video": grab("CURRENT_VIDEO_MODEL", "google/veo-3.1-lite"),
    }


def model_defaults(provider):
    t = CTX["defaults"]
    text = t["text"]
    if provider == "nanogpt" and text.startswith("z-ai/"):
        text = "zai-org/" + text[len("z-ai/"):]
    if provider == "openrouter":
        return {"text": text, "image": t["image"], "video": t["video"]}
    return {"text": text, "image": "nano-banana-2", "video": "google/gemini-omni-flash/v1.2"}


# Voice defaults per provider: voice, TTS model, transcription model.
VOICE_DEFAULTS = {
    "elevenlabs": {"voice": "", "tts": "eleven_v4_turbo", "stt": "scribe_v2"},
    "openrouter": {"voice": "george", "tts": "elevenlabs/eleven-v4-turbo",
                   "stt": "elevenlabs/scribe-v2"},
}


def new_state():
    return {
        "check_updates": False, "tz": "",
        "discord": "", "or_key": "", "ng_key": "", "provider": None,
        "text_model": "", "image_model": "", "video_model": "", "models_for": None,
        "voice_provider": None, "voice_for": None,
        "el_key": "", "voice_id": "", "tts_model": "", "stt_model": "",
        "vd_for": None,
        "voice_text_model": "", "_vtm_default": "", "phrase": "",
    }


def provider_of(st):
    """The default text provider implied by the keys entered."""
    if st["or_key"] and st["ng_key"]:
        return st["provider"] if st["provider"] in ("openrouter", "nanogpt") \
            else "openrouter"
    return "openrouter" if st["or_key"] else "nanogpt"


def check_tz(text):
    """Error message for a bad UTC offset, or None (blank = local time)."""
    text = text.strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return "Please enter a valid number (e.g. -5, +5.5, 0)."
    if not -12 <= val <= 14:
        return "UTC offset must be between -12 and +14."
    return None


def check_phrase(text):
    if text and not re.search(r"\s", text.strip()):
        return ("Phrase must be multiple words (single-word phrases are hard "
                "to recognize reliably and prone to false triggers).")
    return None


def final_answers(st):
    """Resolve the interview state into the values written to config.py
    (empty model fields fall back to their defaults)."""
    provider = provider_of(st)
    d = model_defaults(provider)
    voice = st["voice_provider"] or ""
    text_model = st["text_model"].strip() or d["text"]
    a = {
        "check_updates": st["check_updates"],
        "tz": st["tz"].strip() or "local",
        "discord": st["discord"].strip(),
        "or_key": st["or_key"].strip(),
        "ng_key": st["ng_key"].strip(),
        "provider": provider,
        "text_model": text_model,
        "image_model": st["image_model"].strip() or d["image"],
        "video_model": st["video_model"].strip() or d["video"],
        "voice_provider": voice,
        "el_key": "", "voice_id": "", "tts_model": "", "stt_model": "",
        "voice_text_model": text_model, "phrase": "",
    }
    if voice:
        vd = VOICE_DEFAULTS[voice]
        a["el_key"] = st["el_key"].strip() if voice == "elevenlabs" else ""
        a["voice_id"] = st["voice_id"].strip() or vd["voice"]
        a["tts_model"] = st["tts_model"].strip() or vd["tts"]
        a["stt_model"] = st["stt_model"].strip() or vd["stt"]
        a["voice_text_model"] = st["voice_text_model"].strip() or text_model
        a["phrase"] = st["phrase"].strip()
    return a


def summary_rows(a):
    rows = [("Startup Update Check",
             "interactive (offer to upgrade)" if a["check_updates"]
             else "advise-only (no prompt)")]
    if a["tz"] == "local":
        rows.append(("Timezone", "local (server time — %s)" % CTX["tz_hint"]))
    else:
        sign = "" if a["tz"][:1] in "+-" else "+"
        rows.append(("Timezone", "UTC%s%s" % (sign, a["tz"])))
    rows += [
        ("Discord Token", a["discord"]),
        ("OpenRouter Key", a["or_key"] or "(empty)"),
        ("NanoGPT Key", a["ng_key"] or "(empty)"),
        ("Default Provider", a["provider"]),
        ("Text Model", a["text_model"]),
        ("Image Model", a["image_model"]),
        ("Video Model", a["video_model"]),
        ("Voice Provider", a["voice_provider"] or "(disabled)"),
    ]
    if a["voice_provider"]:
        if a["voice_provider"] == "elevenlabs":
            rows.append(("ElevenLabs API Key", a["el_key"] or "(empty)"))
        rows += [
            ("Voice", a["voice_id"] or "(empty)"),
            ("Voice TTS Model", a["tts_model"]),
            ("Transcription Model", a["stt_model"]),
            ("Voice Text Model", a["voice_text_model"]),
            ("Live Voice Phrase", a["phrase"] or "(not set)"),
        ]
    return rows


def _q(value):
    """Escape a value for use inside a double-quoted Python string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _sub(pattern, value, content):
    """Keep groups 1 and 2 of the match; swap what lies between them."""
    return re.sub(pattern, lambda m: m.group(1) + _q(value) + m.group(2), content)


def generate_config(template, a):
    content = template

    # CHECK_FOR_UPDATES_AT_STARTUP — only when the user opted out of the
    # interactive update check; a yes answer keeps the template default
    # (True). Line-anchored so the explanatory comment is never touched.
    if not a["check_updates"]:
        content = re.sub(r'(?m)^(CHECK_FOR_UPDATES_AT_STARTUP\s*=\s*)True',
                         r'\g<1>False', content)

    content = _sub(r'(PROVIDER\s*=\s*os\.getenv\("PROVIDER",\s*")[^"]*("\))',
                   a["provider"], content)
    content = content.replace("REPLACE_WITH_DISCORD_TOKEN", _q(a["discord"]))
    content = content.replace("REPLACE_WITH_OPENROUTER_KEY", _q(a["or_key"]))
    content = _sub(r'(NANOGPT_KEY\s*=\s*os\.getenv\("NANOGPT_KEY",\s*")[^"]*("\))',
                   a["ng_key"], content)

    # ELEVENLABS_API_KEY is empty when voice runs on OpenRouter or is
    # disabled; VOICE_ID is the identifier for the chosen provider.
    content = content.replace("REPLACE_WITH_ELEVENLABS_API_KEY", _q(a["el_key"]))
    content = content.replace("REPLACE_WITH_VOICE_ID", _q(a["voice_id"]))

    # VOICE_MODE_PROVIDER — "elevenlabs", "openrouter", or "" (disabled).
    # Anchored to line start so commented template lines are never touched.
    content = _sub(r'(?m)^(VOICE_MODE_PROVIDER\s*=\s*")[^"]*(")',
                   a["voice_provider"], content)
    # TTS / transcription models only when voice is enabled; when disabled
    # the template default stays (inert).
    if a["tts_model"]:
        content = _sub(r'(?m)^(VOICE_TTS_MODEL\s*=\s*")[^"]*(")',
                       a["tts_model"], content)
    if a["stt_model"]:
        content = _sub(r'(?m)^(VOICE_TRANSCRIPTION_MODEL\s*=\s*")[^"]*(")',
                       a["stt_model"], content)

    content = content.replace('LIVE_VOICE_SEND_PHRASE = ""',
                              'LIVE_VOICE_SEND_PHRASE = "%s"' % _q(a["phrase"]))

    # The lookbehind keeps CURRENT_TEXT_MODEL from matching inside
    # VOICE_CURRENT_TEXT_MODEL.
    content = _sub(r'(?<![A-Za-z_])(CURRENT_TEXT_MODEL\s*=\s*")[^"]*(")',
                   a["text_model"], content)
    content = _sub(r'(CURRENT_IMAGE_MODEL\s*=\s*")[^"]*(")', a["image_model"], content)
    content = _sub(r'(CURRENT_VIDEO_MODEL\s*=\s*")[^"]*(")', a["video_model"], content)
    content = _sub(r'(VOICE_CURRENT_TEXT_MODEL\s*=\s*")[^"]*(")',
                   a["voice_text_model"], content)

    # TIMEZONE_OFFSET ("local" or a numeric UTC offset)
    tz_value = '"local"' if a["tz"] == "local" else a["tz"]
    content = re.sub(r'(TIMEZONE_OFFSET\s*=\s*)[^\s#]+',
                     lambda m: m.group(1) + tz_value, content)
    return content


def write_config(a):
    """Backs up an existing config.py, then writes the new one.
    Returns (backup_name or None, backup_warning or None)."""
    config_path, root_dir = CTX["config_path"], CTX["root_dir"]
    backup, warn = None, None
    if config_path.exists():
        try:
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            backup_path = root_dir / f"config.py_{stamp}"
            shutil.copy2(config_path, backup_path)
            backup = backup_path.name
        except Exception as e:
            warn = f"Could not create backup of 'config.py': {e}"
    with open(config_path, "w", encoding="utf-8") as f:
        f.write(generate_config(CTX["template"], a))
    return backup, warn


def ffmpeg_missing(a):
    return bool(a["voice_provider"]) and not shutil.which("ffmpeg")


FFMPEG_NOTE = ("Voice mode requires ffmpeg to be installed and on your PATH. "
               "See the Alcove OS installation manual: https://ai-alcove.neocities.org/")


# ============================================================
# Pages
# ============================================================

def confirm_quit():
    """True if the user really wants to leave."""
    pick = menu_page(
        "Leave setup?",
        lambda: [""] + para("Nothing has been written yet — your answers will be "
                            "lost and 'config.py' will not be modified.") + [""],
        [{"key": "1", "tag": "STAY", "label": "Keep going"},
         {"key": "2", "tag": "QUIT", "label": "Quit without writing", "danger": True}],
        footer="↑↓ move  ·  Enter: select  ·  Esc: keep going", esc=0, logo=False)
    return pick == 1


def page_welcome(st):
    def head():
        return ([""]
                + para("This wizard will guide you through setting up your "
                       "'config.py'.")
                + [""]
                + para("Answer the questions one page at a time. Esc steps back "
                       "to the previous page, and nothing is written until you "
                       "confirm on the final review page.", C_DIM)
                + [""])
    pick = menu_page("Welcome", head,
                     [{"key": "1", "tag": "BEGIN", "label": "Start configuring"},
                      {"key": "0", "tag": "", "label": "Quit", "dim": True,
                       "gap_before": True}],
                     footer="↑↓ move  ·  Enter: select  ·  Esc: quit", esc=1)
    return NEXT if pick == 0 else QUIT


def page_updates(st):
    def head():
        return ([""] + progress_lines()
                + para("When a newer version of Alcove is available, Alcove can "
                       "check for updates at startup and offer to download and "
                       "install them automatically.")
                + [""]
                + para("Note: the interactive update prompt is only intended for "
                       "MANUAL invocations — if a script auto-starts your server, "
                       "choose 'advise only', as the interactive prompt could hang "
                       "the launch. (Alcove will still advise you about new "
                       "versions; it just won't prompt.)", C_WARN)
                + [""])
    pick = menu_page("Update Check at Startup", head,
                     [{"key": "1", "tag": "ADVISE",
                       "label": "Advise only — never prompt"},
                      {"key": "2", "tag": "PROMPT",
                       "label": "Interactive — offer to download and install"}],
                     focus=1 if st["check_updates"] else 0)
    if pick is None:
        return BACK
    st["check_updates"] = pick == 1
    return NEXT


def page_timezone(st):
    f = Field("UTC offset", st["tz"],
              hint="Blank = this server's local time zone (DST-aware).",
              placeholder="blank = server local time", max_len=12)

    def intro():
        return (para("Enter your local time zone's UTC offset in hours "
                       "(e.g., -5 for EST, +1 for CET, +5.5 for IST, -3.5 for "
                       "Newfoundland), or leave it blank to use this server's "
                       "local time zone (%s)." % CTX["tz_hint"]))

    def validate():
        err = check_tz(f.value)
        return (0, err) if err else None

    res = form_page("Time Zone", intro, [f], validate)
    st["tz"] = f.value
    return res


def page_credentials(st):
    fields = [
        Field("Discord token", st["discord"],
              hint="Required. The token of your Discord bot."),
        Field("OpenRouter key", st["or_key"],
              hint="Optional if you enter a NanoGPT key. Needed to use "
                   "OpenRouter (and OpenRouter voice mode).",
              placeholder="optional"),
        Field("NanoGPT key", st["ng_key"],
              hint="Optional if you enter an OpenRouter key. Needed to use "
                   "NanoGPT.", placeholder="optional"),
    ]

    def validate():
        if not fields[0].value:
            return 0, "Discord token is required."
        if not (fields[1].value or fields[2].value):
            return 1, "You must enter at least one key (OpenRouter or NanoGPT)."
        return None

    res = form_page("Credentials",
                    para("Enter your Discord token and at least one LLM "
                         "provider key."),
                    fields, validate)
    st["discord"], st["or_key"], st["ng_key"] = (f.value for f in fields)
    return res


def page_provider(st):
    pick = menu_page(
        "Default Provider",
        lambda: [""] + progress_lines()
        + para("Both OpenRouter and NanoGPT keys were entered. Which one do you "
               "wish to use as the default provider?") + [""],
        [{"key": "1", "tag": "OPENROUTER", "label": "OpenRouter"},
         {"key": "2", "tag": "NANOGPT", "label": "NanoGPT"}],
        focus=1 if st["provider"] == "nanogpt" else 0)
    if pick is None:
        return BACK
    st["provider"] = "nanogpt" if pick == 1 else "openrouter"
    return NEXT


def page_models(st):
    provider = provider_of(st)
    d = model_defaults(provider)
    if st["models_for"] != provider:           # provider changed: fresh defaults
        st["text_model"], st["image_model"], st["video_model"] = \
            d["text"], d["image"], d["video"]
        st["models_for"] = provider

    def browse(kind):
        return ("Browse models:\n"
                "  NanoGPT    - https://nano-gpt.com/models/%s\n"
                "  OpenRouter - https://openrouter.ai/models?output_modalities=%s"
                % (kind, kind))

    fields = [
        Field("Text model", st["text_model"], hint=browse("text"),
              placeholder=d["text"]),
        Field("Image model", st["image_model"], hint=browse("image"),
              placeholder=d["image"]),
        Field("Video model", st["video_model"], hint=browse("video"),
              placeholder=d["video"]),
    ]
    res = form_page(
        "Default Models",
        lambda: para("These are the starting defaults for %s. Press Enter "
                     "to accept each one, or type a different model name."
                     % ("OpenRouter" if provider == "openrouter"
                        else "NanoGPT")),
        fields, lambda: None)
    st["text_model"], st["image_model"], st["video_model"] = \
        (f.value for f in fields)
    return res


def page_voice_provider(st):
    # Voice lets the companion speak in voice channels and transcribe voice
    # messages. OpenRouter voice bills through the existing OpenRouter key,
    # so it is only offered when OpenRouter is the default provider; with
    # NanoGPT it is ElevenLabs (the default) or disabled.
    provider = provider_of(st)
    if st["voice_for"] != provider:
        st["voice_for"], st["voice_provider"] = provider, None
    if provider == "openrouter":
        choices = [("openrouter", {"key": "1", "tag": "OPENROUTER",
                                   "label": "OpenRouter — billed with your existing key"}),
                   ("elevenlabs", {"key": "2", "tag": "ELEVENLABS",
                                   "label": "ElevenLabs — needs a separate API key"})]
        text = ("Since your default provider is OpenRouter, voice mode can run "
                "through OpenRouter (billed with your existing key — no extra "
                "signup), through ElevenLabs (requires a separate API key), or "
                "be disabled.")
    else:
        choices = [("elevenlabs", {"key": "1", "tag": "ELEVENLABS",
                                   "label": "ElevenLabs — needs a separate API key"})]
        text = ("Since your default provider is NanoGPT, voice mode runs through "
                "ElevenLabs (requires a separate API key) or can be disabled.")
    choices.append(("", {"key": "0", "tag": "", "label": "Disable voice mode",
                         "dim": True, "gap_before": True}))
    values = [v for v, _ in choices]
    current = st["voice_provider"] if st["voice_provider"] is not None else values[0]

    def head():
        return ([""] + progress_lines()
                + para("Voice mode lets your companion speak in voice channels "
                       "and transcribe your voice messages.", C_DIM)
                + [""] + para(text) + [""])

    pick = menu_page("Voice Mode Provider Selection", head,
                     [m for _, m in choices], focus=values.index(current))
    if pick is None:
        return BACK
    st["voice_provider"] = values[pick]
    return NEXT


def page_voice_details(st):
    vp = st["voice_provider"]
    vd = VOICE_DEFAULTS[vp]
    if st["vd_for"] != vp:                     # provider changed: fresh defaults
        st["voice_id"], st["tts_model"], st["stt_model"] = \
            vd["voice"], vd["tts"], vd["stt"]
        st["vd_for"] = vp

    if vp == "elevenlabs":
        fields = [
            Field("ElevenLabs API key", st["el_key"],
                  hint="Required for ElevenLabs voice mode."),
            Field("Voice ID", st["voice_id"],
                  hint="Required. The default voice ID to use with ElevenLabs."),
            Field("TTS model", st["tts_model"], placeholder=vd["tts"],
                  hint="The default eleven_v4_turbo is more expressive (and "
                       "expensive) than eleven_flash_v2_5, the low-latency "
                       "conversational model."),
            Field("Transcription model", st["stt_model"], placeholder=vd["stt"],
                  hint="The ElevenLabs voice transcription model."),
        ]
        extra = []
    else:
        fields = [
            Field("Voice", st["voice_id"], placeholder=vd["voice"],
                  hint="A voice NAME from OpenRouter (e.g. george, sarah, brian, "
                       "jessica), or a voice ID from ANY voice available on "
                       "elevenlabs.io."),
            Field("TTS model", st["tts_model"], placeholder=vd["tts"],
                  hint="The default elevenlabs/eleven-v4-turbo is the "
                       "high-quality model.\n"
                       "Other TTS models:\n"
                       "https://openrouter.ai/models?output_modalities=audio"),
            Field("Transcription model", st["stt_model"], placeholder=vd["stt"],
                  hint="The OpenRouter voice transcription model."),
        ]
        extra = ["OpenRouter bills voice mode through your existing OpenRouter "
                 "key — no separate ElevenLabs API key is needed."]

    def intro():
        lines = para("ℹ  " + FFMPEG_NOTE, C_WARN)
        for t in extra:
            lines += [""] + para(t)
        return lines

    def validate():
        if vp == "elevenlabs":
            if not fields[0].value:
                return 0, "ElevenLabs API key is required for ElevenLabs voice."
            if not fields[1].value:
                return 1, "Voice ID is required when using ElevenLabs."
        return None

    res = form_page("Voice Settings — " + ("ElevenLabs" if vp == "elevenlabs"
                                             else "OpenRouter"),
                    intro, fields, validate)
    vals = [f.value for f in fields]
    if vp == "elevenlabs":
        st["el_key"], st["voice_id"], st["tts_model"], st["stt_model"] = vals
    else:
        st["voice_id"], st["tts_model"], st["stt_model"] = vals
    return res


def page_voice_extras(st):
    # The voice text model follows the text model unless the user changed it.
    if not st["voice_text_model"] or st["voice_text_model"] == st["_vtm_default"]:
        st["voice_text_model"] = st["text_model"].strip() \
            or model_defaults(provider_of(st))["text"]
    st["_vtm_default"] = st["text_model"].strip() \
        or model_defaults(provider_of(st))["text"]

    fields = [
        Field("Voice text model", st["voice_text_model"],
              placeholder=st["_vtm_default"],
              hint="The text model used to generate responses for voice mode. "
                   "It starts out as your text model."),
        Field("Live voice phrase", st["phrase"], placeholder="optional",
              hint="When set, messages you speak in the live-voice channel are "
                   "saved WITHOUT a reply until one contains this phrase. The "
                   "phrase is stripped and your companion replies once over "
                   "everything said. Use a distinctive multi-word phrase, e.g. "
                   "\"please send\" or \"over to you\"."),
    ]

    def validate():
        err = check_phrase(fields[1].value)
        return (1, err) if err else None

    res = form_page(
        "Voice Text Model & Live Voice",
        para("Pick the text model for voice mode, and optionally a "
             "phrase that tells your companion you are done speaking."),
        fields, validate)
    st["voice_text_model"], st["phrase"] = (f.value for f in fields)
    return res


def confirm_overwrite():
    pick = menu_page(
        "Overwrite config.py?",
        lambda: [""] + para("A 'config.py' already exists at the target "
                            "location.", C_WARN, "1") + [""]
        + para("If you continue it will be replaced. A timestamped backup of the "
               "current file is saved next to it first.") + [""],
        [{"key": "1", "tag": "OVERWRITE", "label": "Back up and overwrite",
          "danger": True},
         {"key": "2", "tag": "KEEP", "label": "Keep the existing config.py"}],
        footer="↑↓ move  ·  Enter: select  ·  Esc: keep existing", focus=1, esc=1,
        logo=False)
    return pick == 0


# Edit menu: label -> step id to jump to
EDIT_TARGETS = [
    ("UPDATES", "Startup update check", "updates"),
    ("TIMEZONE", "Time zone", "timezone"),
    ("KEYS", "Discord token and API keys", "credentials"),
    ("MODELS", "Default provider and models", "provider"),
    ("VOICE", "Voice mode", "voice"),
]


def page_edit(st):
    items = [{"key": str(i + 1), "tag": tag, "label": label}
             for i, (tag, label, _t) in enumerate(EDIT_TARGETS)]
    pick = menu_page("Change a Setting",
                     [""] + para("Jump back to a section. Your answers are kept, "
                                 "and you'll return to the review page.") + [""],
                     items, esc=None)
    if pick is None:
        return None
    return ("goto", EDIT_TARGETS[pick][2])


def page_review(st):
    a = final_answers(st)
    rows = summary_rows(a)

    def head():
        _w, inner = W.layout()
        lw = max(len(k) for k, _ in rows)
        out = [""]
        for k, v in rows:
            out.append(style(k.ljust(lw), C_DIM) + "  "
                       + style(clip(v, max(8, inner - lw - 2)), C_TEXT))
        out.append("")
        return out

    items = [{"key": "1", "tag": "WRITE", "label": "Write config.py"},
             {"key": "2", "tag": "EDIT", "label": "Change a setting…"},
             {"key": "3", "tag": "RESET", "label": "Start over"},
             {"key": "0", "tag": "", "label": "Cancel", "dim": True,
              "gap_before": True}]
    focus = 0
    while True:
        pick = menu_page("Configuration Summary", head, items,
                         footer="↑↓ move  ·  Enter: select  ·  Esc: back",
                         focus=focus, esc=None, logo=False)
        if pick is None:
            return BACK
        focus = pick
        if pick == 0:
            if CTX["config_path"].exists() and not confirm_overwrite():
                continue
            return DONE
        if pick == 1:
            target = page_edit(st)
            if target:
                return target
        elif pick == 2:
            return RESET
        elif confirm_quit():
            return QUIT


# (step id, page function, applies(st) or None)
STEPS = [
    ("welcome", page_welcome, None),
    ("updates", page_updates, None),
    ("timezone", page_timezone, None),
    ("credentials", page_credentials, None),
    ("provider", page_provider, lambda st: bool(st["or_key"] and st["ng_key"])),
    ("models", page_models, None),
    ("voice", page_voice_provider, None),
    ("voice_details", page_voice_details, lambda st: bool(st["voice_provider"])),
    ("voice_extras", page_voice_extras, lambda st: bool(st["voice_provider"])),
    ("review", page_review, None),
]
_STEP_IDS = [s[0] for s in STEPS]


def run_flow(st):
    """Walk the pages. Returns DONE (write requested) or QUIT."""
    i, direction = 0, 1
    while 0 <= i < len(STEPS):
        sid, fn, applies = STEPS[i]
        if applies and not applies(st):
            i += direction
            continue
        visible = [k for k, (s, _f, ap) in enumerate(STEPS)
                   if s not in ("welcome", "review") and (ap is None or ap(st))]
        PROGRESS[:] = [visible.index(i) + 1, len(visible)] if i in visible else [0, 0]
        res = fn(st)
        if res == NEXT:
            i, direction = i + 1, 1
        elif res == BACK:
            i, direction = max(0, i - 1), -1
        elif res in (DONE, QUIT):
            return res
        elif res == RESET:
            st.clear()
            st.update(new_state())
            i, direction = 0, 1
        elif isinstance(res, tuple) and res[0] == "goto":
            i, direction = _STEP_IDS.index(res[1]), 1
    return QUIT


# ============================================================
# Finishing up
# ============================================================

def finish(st):
    """Write config.py and show the result. Returns (rc, scrollback_lines)."""
    a = final_answers(st)
    config_path = CTX["config_path"]
    try:
        backup, warn = write_config(a)
    except Exception as e:
        msg = "Error writing config.py: %s" % e
        menu_page("Something went wrong",
                  lambda: [""] + para(msg, C_ERR) + [""],
                  [{"key": "1", "tag": "EXIT", "label": "Exit"}],
                  footer="Enter: exit", esc=0, logo=False)
        return 1, [("✖ " + msg, "1;" + C_ERR)]

    lines = [("✔ Success! config.py has been generated.", "1;" + C_OK),
             ("  File created at: %s" % config_path, None)]
    if backup:
        lines.append(("  Safe backup: created %s" % backup, None))
    if warn:
        lines.append(("! " + warn, C_WARN))
    if ffmpeg_missing(a):
        lines += [("! Voice mode is configured but ffmpeg was not found on PATH.", C_WARN),
                  ("  Voice mode will not work until ffmpeg is installed.", C_WARN),
                  ("  See the Alcove OS installation manual: "
                   "https://ai-alcove.neocities.org/", C_WARN)]

    def head():
        out = [""] + para("✔ config.py has been generated!", C_OK, "1") + [""]
        out += para("File created at: %s" % config_path)
        if backup:
            out += [""] + para("Safe backup: created %s" % backup, C_DIM)
        if warn:
            out += [""] + para(warn, C_WARN)
        if ffmpeg_missing(a):
            out += [""] + para("Warning: voice mode is configured but ffmpeg was "
                               "not found on PATH. Voice mode will not work until "
                               "ffmpeg is installed. See the Alcove OS installation "
                               "manual: https://ai-alcove.neocities.org/", C_WARN)
        return out + [""]

    drain_input()
    play("success")
    menu_page("Setup Complete", head,
              [{"key": "1", "tag": "FINISH", "label": "Exit setup"}],
              footer="Enter: finish", esc=0)
    return 0, lines


# ============================================================
# Plain-terminal fallback (no interactive TTY)
# ============================================================

def plain_main():
    def ask(prompt, default="", required=False, check=None):
        while True:
            suffix = " [%s]" % default if default else ""
            val = input("%s%s: " % (prompt, suffix)).strip() or default
            if required and not val:
                print("  Error: this one is required.")
                continue
            err = check(val) if check else None
            if err:
                print("  Error: %s" % err)
                continue
            return val

    def ask_choice(prompt, options, default):
        while True:
            val = ask("%s (%s)" % (prompt, "/".join(options)), default).lower()
            if val in options:
                return val
            print("  Error: please type one of: %s." % ", ".join(options))

    def ask_yn(prompt, default):
        while True:
            val = ask(prompt + " (y/n)", "y" if default else "n").lower()
            if val in ("y", "yes"):
                return True
            if val in ("n", "no"):
                return False
            print("  Error: please answer 'y' or 'n'.")

    print("\nAlcove Configuration Wizard\n")
    while True:
        st = new_state()
        st["check_updates"] = ask_yn(
            "Check for updates at startup and offer to upgrade? "
            "(only for manual launches)", False)
        st["tz"] = ask("UTC offset in hours (e.g. -5, +1, +5.5), or Enter for "
                       "this server's local time (%s)" % CTX["tz_hint"],
                       check=check_tz)
        st["discord"] = ask("Discord token (required)", required=True)
        while True:
            st["or_key"] = ask("OpenRouter key (Enter to skip)")
            st["ng_key"] = ask("NanoGPT key (Enter to skip)")
            if st["or_key"] or st["ng_key"]:
                break
            print("  Error: you must enter at least one key (OpenRouter or NanoGPT).")
        if st["or_key"] and st["ng_key"]:
            st["provider"] = ask_choice("Default provider",
                                        ["openrouter", "nanogpt"], "openrouter")
        provider = provider_of(st)
        d = model_defaults(provider)
        st["text_model"] = ask("Default text model", d["text"])
        st["image_model"] = ask("Default image model", d["image"])
        st["video_model"] = ask("Default video model", d["video"])

        options = ["openrouter", "elevenlabs", "disable"] if provider == "openrouter" \
            else ["elevenlabs", "disable"]
        vp = ask_choice("Voice mode provider", options, options[0])
        st["voice_provider"] = "" if vp == "disable" else vp
        if vp != "disable":
            vd = VOICE_DEFAULTS[vp]
            print("  Note: " + FFMPEG_NOTE)
            if vp == "elevenlabs":
                st["el_key"] = ask("ElevenLabs API key", required=True)
                st["voice_id"] = ask("Voice ID", required=True)
            else:
                st["voice_id"] = ask("Voice name or ID", vd["voice"])
            st["tts_model"] = ask("Text-to-speech model", vd["tts"])
            st["stt_model"] = ask("Voice transcription model", vd["stt"])
            st["voice_text_model"] = ask("Voice text model", st["text_model"] or d["text"])
            st["phrase"] = ask("Live Voice send phrase (multi-word, Enter to skip)",
                               check=check_phrase)

        a = final_answers(st)
        print("\nConfiguration Summary\n")
        lw = max(len(k) for k, _ in summary_rows(a))
        for k, v in summary_rows(a):
            print("  %s  %s" % (k.ljust(lw), v))
        print()
        if ask_yn("Is everything correct?", True):
            break
        print("\nRestarting wizard...\n")

    if CTX["config_path"].exists():
        print("\nWarning: 'config.py' already exists at the target location.")
        if not ask_yn("Do you wish to overwrite it?", False):
            print("\nSetup cancelled. Existing 'config.py' was not modified.")
            return 0
    try:
        backup, warn = write_config(a)
    except Exception as e:
        print("Error writing config.py: %s" % e)
        return 1
    if backup:
        print("Safe backup: created %s" % backup)
    if warn:
        print("Warning: %s" % warn)
    print("\nSuccess! config.py has been generated at: %s\n" % CTX["config_path"])
    if ffmpeg_missing(a):
        print("Warning: voice mode is configured but ffmpeg was not found on PATH.")
        print("  " + FFMPEG_NOTE + "\n")
    return 0


# ============================================================
# Entry point
# ============================================================

def main():
    utils_dir = Path(__file__).parent.resolve()
    root_dir = utils_dir.parent.resolve()
    template_path = utils_dir / "config_template.py"
    if not template_path.exists():
        print(style("✖ Error: Config template not found at: %s" % template_path,
                    C_ERR, "1"))
        return 1
    template, defaults = load_template(template_path)
    CTX.update(root_dir=root_dir, config_path=root_dir / "config.py",
               template=template, defaults=defaults, tz_hint=_detect_local_tz())

    if not W.interactive():
        try:
            return plain_main()
        except (KeyboardInterrupt, EOFError):
            print("\nSetup cancelled. Existing configuration not modified.")
            return 1

    init_sound()
    st = new_state()
    rc, lines, outcome = 0, [], "quit"
    try:
        with KB:
            enter_screen()
            try:
                if run_flow(st) == DONE:
                    rc, lines = finish(st)
                    outcome = "done"
            except KeyboardInterrupt:
                outcome = "interrupted"
            finally:
                leave_screen()
    finally:
        SOUND.close()

    if outcome == "done":
        print()
        for text, code in lines:
            print(style(text, code) if code else text)
        print()
        return rc
    print()
    if outcome == "interrupted":
        print(style("! Setup cancelled by user. Existing configuration not modified.",
                    C_WARN, "1"))
    else:
        print(style("Setup cancelled. Existing 'config.py' was not modified.", C_DIM))
    print()
    return 1 if outcome == "interrupted" else 0


if __name__ == "__main__":
    sys.exit(main())
