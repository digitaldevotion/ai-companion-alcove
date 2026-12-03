#!/usr/bin/env python3
# ============================================
# Alcove — upgrade_ui.py
# Full-screen, arrow-key driven UI for utils/upgrade.py (the Upgrade
# Assistant). Builds on wizard.py: same look (logo, teal frame, white focus
# bar), same Sound / Keyboard classes, same keys (arrows / TAB / ENTER / ESC,
# number keys to jump, M toggles the click sounds).
#
# This module only presents things. upgrade.py owns the upgrade logic and
# the log file: everything the UI shows is ALSO written to the log through
# the `log_line` / `log_raw` callables handed to FullScreenUI, and the
# frames themselves are written to the real console stream underneath the
# upgrade's tee, so the log never contains ANSI escape codes.
# ============================================

import os
import sys
import textwrap
import threading
import time
from contextlib import contextmanager

import wizard as W

style, pad, center, clip = W.style, W.pad, W.center, W.clip
term_size = W.term_size
RST = W.RST
C_ACCENT, C_OK, C_ERR, C_WARN = W.C_ACCENT, W.C_OK, W.C_ERR, W.C_WARN
C_DIM, C_BORDER, C_TITLE = W.C_DIM, W.C_BORDER, W.C_TITLE
FOCUS = W.FOCUS
C_WHITE = "1;38;5;255"
INPUT_BG, INPUT_BG_FOCUS = "48;5;236", "48;5;238"
BTN = ("38;5;250", "48;5;238")

TAGLINE = "Upgrade Assistant"
WINDOW_TITLE = "Alcove Upgrade Assistant"
KEY_PGUP = getattr(W, "KEY_PGUP", "pgup")
KEY_PGDN = getattr(W, "KEY_PGDN", "pgdn")
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# Emoji are double-width on most terminals, which breaks the box borders.
# The log keeps the original text; the screen shows these single-width marks.
_SINGLE_WIDTH = (
    ("✅", "✔"), ("⬜", "–"), ("➕", "+"), ("⚠️", "!"), ("⚠", "!"),
    ("❌", "✖"), ("📦", "■"), ("\ufe0f", ""),
)
_MARK_STYLE = {
    "✅": ("✔", C_OK), "⬜": ("–", C_DIM), "➕": ("+", C_OK),
    "⚠": ("!", C_WARN), "⚠️": ("!", C_WARN), "❌": ("✖", C_ERR),
}


def set_branding(tagline, window_title=None):
    """Re-label the shared UI (logo tagline + terminal window title) for
    another tool built on it, e.g. the Input Agent Manager."""
    global TAGLINE, WINDOW_TITLE
    TAGLINE = tagline
    WINDOW_TITLE = window_title or ("Alcove " + tagline)


def single_width(text):
    for old, new in _SINGLE_WIDTH:
        text = text.replace(old, new)
    return text


# ============================================================
# Output goes to the REAL console stream (below upgrade.py's tee) so frames
# and escape codes never reach the log file.
# ============================================================

def _out():
    s = sys.stdout
    return getattr(s, "_stream", None) or s


def _write(text):
    try:
        o = _out()
        o.write(text)
        o.flush()
    except Exception:
        pass


# ============================================================
# Sound + keyboard
# ============================================================

SOUND = W.Sound.__new__(W.Sound)          # replaced in FullScreenUI.open()
SOUND.enabled = SOUND.available = False
KB = W.Keyboard()


def play(name):
    SOUND.play(name)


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


def _foot(text):
    if SOUND.available:
        text += "  ·  M: sound " + ("on" if SOUND.enabled else "off")
    return text


def _read(draw, timeout=0.3):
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


def _toggle_sound(key):
    if key in ("m", "M") and SOUND.available:
        SOUND.enabled = not SOUND.enabled
        play("select")
        return True
    return False


# ============================================================
# Terminal
# ============================================================

def enter_screen():
    if os.name == "nt":
        os.system("")                                  # enable VT escapes
    _write("\x1b[?1049h\x1b[?25l\x1b]0;" + WINDOW_TITLE + "\x07\x1b[2J")


def leave_screen():
    _write(RST + "\x1b[?25h\x1b[?1049l")


# ============================================================
# Text formatting
# ============================================================

def classify(text):
    """Style codes for one line of upgrade output."""
    s = text.strip()
    if s.startswith("──"):
        return (C_ACCENT, "1")
    if "❌" in s or s.startswith("✖"):
        return (C_ERR,)
    if "⚠" in s:
        return (C_WARN,)
    if s.startswith("? "):
        return (C_ERR,)
    if s.startswith("! "):
        return (C_WARN,)
    if s.startswith("+ ") or s.startswith("✅"):
        return (C_OK,)
    if s.startswith("~ ") or s.startswith("→ "):
        return (C_DIM,)
    if s.startswith(("cd ", "cd /d ", "sh ", "START.BAT", ".\\START.BAT", "mv ",
                     "ren ", "Rename-Item ", "python", "CHECK_FOR_UPDATES")):
        return (C_ACCENT,)
    return ()


def wrap_text(text, width):
    """Wrap one (unstyled) line to `width`, keeping its indentation."""
    text = single_width(text.rstrip())
    if not text.strip():
        return [""]
    indent = min(len(text) - len(text.lstrip()), max(0, width // 3))
    body = text.strip()
    # hang-indent list items ("+ x", "→ x", "1) x"); plain prose keeps its indent
    hang = 2 if (body[:2] in ("+ ", "~ ", "! ", "? ", "→ ", "• ")
                 or (len(body) > 2 and body[0].isdigit() and body[1] in ").")) else 0
    return textwrap.wrap(body, max(10, width), initial_indent=" " * indent,
                         subsequent_indent=" " * (indent + hang),
                         break_long_words=True, break_on_hyphens=False) or [""]


def fmt(raw_lines, width=None, codes=None):
    """Wrap + colour raw text lines so each fits the panel."""
    width = width or W.layout()[1]
    out = []
    for raw in raw_lines:
        c = classify(raw) if codes is None else codes
        for piece in wrap_text(raw, width):
            out.append(style(piece, *c) if c else piece)
    return out


# ============================================================
# Frame renderer
# ============================================================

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


def scroll_room(tail_len=1):
    """Body rows available to a logo-less page."""
    _cols, rows = term_size()
    return max(3, rows - 2 - tail_len - 2)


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
    _write("\x1b[H" + "\n".join(l + "\x1b[K" for l in out[:rows]) + "\x1b[J")


def buttons_line(labels, sel, inner):
    parts = []
    for i, label in enumerate(labels):
        text = "  %s  " % label
        parts.append(style(text, FOCUS) if i == sel else style(text, *BTN))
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
        label = clip(single_width(m["label"]), max(8, inner - (tag_w + key_w + 8)))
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


def menu_page(title, head, items, footer="↑↓ move  ·  Enter: select", focus=0,
              esc=None, tail=()):
    """Arrow-key menu under `head` (already formatted lines).

    Returns the chosen index, or `esc` when Esc is pressed."""
    head = list(head)
    keys = [m["key"] for m in items]
    n = len(items)
    typed, typed_at = "", 0.0

    def draw():
        body, fl = menu_lines(items, focus)
        render(title, head + body, len(head) + fl, tail, _foot(footer))

    draw()
    while True:
        key = _read(draw)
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
# Text input (one-line editor with horizontal scrolling)
# ============================================================

class TextInput:
    def __init__(self, value="", max_len=500):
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
        elif key == "\x15":                            # Ctrl-U
            self.value, self.pos = v[p:], 0
            return True
        elif key == "\x0b":                            # Ctrl-K
            self.value = v[:p]
            return True
        elif key == "\x17":                            # Ctrl-W
            j = p
            while j > 0 and v[j - 1] in " /\\":
                j -= 1
            while j > 0 and v[j - 1] not in " /\\":
                j -= 1
            self.value, self.pos = v[:j] + v[p:], j
            return True
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            if len(v) < self.max_len:
                self.value, self.pos = v[:p] + key + v[p:], p + 1
                return True
        return False

    def view(self, width):
        width = max(4, width)
        if self.pos < self.scroll:
            self.scroll = self.pos
        if self.pos > self.scroll + width - 1:
            self.scroll = self.pos - width + 1
        seg = self.value[self.scroll:self.scroll + width]
        cur = self.pos - self.scroll
        before, at, after = seg[:cur], seg[cur:cur + 1] or " ", seg[cur + 1:]
        used = len(before) + 1 + len(after)
        return (style(before, C_WHITE, INPUT_BG_FOCUS) + style(at, "30", "48;5;80")
                + style(after + " " * (width - used), C_WHITE, INPUT_BG_FOCUS))


def complete_path(value):
    """Tab completion: extend `value` to the common prefix of matching dirs."""
    p = os.path.expanduser(value)
    base, prefix = os.path.split(p)
    try:
        names = [n for n in os.listdir(base or ".")
                 if n.startswith(prefix) and os.path.isdir(os.path.join(base, n))
                 and (prefix.startswith(".") or not n.startswith("."))]
    except OSError:
        return value
    if not names:
        return value
    new = os.path.join(base, os.path.commonprefix(names))
    if len(names) == 1:
        new += os.sep
    return new


def input_page(title, head, label, initial, validate, footer="",
               hint="Type a folder path, or press Tab to complete it.",
               complete=True):
    """Prompt for a value (a folder path by default). `validate(text)` ->
    (state, message_lines) where state is "ok", "bad" or "empty". Returns the
    text, or None on Esc. `complete=False` turns Tab path completion off and
    `hint` replaces the idle help line (for non-path prompts)."""
    ti = TextInput(initial)
    head = list(head)
    foot = footer or ("Enter: continue  ·  Tab: complete path  ·  Esc: back"
                      if complete else "Enter: continue  ·  Esc: back")

    def draw():
        _w, inner = W.layout()
        state, msgs = validate(ti.value.strip())
        if state == "ok":
            m = [style("✔ " + msgs[0], C_OK)] if msgs else []
        elif state == "bad":
            m = [style(("✖ " if i == 0 else "  ") + t, C_ERR) for i, t in enumerate(msgs)]
        else:
            m = [style(hint, C_DIM)]
        row = style("▸ ", C_ACCENT, "1") + ti.view(inner - 2)
        render(title, head + [style(label, C_WHITE), row, ""] + m,
               tail=(), footer=foot)

    draw()
    while True:
        key = _read(draw, 0.3)
        if key == W.KEY_ENTER:
            state, _m = validate(ti.value.strip())
            if state == "ok":
                play("select")
                return ti.value.strip()
            play("error")
        elif key == W.KEY_ESCAPE:
            play("toggle")
            return None
        elif key == W.KEY_TAB and not complete:
            pass
        elif key == W.KEY_TAB:
            new = complete_path(ti.value)
            if new != ti.value:
                ti.value, ti.pos = new, len(new)
                play("toggle")
            else:
                play("error")
        elif key in (W.KEY_UP, W.KEY_DOWN, W.KEY_BACKTAB):
            pass
        elif ti.handle(key):
            play("move")
        draw()


# ============================================================
# Checklist (multi-select with descriptions)
# ============================================================

def checklist_page(title, head, items, footer="", selected=()):
    """Multi-select list. `items` are dicts: {"label", "desc" (optional),
    "note" (optional short tag such as "installed")}. Up/Down move, Space
    toggles, A selects all / none, Enter confirms, Esc cancels.

    Returns the list of selected indices (possibly empty), or None on Esc."""
    head = list(head)
    n = len(items)
    chosen = set(selected)
    focus = 0
    foot = footer or "Space: toggle  ·  A: all  ·  Enter: OK  ·  Esc: cancel"

    def draw():
        _w, inner = W.layout()
        lines, focus_line = [], 0
        for i, it in enumerate(items):
            mark = "[x]" if i in chosen else "[ ]"
            note = ("  (%s)" % it["note"]) if it.get("note") else ""
            row = " %s  %s%s" % (mark, clip(single_width(it["label"]), max(8, inner - 12)), note)
            if i == focus:
                focus_line = len(lines)
                lines.append(style(pad(row, inner), FOCUS))
            else:
                lines.append(" " + style(mark, C_OK if i in chosen else C_DIM) + "  "
                             + style(clip(single_width(it["label"]), max(8, inner - 12)), C_WHITE)
                             + (style(note, C_DIM) if note else ""))
            for piece in wrap_text(it.get("desc") or "", max(10, inner - 7)):
                if piece.strip():
                    lines.append("      " + style(piece.strip(), C_DIM))
            if i < n - 1:
                lines.append("")
        tail = [style("  %d of %d selected" % (len(chosen), n), C_ACCENT)]
        render(title, head + lines, len(head) + focus_line, tail, _foot(foot))

    drain_input()
    draw()
    while True:
        key = _read(draw)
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
        elif key == " ":
            chosen.symmetric_difference_update({focus})
            play("toggle")
        elif key in ("a", "A"):
            chosen = set() if len(chosen) == n else set(range(n))
            play("toggle")
        elif key == W.KEY_ESCAPE:
            play("toggle")
            return None
        elif _toggle_sound(key):
            pass
        elif key == W.KEY_ENTER:
            play("select")
            return sorted(chosen)
        draw()


# ============================================================
# Scrollable page (reports, next steps, errors)
# ============================================================

_KIND_SOUND = {"ok": "success", "error": "error", "warn": "toggle", "info": None}


def scroll_page(title, raw_lines, kind="info", button="Continue", at_end=False):
    """Show text lines; ↑↓ / PgUp / PgDn scroll, Enter or Esc continues."""
    drain_input()
    snd = _KIND_SOUND.get(kind)
    if snd:
        play(snd)
    offset = 10 ** 6 if at_end else 0          # draw() clamps it
    state = {"room": 3, "n": 0}

    def draw():
        nonlocal offset
        _w, inner = W.layout()
        lines = fmt(raw_lines, inner)
        room = scroll_room(1)
        state["room"], state["n"] = room, len(lines)
        offset = max(0, min(offset, len(lines) - room))
        view = lines[offset:offset + room]
        more = ""
        if len(lines) > room:
            more = "  ·  ↑↓ PgUp/PgDn: scroll (%d-%d of %d)" % (
                offset + 1, offset + len(view), len(lines))
        render(title, view, tail=[buttons_line([button], 0, inner)],
               footer=_foot("Enter: " + button.lower() + more), logo=False)

    draw()
    while True:
        key = _read(draw)
        room, n = state["room"], state["n"]
        old = offset
        if key == W.KEY_UP:
            offset -= 1
        elif key == W.KEY_DOWN:
            offset += 1
        elif key in (KEY_PGUP, "b"):
            offset -= max(1, room - 1)
        elif key in (KEY_PGDN, " "):
            offset += max(1, room - 1)
        elif key == W.KEY_HOME:
            offset = 0
        elif key == W.KEY_END:
            offset = max(0, n - room)
        elif key in (W.KEY_ENTER, W.KEY_ESCAPE):
            play("select")
            return
        elif _toggle_sound(key):
            pass
        offset = max(0, min(offset, max(0, n - room)))
        if offset != old:
            play("move")
        draw()


# ============================================================
# The UI object used by upgrade.py
# ============================================================

class FullScreenUI:
    """Implements the same interface as upgrade.PlainUI, full-screen."""

    interactive = True

    def __init__(self, log_line, log_raw):
        self.log_line = log_line          # callable(text): log only, adds newline
        self.log_raw = log_raw            # callable(text): log only, as-is
        self.lock = threading.Lock()
        self.buf, self.collecting = [], False
        self.rows, self.cur = [], None
        self.migrating = False
        self.in_alt = False
        self.kb_on = False
        self.passthrough = False
        self.summary = []

    # ---- lifecycle ----------------------------------------------------
    def open(self):
        global SOUND
        SOUND = W.Sound()
        KB.__enter__()
        self.kb_on = True
        enter_screen()
        self.in_alt = True

    def close(self):
        global SOUND
        if self.in_alt:
            leave_screen()
            self.in_alt = False
        if self.kb_on:
            KB.__exit__(None, None, None)
            self.kb_on = False
        try:
            SOUND.close()
        except Exception:
            pass
        SOUND = W.Sound.__new__(W.Sound)
        SOUND.enabled = SOUND.available = False

    def set_summary(self, lines):
        self.summary = list(lines)

    def farewell(self):
        """Leave the key facts in the scrollback after the screen closes."""
        if not self.summary:
            return
        out = _out()
        for text in self.summary:
            c = classify(text)
            out.write("  " + (style(text, *c) if c else text) + "\n")
        out.flush()

    # ---- plain text channel -------------------------------------------
    def line(self, text=""):
        for part in str(text).split("\n"):
            if self.passthrough:
                print(part)                    # real console (+ tee -> log)
                continue
            self.log_line(part)
            if self.collecting:
                self.buf.append(part)

    def note(self, text):
        self.log_line(text)

    def begin_page(self):
        self.buf, self.collecting = [], True

    def end_page(self, title, kind="info", pause=None):
        lines, self.buf, self.collecting = self.buf, [], False
        scroll_page(title, lines or [""], kind,
                    "Exit" if kind == "error" else "Continue")

    # ---- prompts ------------------------------------------------------
    def intro(self, banner, new_dir, old_home, log_path):
        for text in banner:
            self.log_line(text)
        _w, inner = W.layout()
        head = [""] + fmt(["This assistant migrates your personal files and settings "
                           "from an existing Alcove installation into this new one."],
                          inner, ())
        head += [""] + fmt(["NEW install:  " + str(new_dir)], inner, ())
        if old_home:
            head += fmt(["OLD install:  " + str(old_home)], inner, ())
        if log_path:
            head += [""] + fmt(["Log file: " + str(log_path)], inner, (C_DIM,))
        head.append("")
        pick = menu_page("Welcome", head,
                         [{"key": "1", "tag": "BEGIN", "label": "Start the upgrade"},
                          {"key": "0", "tag": "", "label": "Quit", "dim": True,
                           "gap_before": True}],
                         footer="↑↓ move  ·  Enter: select  ·  Esc: quit", esc=1)
        if pick != 0:
            raise KeyboardInterrupt

    def confirm(self, title, lines, question, yes="Yes", no="No", plain_show=True):
        for text in list(lines) + [question]:
            self.log_line(text)
        _w, inner = W.layout()
        shown_q = question.replace(" (Y/N)", "")
        lines = list(lines)
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        head = [""] + fmt(lines, inner) + ([""] if lines else []) \
            + fmt([shown_q], inner, (C_WHITE,)) + [""]
        pick = menu_page(title, head,
                         [{"key": "1", "tag": "YES", "label": yes},
                          {"key": "2", "tag": "NO", "label": no}],
                         footer="↑↓ move  ·  Enter: select  ·  Esc: no", esc=1)
        return pick == 0

    def pick_old_dir(self, candidates, validate, initial):
        _w, inner = W.layout()
        if candidates:
            self.log_line("   Previous Alcove directories found in parent folder:")
            for d in candidates:
                self.log_line("      • %s" % d)

        def check(text):
            if not text:
                return "empty", []
            ok_dir, err = validate(text)
            if err:
                return "bad", [e.replace("❌", "").strip() for e in err if e.strip()]
            return "ok", ["Alcove installation found: %s" % ok_dir]

        while True:
            if candidates:
                shown = candidates[-9:]
                items = []
                for i, d in enumerate(shown):
                    try:
                        when = time.strftime("%Y-%m-%d", time.localtime(
                            os.path.getmtime(os.path.join(str(d), "config.py"))))
                    except OSError:
                        when = ""
                    items.append({"key": str(i + 1), "tag": "FOUND",
                                  "label": "%s   (%s)" % (os.path.basename(str(d)), when)})
                items.append({"key": "0", "tag": "TYPE", "gap_before": True,
                              "label": "Enter a path…"})
                head = [""] + fmt(["Previous Alcove installations were found next to "
                                   "this one. Pick the one to upgrade from:"], inner, ()) + [""]
                pick = menu_page("Which installation to upgrade from?", head, items,
                                 footer="↑↓ move  ·  Enter: select  ·  0-9: jump  ·  Esc: quit",
                                 focus=len(items) - 2 if len(items) > 1 else 0)
                if pick is None:
                    raise KeyboardInterrupt
                if pick < len(shown):
                    return str(shown[pick])
            head = [""] + fmt(["Enter the path to your PREVIOUS Alcove directory "
                               "(the one to upgrade from)."], inner, ()) + [""]
            got = input_page("Previous Alcove directory", head, "Path", initial, check)
            if got is not None:
                return got
            if not candidates:
                raise KeyboardInterrupt

    def confirm_start(self, old_dir, new_dir, interactive_pick):
        for text in ("", "OLD directory: ", str(old_dir), "", "NEW directory: ",
                     str(new_dir), ""):
            self.log_line(text)
        if not interactive_pick:
            return True
        _w, inner = W.layout()
        head = [""] + fmt(["Ready to migrate your personal files and settings."], inner, ())
        head += ["", style("OLD (copy from)", C_DIM)] + fmt(["  " + str(old_dir)], inner, (C_WHITE,))
        head += ["", style("NEW (copy into)", C_DIM)] + fmt(["  " + str(new_dir)], inner, (C_WHITE,))
        head += [""]
        pick = menu_page("Ready to upgrade", head,
                         [{"key": "1", "tag": "START", "label": "Start the upgrade"},
                          {"key": "2", "tag": "BACK", "label": "Choose a different folder"},
                          {"key": "0", "tag": "", "label": "Cancel", "dim": True,
                           "gap_before": True}],
                         footer="↑↓ move  ·  Enter: select  ·  Esc: cancel", esc=2)
        if pick == 0:
            return True
        if pick == 1:
            return False
        raise KeyboardInterrupt

    def choose_disposition(self, info_lines, option_lines, compact_lines=()):
        for text in list(info_lines) + list(option_lines):
            self.log_line(text)
        _w, inner = W.layout()
        head = fmt(info_lines, inner) + fmt(list(compact_lines), inner, ()) + [""]
        pick = menu_page("What to do with the old install?", head,
                         [{"key": "1", "tag": "SWAP",
                           "label": "Save old as backup; new takes its name"},
                          {"key": "2", "tag": "KEEP",
                           "label": "Leave both where they are"}],
                         footer="↑↓ move  ·  Enter: select  ·  Esc: leave both",
                         focus=1, esc=1)             # KEEP is the default
        return "1" if pick == 0 else "2"

    # ---- steps / checklist --------------------------------------------
    def step(self, label):
        self.log_raw("   %s ... " % label)
        if not self.migrating:
            _w, inner = W.layout()
            render("Working…", [""] + fmt(["%s ..." % label], inner, (C_ACCENT,)), footer="")
        return _Step(self, label)

    def _step_done(self, label, mark, text):
        tail = mark + ((" " + text) if text else "")
        self.log_raw(tail + "\n")
        if self.collecting:
            self.buf.append("   %s ... %s" % (label, tail))
        with self.lock:
            if self.cur is not None:
                self.cur["mark"], self.cur["text"] = mark, text

    def task(self, name):
        with self.lock:
            self._finish_cur()
            for r in self.rows:
                if r["name"] == name:
                    r["state"] = "running"
                    self.cur = r
                    return

    def task_result(self, mark, text=""):
        with self.lock:
            if self.cur is not None:
                self.cur["mark"], self.cur["text"] = mark, text

    def _finish_cur(self, failed=False):
        r = self.cur
        if r is not None:
            r["state"] = "done"
            if failed:
                r["mark"], r["text"] = "❌", "failed"
            elif not r["mark"]:
                r["mark"] = "✅"
        self.cur = None

    def _check_lines(self, tick=0):
        _w, inner = W.layout()
        with self.lock:
            rows = [dict(r) for r in self.rows]
        lw = max([len(r["label"]) for r in rows] + [8])
        out = [""]
        for r in rows:
            label = r["label"].ljust(lw)
            if r["state"] == "pending":
                out.append("  " + style("·", C_DIM) + "  " + style(label, C_DIM))
            elif r["state"] == "running":
                out.append("  " + style(SPINNER[tick % len(SPINNER)], C_ACCENT, "1")
                           + "  " + style(label, C_WHITE))
            else:
                glyph, code = _MARK_STYLE.get(r["mark"], ("✔", C_OK))
                text = clip(single_width(r["text"]), max(4, inner - lw - 6))
                out.append("  " + style(glyph, code, "1") + "  " + label + "  "
                           + style(text, C_DIM))
        out.append("")
        return out

    def run_migration(self, fn, tasks):
        with self.lock:
            self.rows = [dict(name=n, label=l, state="pending", mark="", text="")
                         for n, l in tasks]
            self.cur = None
        self.begin_page()
        self.migrating = True
        box = {}

        def target():
            try:
                box["r"] = fn()
            except BaseException as exc:               # re-raised on the UI thread
                box["e"] = exc

        th = threading.Thread(target=target, daemon=True)
        th.start()
        tick, seen = 0, 0
        while th.is_alive():
            render("Upgrading", self._check_lines(tick),
                   footer=_foot("Working — please don't close this window"))
            with self.lock:
                done = sum(1 for r in self.rows if r["state"] == "done")
            if done > seen:
                seen = done
                play("toggle")
            tick += 1
            key = KB.read_key(0.1)
            if key is not None:
                _toggle_sound(key)
        th.join()
        self.migrating = False
        res = box.get("r")
        failed = "e" in box or (isinstance(res, tuple) and res and res[0] != 0)
        with self.lock:
            self._finish_cur(failed=failed)
        if "e" in box:
            raise box["e"]
        return res

    def review_results(self, rc, report, backup_name):
        lines, self.buf, self.collecting = self.buf, [], False
        if rc != 0:
            scroll_page("Upgrade failed", lines or [""], "error", "Exit", at_end=True)
            return
        _w, inner = W.layout()
        r = report or {}

        def n(key):
            v = r.get(key, 0)
            return len(v) if hasattr(v, "__len__") else int(v or 0)

        summ = []
        summ += fmt(["%d settings kept from your old config" % n("preserved")], inner, ())
        if n("renamed"):
            summ += fmt(["%d renamed (old values carried over)" % n("renamed")], inner, ())
        summ += fmt(["%d already matched the new template" % n("unchanged")], inner, (C_DIM,))
        if n("added"):
            summ += fmt(["+ %d NEW settings added - review them in config.py" % n("added")],
                        inner, (C_OK,))
        if n("overridden"):
            summ += fmt(["! %d force-replaced with the template value" % n("overridden")],
                        inner, (C_WARN,))
        if n("removed"):
            summ += fmt(["? %d old settings are not in the new template "
                         "(kept in your backup)" % n("removed")], inner, (C_ERR,))
        if backup_name:
            summ += fmt(["Config backup: %s" % backup_name], inner, (C_DIM,))
        summ.append("")
        items = [{"key": "1", "tag": "NEXT", "label": "Continue"},
                 {"key": "2", "tag": "DETAILS", "label": "Review the full list of changes"}]
        focus = 1 if (n("added") or n("removed") or n("overridden")) else 0
        drain_input()
        play("success")
        while True:
            pick = menu_page("Files copied, settings merged",
                             self._check_lines() + summ, items,
                             footer="↑↓ move  ·  Enter: select  ·  Esc: continue",
                             focus=focus, esc=0)
            if pick == 1:
                scroll_page("What changed", lines or [""], "info", "Back")
                focus = 0
                continue
            break

    # ---- running a console program (install_deps) ---------------------
    @contextmanager
    def suspended(self, title, prompt=True):
        if not self.in_alt:
            yield
            return
        leave_screen()
        KB.__exit__(None, None, None)
        self.in_alt = self.kb_on = False
        os.system("cls" if os.name == "nt" else "clear")
        bar = "─" * (W.layout()[0] - 2)
        _write(style("╭" + bar + "╮", C_BORDER) + "\n"
               + style("│", C_BORDER) + style(pad("  " + clip(title, len(bar) - 2), len(bar)), C_TITLE)
               + style("│", C_BORDER) + "\n" + style("╰" + bar + "╯", C_BORDER) + "\n\n")
        self.passthrough = True
        try:
            yield
        finally:
            self.passthrough = False
        if prompt:
            _write("\n" + style("  " + "─" * (W.layout()[0] - 4), C_DIM) + "\n")
            try:
                input(style("  Press ENTER to return to the upgrade assistant...", C_DIM))
            except (EOFError, KeyboardInterrupt):
                pass
        drain_input()
        KB.__enter__()
        self.kb_on = True
        enter_screen()
        self.in_alt = True


class _Step:
    def __init__(self, ui, label):
        self.ui, self.label = ui, label

    def done(self, mark, text=""):
        self.ui._step_done(self.label, mark, text)
