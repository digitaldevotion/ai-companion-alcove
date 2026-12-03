#!/usr/bin/env python3
"""Interactive full-screen menu wizard for Alcove utilities.

Arrow keys / TAB to move, ENTER to select, number keys to jump to an item,
M to toggle the click sounds, ESC to exit. Standard library only. Styling,
sound and keyboard handling mirror the Alcove installer (install_alcove.py).
"""

import io
import math
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave

if os.name == "nt":
    os.environ.setdefault("PYTHONUTF8", "1")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPGRADE_EXIT_CODE = 42

LOGO = [
    r"    _    _     ____ _____     _______",
    r"   / \  | |   / ___/ _ \ \   / / ____|",
    r"  / _ \ | |  | |  | | | \ \ / /|  _|",
    r" / ___ \| |__| |__| |_| |\ V / | |___",
    r"/_/   \_\_____\____\___/  \_/  |_____|",
]
TAGLINE = "System Administration Wizard"


# ============================================================
# Styling
# ============================================================

RST = "\x1b[0m"
C_ACCENT = "38;5;80"
C_OK = "38;5;78"
C_ERR = "38;5;203"
C_WARN = "38;5;215"
C_DIM = "38;5;245"
C_BORDER = "38;5;67"
C_TITLE = "1;38;5;255"
GRADIENT = ["38;5;51", "38;5;45", "38;5;39", "38;5;75", "38;5;111"]
FOCUS = "1;30;47"             # white highlight, like the installer
FOCUS_DANGER = "1;37;41"      # red highlight for the destructive item

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def sgr(*codes):
    return "\x1b[" + ";".join(codes) + "m"


def style(text, *codes):
    return sgr(*codes) + text + RST if codes else text


def vlen(text):
    return len(_ANSI_RE.sub("", text))


def pad(text, width):
    return text + " " * max(0, width - vlen(text))


def center(text, width):
    return " " * max(0, (width - vlen(text)) // 2) + text


def clip(text, width):
    return text if len(text) <= width else text[:max(0, width - 1)] + "…"


def term_size():
    sz = shutil.get_terminal_size((80, 24))
    return sz.columns, sz.lines


def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def interactive():
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()) \
            and os.environ.get("TERM") != "dumb" and os.getenv("NO_COLOR") is None
    except Exception:
        return False


# ============================================================
# Sound — tiny synthesized clicks, played with whatever the OS has
# (afplay on macOS, winsound on Windows, paplay/aplay/... on Linux).
# ============================================================

def _wav_bytes(notes, rate=22050):
    frames = bytearray()
    for freq, ms, vol in notes:
        n = int(rate * ms / 1000)
        for i in range(n):
            env = math.exp(-5.0 * i / max(1, n)) * min(1.0, i / (rate * 0.001))
            if freq is None:
                v = random.uniform(-1, 1)
            else:
                t = i / rate
                v = math.sin(2 * math.pi * freq * t) + 0.35 * math.sin(4 * math.pi * freq * t)
            frames += struct.pack("<h", int(max(-1.0, min(1.0, v * env * vol)) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


_SOUNDS = {
    "move":    [(None, 3, 0.55), (2300, 16, 0.35)],
    "select":  [(None, 3, 0.55), (1500, 28, 0.40), (2250, 55, 0.35)],
    "toggle":  [(None, 3, 0.55), (1800, 30, 0.40)],
    "error":   [(190, 130, 0.55)],
    "success": [(988, 80, 0.35), (1319, 80, 0.35), (1568, 190, 0.35)],
}


class Sound:
    def __init__(self, extra=None):
        # extra: optional {name: notes-list | raw WAV bytes} merged into the
        # built-in sounds (used by other full-screen utilities, e.g. spark.py).
        self.enabled = True
        self.available = False
        self._extra = extra or {}
        self._win = None
        self._cmd = None
        self._dir = None
        self._files = {}
        self._procs = []
        self._last = 0.0
        try:
            self._setup()
        except Exception:
            self.available = False

    def _setup(self):
        if os.name == "nt":
            import winsound
            self._win = winsound
        elif sys.platform == "darwin" and shutil.which("afplay"):
            self._cmd = ["afplay", "-v", "0.6"]
        else:
            for cand in (["paplay"], ["pw-play"], ["aplay", "-q"], ["play", "-q"]):
                if shutil.which(cand[0]):
                    self._cmd = cand
                    break
        if not (self._win or self._cmd):
            return
        self._dir = tempfile.mkdtemp(prefix="alcove_snd_")
        for name, notes in {**_SOUNDS, **self._extra}.items():
            path = os.path.join(self._dir, name + ".wav")
            with open(path, "wb") as fh:
                fh.write(notes if isinstance(notes, bytes) else _wav_bytes(notes))
            self._files[name] = path
        self.available = True

    def play(self, name):
        if not (self.enabled and self.available):
            return
        now = time.monotonic()
        if name == "move" and now - self._last < 0.05:
            return
        self._last = now
        try:
            path = self._files[name]
            if self._win:
                self._win.PlaySound(path, self._win.SND_FILENAME | self._win.SND_ASYNC
                                    | self._win.SND_NODEFAULT)
            else:
                self._procs = [p for p in self._procs if p.poll() is None]
                if len(self._procs) < 6:
                    self._procs.append(subprocess.Popen(
                        self._cmd + [path], stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        except Exception:
            pass

    def close(self):
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)


SOUND = Sound.__new__(Sound)      # replaced in main(); keeps early use safe
SOUND.enabled = SOUND.available = False


# ============================================================
# Keyboard
# ============================================================

KEY_UP, KEY_DOWN, KEY_LEFT, KEY_RIGHT = "up", "down", "left", "right"
KEY_TAB, KEY_BACKTAB, KEY_ENTER = "tab", "backtab", "enter"
KEY_BACKSPACE, KEY_DELETE = "backspace", "delete"
KEY_HOME, KEY_END, KEY_ESCAPE, KEY_OTHER = "home", "end", "escape", "other"
KEY_PGUP, KEY_PGDN = "pgup", "pgdn"

_CSI_KEYS = {
    "A": KEY_UP, "B": KEY_DOWN, "C": KEY_RIGHT, "D": KEY_LEFT,
    "H": KEY_HOME, "F": KEY_END, "Z": KEY_BACKTAB,
    "1~": KEY_HOME, "7~": KEY_HOME, "4~": KEY_END, "8~": KEY_END,
    "3~": KEY_DELETE, "5~": KEY_PGUP, "6~": KEY_PGDN,
}
_WIN_KEYS = {
    "H": KEY_UP, "P": KEY_DOWN, "K": KEY_LEFT, "M": KEY_RIGHT,
    "S": KEY_DELETE, "G": KEY_HOME, "O": KEY_END, "\x0f": KEY_BACKTAB,
    "I": KEY_PGUP, "Q": KEY_PGDN,
}


class Keyboard:
    """Single-keypress reader: termios (macOS/Linux) or msvcrt (Windows)."""

    def __init__(self):
        self.posix = os.name != "nt"
        self._fd = None
        self._saved = None

    def __enter__(self):
        if self.posix:
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._saved = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        return self

    def __exit__(self, *exc):
        if self.posix and self._saved is not None:
            import termios
            try:
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
            except Exception:
                pass
            self._saved = None
        return False

    def _byte_ready(self, timeout):
        import select
        return bool(select.select([self._fd], [], [], timeout)[0])

    def read_key(self, timeout=None):
        """Returns a KEY_* name, a single character, or None on timeout."""
        if self.posix:
            if not self._byte_ready(timeout):
                return None
            ch = os.read(self._fd, 1)
            if not ch:
                return KEY_ESCAPE
            if ch == b"\t":
                return KEY_TAB
            if ch in (b"\r", b"\n"):
                return KEY_ENTER
            if ch in (b"\x7f", b"\x08"):
                return KEY_BACKSPACE
            if ch == b"\x1b":
                return self._read_escape()
            b0 = ch[0]
            if b0 >= 0xC0:
                extra = 1 if b0 < 0xE0 else 2 if b0 < 0xF0 else 3
                while extra and self._byte_ready(0.02):
                    ch += os.read(self._fd, 1)
                    extra -= 1
            return ch.decode("utf-8", errors="replace")
        import msvcrt
        if timeout is not None:
            deadline = time.monotonic() + timeout
            while not msvcrt.kbhit():
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.01)
        ch = msvcrt.getwch()
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return KEY_ENTER
        if ch == "\t":
            return KEY_TAB
        if ch == "\x08":
            return KEY_BACKSPACE
        if ch == "\x1b":
            return KEY_ESCAPE
        if ch in ("\x00", "\xe0"):
            return _WIN_KEYS.get(msvcrt.getwch(), KEY_OTHER)
        return ch

    def _read_escape(self):
        if not self._byte_ready(0.03):
            return KEY_ESCAPE                      # a lone ESC press
        nxt = os.read(self._fd, 1)
        if nxt not in (b"[", b"O"):
            return KEY_OTHER                       # Alt+key etc.
        seq = b""
        while self._byte_ready(0.03):
            b = os.read(self._fd, 1)
            seq += b
            if 0x40 <= b[0] <= 0x7E:               # final byte of the sequence
                break
        return _CSI_KEYS.get(seq.decode("ascii", "ignore"), KEY_OTHER)


KB = Keyboard()


# ============================================================
# Terminal + frame layout
# ============================================================

class Term:
    # Track the alternate screen so leave() is idempotent. A second
    # ESC[?1049l while already on the main screen makes terminals restore the
    # cursor saved by the LAST 1049h (e.g. a child script's), which drops the
    # shell prompt at the top of the screen over earlier output.
    _alt = False

    @staticmethod
    def enter():
        if os.name == "nt":
            os.system("")                          # enable VT escapes
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b]0;Alcove Wizard\x07\x1b[2J")
        sys.stdout.flush()
        Term._alt = True

    @staticmethod
    def leave():
        sys.stdout.write(RST + "\x1b[?25h" + ("\x1b[?1049l" if Term._alt else ""))
        sys.stdout.flush()
        Term._alt = False


class _Suspended:
    """Hand the real terminal back (cooked mode, main screen) while a child
    script runs, then return to the full-screen UI."""

    def __enter__(self):
        Term.leave()
        KB.__exit__(None, None, None)
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None and issubclass(exc_type, SystemExit):
            return False                           # leaving for good; stay on the main screen
        KB.__enter__()
        Term.enter()
        return False


def layout():
    cols, _ = term_size()
    width = max(48, min(76, cols - 2))
    return width, width - 4                        # box width, inner text width


def render_frame(title, body, footer="", compact_body=None):
    """Draw one full frame: logo, bordered panel, footer.

    On short terminals the layout degrades in steps, keeping the logo as long
    as possible: tighter body (`compact_body`), then no spacer lines, and only
    then no logo at all."""
    cols, rows = term_size()
    width, inner = layout()
    border = lambda t: style(t, C_BORDER)

    def make_box(lines):
        t = clip(title, width - 8)
        box = [border("╭─ ") + style(t, C_TITLE) + border(" " + "─" * max(1, width - 5 - len(t)) + "╮")]
        for line in lines:
            box.append(border("│") + " " + pad(line, inner) + " " + border("│"))
        box.append(border("╰" + "─" * (width - 2) + "╯"))
        return box

    logo_w = max(len(l) for l in LOGO)
    logo = []
    for i, l in enumerate(LOGO):
        logo.append(" " * ((width - logo_w) // 2) + style(l.ljust(logo_w), GRADIENT[i % len(GRADIENT)], "1"))
    logo.append(center(style(TAGLINE, C_DIM), width))

    foot = [center(style(clip(footer, width), C_DIM), width)] if footer else []
    tight = compact_body if compact_body is not None else body
    # (show_logo, body, spacer lines between logo/box/footer)
    attempts = [(True, body, True), (True, tight, True), (True, tight, False),
                (False, body, True), (False, tight, True), (False, tight, False)]
    chosen = None
    for show_logo, lines, spacers in attempts:
        gap = [""] if spacers else []
        chosen = (logo + gap if show_logo else []) + make_box(lines) + gap + foot
        if len(chosen) <= rows:
            break
    top = max(0, (rows - len(chosen)) // 5)
    margin = " " * max(0, (cols - width) // 2)
    lines = [""] * top + [margin + l for l in chosen]
    out = "\x1b[H" + "\n".join(l + "\x1b[K" for l in lines[:rows]) + "\x1b[J"
    sys.stdout.write(out)
    sys.stdout.flush()


# ============================================================
# Menu definition
# ============================================================

# action: ("script", path, title) | ("update",) | ("exit",)
MENU_ITEMS = [
    {"key": "1", "tag": "CONFIG", "label": "Generate / Configure config.py",
     "action": ("script", "utils/setup.py", "Generate / Configure config.py")},
    {"key": "2", "tag": "DOWNLOAD", "gap_before": True,
     "label": "Check for New Software, Download, Install, and Migrate",
     "action": ("update",)},
    {"key": "3", "tag": "MIGRATE", "label": "Manually Migrate / Upgrade an Old Installation",
     "action": ("script", "utils/upgrade.py", "Migrate / Upgrade Installation")},
    {"key": "4", "tag": "INSTALL", "label": "Install / Update Software Dependencies",
     "action": ("script", "utils/install_deps.py", "Install / Update Dependencies")},
    {"key": "5", "tag": "SPARK", "gap_before": True,
     "label": "Grow a New Companion From Just a Tiny Spark",
     "action": ("script", "utils/spark.py", "SPARK - Create a New Companion")},
    {"key": "6", "tag": "ADD", "label": "Add New Dirs To Add / Import Existing Companions",
     "action": ("script", "utils/create_companion_dirs.py", "Create New Companion Dirs")},
    {"key": "7", "tag": "PLUG-IN", "label": "Add/Remove Alcove Aware Input Agents",
     "action": ("script", "utils/input_agents.py", "Install / Remove Input Agents")},
    {"key": "0", "tag": "", "label": "Exit Wizard", "gap_before": True, "dim": True,
     "action": ("exit",)},
    {"key": "99", "tag": "DANGER", "label": "Reset / Clear Alcove Directory",
     "gap_before": True, "danger": True,
     "action": ("script", "utils/cleanup.py", "Reset / Clear Directory")},
]


def _menu_body(focus, padded=True):
    _w, inner = layout()
    tag_w = max(len(m["tag"]) for m in MENU_ITEMS)
    body = [""] if padded else []
    for i, m in enumerate(MENU_ITEMS):
        if m.get("gap_before") and i:
            body.append("")
        key = m["key"].rjust(2)
        tag = m["tag"].ljust(tag_w)
        label = clip(m["label"], max(8, inner - (tag_w + 9)))
        if i == focus:
            code = FOCUS_DANGER if m.get("danger") else FOCUS
            body.append(style(pad(" " + key + "  " + tag + "  " + label, inner), code))
        else:
            tag_code = C_ERR if m.get("danger") else C_ACCENT
            label_style = (C_ERR,) if m.get("danger") else ((C_DIM,) if m.get("dim") else ())
            body.append(" " + style(key, "1;38;5;255") + "  " + style(tag, tag_code, "1")
                        + "  " + style(label, *label_style))
    if padded:
        body.append("")
    return body


def _menu_footer():
    snd = ""
    if SOUND.available:
        snd = "  ·  M: sound " + ("on" if SOUND.enabled else "off")
    return "↑↓ move  ·  Enter: select  ·  0-9: jump  ·  Esc: exit" + snd


def menu_select(focus=0):
    """Run the full-screen menu. Returns the chosen item index, or None to exit."""
    typed, typed_at = "", 0.0
    size = term_size()

    def draw():
        render_frame("Main Menu", _menu_body(focus), _menu_footer(),
                     compact_body=_menu_body(focus, padded=False))

    draw()
    while True:
        key = KB.read_key(0.3)
        if key is None:
            if term_size() != size:
                size = term_size()
                draw()
            continue
        if key == KEY_OTHER:
            continue
        n = len(MENU_ITEMS)
        if key in (KEY_UP, KEY_LEFT, KEY_BACKTAB):
            focus = (focus - 1) % n
            SOUND.play("move")
        elif key in (KEY_DOWN, KEY_RIGHT, KEY_TAB):
            focus = (focus + 1) % n
            SOUND.play("move")
        elif key == KEY_HOME:
            focus = 0
            SOUND.play("move")
        elif key == KEY_END:
            focus = n - 1
            SOUND.play("move")
        elif key == KEY_ESCAPE or key in ("q", "Q"):
            SOUND.play("toggle")
            return None
        elif key in ("m", "M") and SOUND.available:
            SOUND.enabled = not SOUND.enabled
            SOUND.play("select")
        elif isinstance(key, str) and len(key) == 1 and key.isdigit():
            now = time.monotonic()
            typed = (typed + key) if now - typed_at < 1.0 else key
            typed_at = now
            keys = [m["key"] for m in MENU_ITEMS]
            if typed not in keys and key in keys:
                typed = key
            if typed in keys:
                focus = keys.index(typed)
                SOUND.play("move")
            else:
                SOUND.play("error")
        elif key == KEY_ENTER:
            SOUND.play("select")
            return focus
        draw()


# ============================================================
# Running the menu actions
# ============================================================

def _noop_sigint(signum, frame):
    pass


def _header(title):
    clear_screen()
    bar = "─" * (layout()[0] - 2)
    print(style("╭" + bar + "╮", C_BORDER))
    print(style("│", C_BORDER) + style(pad("  " + clip(title, len(bar) - 2), len(bar)), C_TITLE)
          + style("│", C_BORDER))
    print(style("╰" + bar + "╯", C_BORDER))
    print()


def _wait_enter():
    print()
    print(style("  " + "─" * (layout()[0] - 4), C_DIM))
    try:
        input(style("  Press ENTER to return to the menu...", C_DIM))
    except (EOFError, KeyboardInterrupt):
        print()


def _run_child(abs_path):
    """Run a script with SIGINT ignored in the wizard; returns its exit code."""
    old_handler = signal.signal(signal.SIGINT, _noop_sigint)
    try:
        return subprocess.run([sys.executable, abs_path], check=False).returncode
    finally:
        signal.signal(signal.SIGINT, old_handler)


def run_script(script_path, title, running="Running: ", upgrade_aware=False):
    with _Suspended():
        _header(running + title)
        abs_path = os.path.join(_PROJECT_ROOT, script_path)
        if not os.path.isfile(abs_path):
            print(style("  ✖ Error: Script not found at " + script_path, C_ERR, "1"))
            _wait_enter()
            return
        try:
            rc = _run_child(abs_path)
        except Exception as e:
            print(style("  ✖ Error running script: " + str(e), C_ERR, "1"))
            _wait_enter()
            return

        if upgrade_aware and rc == UPGRADE_EXIT_CODE:
            # An upgrade ran to completion and the new install lives in a
            # different directory — this wizard belongs to the OLD
            # installation now, so exit instead of returning to the menu.
            print()
            print(style("  ✅ Upgrade complete!", C_OK, "1"))
            print()
            print(style("  You are in the OLD installation directory.", "1;38;5;255"))
            print(style("  Change to the NEW directory Alcove listed above.", "1;38;5;255"))
            print()
            sys.exit(UPGRADE_EXIT_CODE)

        if upgrade_aware and rc != 0:
            # The upgrade assistant started but aborted — most commonly the
            # user answered "no" to its shutdown confirmation because the bot
            # is still running. upgrade.py already printed the reason above.
            print()
            print(style("  ⚠  Upgrade did not complete (exit code %d)." % rc, C_WARN, "1"))
            print(style("  See the message above for the reason.", C_DIM))
        _wait_enter()


def run_update_check():
    run_script("utils/download_update.py", "Check for Software Update", upgrade_aware=True)


def perform(item):
    """Run a menu item. Returns False if the wizard should exit."""
    action = item["action"]
    if action[0] == "exit":
        return False
    if action[0] == "update":
        run_update_check()
    else:
        run_script(action[1], action[2])
    return True


# ============================================================
# Entry points
# ============================================================

def _plain_main():
    """Numbered-prompt fallback for when there is no interactive terminal."""
    by_key = {m["key"]: m for m in MENU_ITEMS}
    while True:
        print()
        print("Alcove - " + TAGLINE)
        for m in MENU_ITEMS:
            tag = ("[" + m["tag"] + "]") if m["tag"] else ""
            print("  %2s  %-10s %s" % (m["key"], tag, m["label"]))
        try:
            choice = input("> ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nExiting. Goodbye!")
            return 0
        if choice == "":
            continue
        if choice not in by_key:
            print("Invalid option: %r" % choice)
            continue
        if by_key[choice]["action"][0] == "exit":
            print("Exiting. Goodbye!")
            return 0
        action = by_key[choice]["action"]
        if action[0] == "update":
            rc = subprocess.run([sys.executable, os.path.join(_PROJECT_ROOT, "utils", "download_update.py")],
                                check=False).returncode
            if rc == UPGRADE_EXIT_CODE:
                return UPGRADE_EXIT_CODE
        else:
            subprocess.run([sys.executable, os.path.join(_PROJECT_ROOT, action[1])], check=False)


def main():
    global SOUND
    if not interactive():
        return _plain_main()

    SOUND = Sound()
    focus = 0
    try:
        with KB:
            Term.enter()
            try:
                while True:
                    focus = menu_select(focus)
                    if focus is None:
                        break
                    if not perform(MENU_ITEMS[focus]):
                        break
            except KeyboardInterrupt:
                pass
            finally:
                Term.leave()
    finally:
        SOUND.close()
    print(style("Exiting. Goodbye!", C_OK, "1"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
