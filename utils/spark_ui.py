#!/usr/bin/env python3
"""Full-screen UI toolkit for Alcove Spark.

Builds on utils/wizard.py (keyboard handling, sound player, ANSI helpers) and
adds a warm "ember" colour scheme, a framed page renderer, inline text
inputs, choice inputs and arrow-key menus. Standard library only.
"""

import io
import math
import os
import random
import struct
import sys
import time
import wave

import wizard as W

style, vlen, pad, center, clip = W.style, W.vlen, W.pad, W.center, W.clip
term_size = W.term_size

# ============================================================
# Styling (warm palette — same building blocks as the wizard)
# ============================================================

RST = W.RST
C_OK, C_ERR, C_WARN, C_DIM = W.C_OK, W.C_ERR, W.C_WARN, W.C_DIM
C_BORDER = "38;5;130"
C_TITLE = "1;38;5;223"
C_HOT = "38;5;214"
C_TEXT = "38;5;252"
C_WHITE = "1;38;5;255"
FOCUS = "1;30;48;5;214"
FOCUS_DANGER = W.FOCUS_DANGER
BTN = ("38;5;250", "48;5;238")
INPUT_BG, INPUT_BG_FOCUS = "48;5;236", "48;5;238"

BANNER_GLYPHS = {
    "A": ("▄▀█", "█▀█"), "L": ("█░░", "█▄▄"), "C": ("█▀▀", "█▄▄"),
    "O": ("█▀█", "█▄█"), "V": ("█░█", "▀▄▀"), "E": ("█▀▀", "██▄"),
    "S": ("█▀", "▄█"), "P": ("█▀█", "█▀▀"), "R": ("█▀█", "█▀▄"),
    "K": ("█▄▀", "█░█"),
}
TAGLINE = "✧  Grow a new companion with just a simple Spark.  ✧"


def block_text(words):
    """Render words in the two-row block font -> (top, bottom) plain text."""
    top, bottom = [], []
    for word in words:
        top.append(" ".join(BANNER_GLYPHS[ch][0] for ch in word))
        bottom.append(" ".join(BANNER_GLYPHS[ch][1] for ch in word))
    return "   ".join(top), "   ".join(bottom)


def banner_lines(width):
    top, bottom = block_text(["ALCOVE", "SPARK"])
    return [center(style(top, "1", "38;5;220"), width),
            center(style(bottom, "1", "38;5;202"), width)]


STARS = ["·", " ", "˚", "✧", "✦", "✧", "˚", " "]
STAR_COLORS = ["38;5;220", "38;5;208", "38;5;213", "38;5;81"]


def sparkle_line(width, phase):
    """A twinkling row of stars; call with an increasing phase to animate."""
    cells = []
    for i in range(width):
        if i % 3 == 1:
            k = i // 3
            ch = STARS[(phase // 2 + k * 5) % len(STARS)]
            cells.append(style(ch, STAR_COLORS[(k + phase // 6) % 4])
                         if ch != " " else " ")
        else:
            cells.append(" ")
    return "".join(cells)


# ============================================================
# Sound
# ============================================================

def _wav(ms, fn, rate=22050):
    n = int(rate * ms / 1000)
    frames = bytearray()
    for i in range(n):
        v = fn(i / rate, i / max(1, n))
        frames += struct.pack("<h", int(max(-1.0, min(1.0, v)) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def _spark_sound():
    phase = [0.0]

    def fn(t, p):
        phase[0] += 2 * math.pi * (900 + 2600 * p) / 22050
        return math.sin(phase[0]) * math.exp(-3.0 * p) * 0.35
    return _wav(170, fn)


def _ignite_sound():
    lp, rumble = [0.0], [0.0]

    def fn(t, p):
        a = 0.03 + 0.45 * p
        lp[0] += a * (random.uniform(-1, 1) - lp[0])
        env = p / 0.25 if p < 0.25 else math.exp(-3.2 * (p - 0.25))
        rumble[0] = math.sin(2 * math.pi * 70 * t)
        return (lp[0] * 3.2 + rumble[0] * 0.25) * env * 0.55
    return _wav(950, fn)


def _crackle_sound(seed):
    r = random.Random(seed)
    clicks = [(r.uniform(0, 0.045), r.uniform(0.35, 0.9))
              for _ in range(r.randint(2, 4))]

    def fn(t, p):
        v = 0.0
        for ct, amp in clicks:
            if t >= ct:
                v += amp * random.uniform(-1, 1) * math.exp(-(t - ct) * 700)
        return v * 0.7
    return _wav(75, fn)


def spark_sounds():
    return {
        "key": [(None, 2, 0.35), (2700, 7, 0.20)],
        "spark": _spark_sound(),
        "ignite": _ignite_sound(),
        "crackle0": _crackle_sound(1),
        "crackle1": _crackle_sound(2),
        "crackle2": _crackle_sound(3),
        "error": [(190, 130, 0.55)],
    }


SOUND = W.Sound.__new__(W.Sound)      # replaced by init_sound(); safe early
SOUND.enabled = SOUND.available = False
_last_key_tick = 0.0


def init_sound():
    global SOUND
    SOUND = W.Sound(extra=spark_sounds())
    return SOUND


def play(name):
    SOUND.play(name)


def key_tick():
    """Soft typing click, throttled so fast typing/pasting stays quiet."""
    global _last_key_tick
    now = time.monotonic()
    if now - _last_key_tick > 0.045:
        _last_key_tick = now
        SOUND.play("key")


# ============================================================
# Terminal
# ============================================================

KB = W.Keyboard()


_in_alt = False        # leave_screen() must not emit a second 1049l


def enter_screen():
    global _in_alt
    if os.name == "nt":
        os.system("")                              # enable VT escapes
    sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b]0;Alcove Spark\x07\x1b[2J")
    sys.stdout.flush()
    _in_alt = True


def leave_screen():
    global _in_alt
    sys.stdout.write(RST + "\x1b[?25h" + ("\x1b[?1049l" if _in_alt else ""))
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


# ============================================================
# Frame renderer
# ============================================================

def _window(lines, focus, room):
    if len(lines) <= room:
        return lines
    room = max(1, room)
    start = max(0, min(focus - room // 2, len(lines) - room))
    view = list(lines[start:start + room])
    if room >= 3:
        if start > 0:
            view[0] = style("  ↑ more", C_DIM)
        if start + room < len(lines):
            view[-1] = style("  ↓ more", C_DIM)
    return view


def render(title, head=(), body=(), tail=(), footer="", focus=0, banner=True):
    """Draw one frame: banner, a bordered panel and a footer.

    head/tail are always shown; body scrolls to keep line `focus` visible.
    On short terminals the banner and spacer lines are dropped first."""
    cols, rows = term_size()
    width, inner = W.layout()
    border = lambda t: style(t, C_BORDER)
    t = clip(title, width - 8)
    top = (border("╭─ ") + style(t, C_TITLE)
           + border(" " + "─" * max(1, width - 5 - len(t)) + "╮"))
    bottom = border("╰" + "─" * (width - 2) + "╯")
    boxed = lambda l: border("│") + " " + pad(l, inner) + " " + border("│")
    ban = banner_lines(width)
    foot = [center(style(clip(footer, width), C_DIM), width)] if footer else []
    head, body, tail = list(head), list(body), list(tail)

    room, show, gap = 0, banner, 1
    for show, gap in ((banner, 1), (banner, 0), (False, 1), (False, 0)):
        fixed = ((len(ban) + gap) if show else 0) + 2 + len(head) + len(tail) \
            + (gap if foot else 0) + len(foot)
        room = rows - fixed
        if room >= len(body):
            break
    view = _window(body, focus, max(1, room))
    chosen = ((ban + [""] * gap) if show else []) + [top] \
        + [boxed(l) for l in head + view + tail] + [bottom] \
        + ([""] * gap if foot else []) + foot
    topmargin = max(0, (rows - len(chosen)) // 5) if len(chosen) < rows else 0
    margin = " " * max(0, (cols - width) // 2)
    lines = [""] * topmargin + [margin + l for l in chosen]
    sys.stdout.write("\x1b[H" + "\n".join(l + "\x1b[K" for l in lines[:rows])
                     + "\x1b[J")
    sys.stdout.flush()


def wrap(text, width):
    import textwrap
    return textwrap.wrap(text, max(10, width)) or [""]


def stepper(n, total):
    dots = " ".join(style("●", C_HOT) if i < n else style("○", C_DIM)
                    for i in range(total))
    return style("Step %d of %d   " % (n, total), C_DIM) + dots


# ============================================================
# Inputs
# ============================================================

class TextInput:
    """A one-line editor with horizontal scrolling."""

    def __init__(self, value="", max_len=300):
        self.max_len = max_len
        self.value = value[:max_len]
        self.pos = len(self.value)
        self.scroll = 0

    def handle(self, key):
        """Returns 2 if the text changed, 1 if only the cursor moved, else 0."""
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
            if not p:
                return 0
            self.value, self.pos = v[:p - 1] + v[p:], p - 1
            return 2
        elif key == W.KEY_DELETE:
            if p >= len(v):
                return 0
            self.value = v[:p] + v[p + 1:]
            return 2
        elif key == "\x15":                        # Ctrl-U: kill to start
            self.value, self.pos = v[p:], 0
            return 2
        elif key == "\x0b":                        # Ctrl-K: kill to end
            self.value = v[:p]
            return 2
        elif key == "\x17":                        # Ctrl-W: kill word
            j = p
            while j > 0 and v[j - 1] == " ":
                j -= 1
            while j > 0 and v[j - 1] != " ":
                j -= 1
            self.value, self.pos = v[:j] + v[p:], j
            return 2
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            if len(v) >= self.max_len:
                return 0
            self.value, self.pos = v[:p] + key + v[p:], p + 1
            return 2
        else:
            return 0
        return 1

    def view(self, width, focused, bg=INPUT_BG, placeholder=""):
        """Styled string of exactly `width` visible characters."""
        width = max(4, width)
        bgf = INPUT_BG_FOCUS if focused else bg
        if not focused:
            if self.value:
                return style(pad(clip(self.value, width), width), C_TEXT, bgf)
            return style(pad(clip(placeholder, width), width), "38;5;241", bgf)
        if self.pos < self.scroll:
            self.scroll = self.pos
        if self.pos > self.scroll + width - 1:
            self.scroll = self.pos - width + 1
        seg = self.value[self.scroll:self.scroll + width]
        cur = self.pos - self.scroll
        before, at, after = seg[:cur], seg[cur:cur + 1] or " ", seg[cur + 1:]
        used = len(before) + 1 + len(after)
        return (style(before, C_WHITE, bgf) + style(at, "30", "48;5;214")
                + style(after + " " * (width - used), C_WHITE, bgf))


PRONOUN_PRESETS = ["she/her", "he/him", "they/them", "she/they", "he/they",
                   "they/she", "they/he"]


class ChoiceInput:
    """Pick from presets with ←/→, or choose 'Other…' and type a value."""

    def __init__(self, value="", presets=PRONOUN_PRESETS):
        self.presets = list(presets)
        self.options = ["(not specified)"] + self.presets + ["Other…"]
        self.custom = TextInput("", 40)
        if not value:
            self.idx = 0
        elif value in self.presets:
            self.idx = 1 + self.presets.index(value)
        else:
            self.idx = len(self.options) - 1
            self.custom = TextInput(value, 40)

    @property
    def in_custom(self):
        return self.idx == len(self.options) - 1

    @property
    def value(self):
        if self.idx == 0:
            return ""
        if self.in_custom:
            return self.custom.value.strip()
        return self.presets[self.idx - 1]

    def handle(self, key):
        """Returns 2 (typed), 1 (changed/moved) or 0 (not handled)."""
        n = len(self.options)
        if self.in_custom:
            if (key == W.KEY_LEFT and self.custom.pos == 0) or \
               (key == W.KEY_BACKSPACE and not self.custom.value):
                self.idx = n - 2
                return 1
            if key == W.KEY_RIGHT and self.custom.pos == len(self.custom.value):
                return 1
            return self.custom.handle(key)
        if key == W.KEY_LEFT:
            self.idx = (self.idx - 1) % n
            return 1
        if key in (W.KEY_RIGHT, " "):
            self.idx = (self.idx + 1) % n
            return 1
        if isinstance(key, str) and len(key) == 1 and key.isprintable():
            self.idx = n - 1                       # start typing -> "Other…"
            return self.custom.handle(key)
        return 0

    def view(self, width, focused):
        bgf = INPUT_BG_FOCUS if focused else INPUT_BG
        if self.in_custom:
            if focused:
                lead = "Other: "
                return style(lead, C_DIM, bgf) + \
                    self.custom.view(width - len(lead), True)
            return self.custom.view(width, False, placeholder="Other…")
        label = self.options[self.idx]
        if focused:
            text = "‹ %s ›" % label
            return style(pad(text, width), C_WHITE, bgf)
        color = "38;5;241" if self.idx == 0 else C_TEXT
        return style(pad("  " + label, width), color, bgf)


def buttons_line(labels, sel, focused, inner):
    parts = []
    for i, label in enumerate(labels):
        text = "  %s  " % label
        if focused and i == sel:
            parts.append(style(text, FOCUS))
        else:
            parts.append(style(text, *BTN))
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
            code = FOCUS_DANGER if m.get("danger") else FOCUS
            lines.append(style(pad(" %s  %s  %s" % (key, tag, label), inner),
                               code))
        else:
            tag_code = C_ERR if m.get("danger") else C_HOT
            label_style = (C_ERR,) if m.get("danger") else \
                ((C_DIM,) if m.get("dim") else ())
            lines.append(" " + style(key, C_WHITE) + "  "
                         + style(tag, tag_code, "1") + "  "
                         + style(label, *label_style))
    return lines, focus_line


def menu_page(title, head, items, footer="", focus=0, banner=True,
              animate=False, tail=()):
    """Arrow-key menu. Returns the chosen index, or None on Esc.

    head may be a list of lines or a callable returning one (for animation).
    """
    typed, typed_at = "", 0.0
    keys = [m["key"] for m in items]
    size = term_size()

    def draw():
        h = head() if callable(head) else head
        body, fl = menu_lines(items, focus)
        foot = footer
        if SOUND.available:
            foot += "  ·  M: sound " + ("on" if SOUND.enabled else "off")
        render(title, h, body, tail, foot, focus=fl, banner=banner)

    draw()
    n = len(items)
    while True:
        key = KB.read_key(0.12 if animate else 0.3)
        if key is None:
            if animate or term_size() != size:
                size = term_size()
                draw()
            continue
        if key == W.KEY_OTHER:
            continue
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
            return None
        elif key in ("m", "M") and SOUND.available:
            SOUND.enabled = not SOUND.enabled
            play("select")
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
