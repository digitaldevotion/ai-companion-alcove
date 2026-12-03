#!/usr/bin/env python3
# ============================================
# Alcove Spark — Grow a new companion with just a simple Spark.
# A full-screen, arrow-key driven wizard that interviews the user and then
# creates the companion directory structure plus starter context files.
# Nothing is written to disk until the user confirms at the end.
#
# Arrow keys / TAB to move, ENTER to select, ESC to go back, M to toggle the
# click sounds (in menus). The UI toolkit lives in spark_ui.py, the flame
# animation in spark_fire.py, and both build on wizard.py.
# ============================================

import math
import os
import random
import re
import sys
import textwrap
import time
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
        os.environ["PATH"] = (
            _venv_bin + os.pathsep + os.environ.get("PATH", ""))
        if os.name == "nt":
            # Windows os.execv is not a true exec (it spawns a new
            # process and mangles arguments containing spaces), so
            # launch a subprocess instead and forward its exit code.
            import subprocess
            try:
                completed = subprocess.run([_venv_python] + sys.argv)
            except KeyboardInterrupt:
                sys.exit(130)
            sys.exit(completed.returncode)
        os.execv(_venv_python, [_venv_python] + sys.argv)

# Sibling modules (shared directory bootstrapper, wizard toolkit, UI, fire).
sys.path.insert(0, str(Path(__file__).parent.resolve()))
from create_companion_dirs import create_companion_dirs  # noqa: E402
import wizard as W  # noqa: E402
import spark_ui as ui  # noqa: E402
import spark_fire as fire  # noqa: E402

NEXT, BACK, QUIT = "next", "back", "quit"
STEP_TOTAL = 5
REVIEW = 6


# ── Text helpers ───────────────────────────────────────────────────

def safe_name(name):
    """Turn a display name into a safe directory/filename component."""
    name = re.sub(r'[^a-zA-Z0-9]+', '_', name.strip()).strip('_')
    return name or None


def first_token(name):
    return safe_name(name.split()[0])


def clean_bullet(text):
    """Strip list markers / numbering and whitespace from one pasted line."""
    text = text.strip()
    text = re.sub(r'^([-*+•]|\d+[.)])\s+', '', text)
    return text.strip()


def to_bullets(items):
    """Normalize plain lines into clean markdown bullets."""
    return ["- " + t for t in (clean_bullet(i) for i in items) if t]


def bullets_block(bullets):
    return ("\n".join(bullets) + "\n") if bullets else ""


def trunc(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ── Interview state ────────────────────────────────────────────────

def new_state():
    return {
        "user_name": "", "user_pronouns": "",
        "companion_name": "", "companion_pronouns": "",
        "important_about_user": [], "redlines": [],
        "background": [], "needs": [],
    }


def answers_from(st):
    """Final answers: bullets rendered as markdown list items."""
    out = dict(st)
    for key in ("important_about_user", "redlines", "background", "needs"):
        out[key] = to_bullets(st[key])
    return out


# ── Pages ──────────────────────────────────────────────────────────

def confirm_quit():
    """True if the user really wants to leave."""
    pick = ui.menu_page(
        "Leave Spark?",
        ["", "Nothing has been written yet — your answers will be lost.", ""],
        [{"key": "1", "tag": "STAY", "label": "Keep going"},
         {"key": "2", "tag": "QUIT", "label": "Quit without creating",
          "danger": True}],
        footer="↑↓ move  ·  Enter: select", banner=False)
    return pick == 1


def page_intro():
    phase = [0]

    def head():
        phase[0] += 1
        _w, inner = W.layout()
        top, bottom = ui.block_text(["ALCOVE", "SPARK"])
        star = ui.sparkle_line(inner, phase[0])
        return [star, "",
                ui.center(ui.style(top, "1", "38;5;220"), inner),
                ui.center(ui.style(bottom, "1", "38;5;202"), inner),
                "",
                ui.center(ui.style(ui.TAGLINE, "38;5;81"), inner),
                "", star, "",
                ui.style("A few questions, and your companion is born. "
                         "Nothing is saved", ui.C_DIM),
                ui.style("until you confirm at the very end.", ui.C_DIM),
                ""]

    while True:
        pick = ui.menu_page(
            "Welcome", head,
            [{"key": "1", "tag": "BEGIN", "label": "Light the spark"},
             {"key": "0", "tag": "", "label": "Quit", "dim": True,
              "gap_before": True}],
            footer="↑↓ move  ·  Enter: select  ·  Esc: exit",
            banner=False, animate=True)
        if pick == 0:
            return NEXT
        if pick == 1 or confirm_quit():
            return QUIT


def _button_row(btn, focused, inner):
    return ui.buttons_line(["Back", "Continue"], btn, focused, inner)


def page_about(st):
    f_user = ui.TextInput(st["user_name"], 60)
    f_upro = ui.ChoiceInput(st["user_pronouns"])
    f_comp = ui.TextInput(st["companion_name"], 60)
    f_cpro = ui.ChoiceInput(st["companion_pronouns"])
    fields = [
        ("Your name", f_user, "What should your companion call you?"),
        ("Your pronouns", f_upro,
         "Optional — ←/→ to choose, or pick Other… and type your own."),
        ("Companion's name", f_comp,
         "What would you like to name your new companion?"),
        ("Their pronouns", f_cpro,
         "Optional — leave unspecified to let them figure it out later."),
    ]
    n_stops = len(fields) + 1
    state = {"stop": 0, "btn": 1, "err": ""}

    def save():
        st["user_name"] = f_user.value.strip()
        st["user_pronouns"] = f_upro.value
        st["companion_name"] = f_comp.value.strip()
        st["companion_pronouns"] = f_cpro.value

    def draw():
        _w, inner = W.layout()
        lw = 17
        iw = inner - 2 - lw - 1
        stop = state["stop"]
        name = f_user.value.strip()
        hello = ("Lovely to meet you, %s ✧" % trunc(name, 30)) if name else \
            "Let's get acquainted before we grow your companion."
        head = [ui.stepper(1, STEP_TOTAL), "",
                ui.style(hello, ui.C_TEXT), ""]
        body = []
        for i, (label, widget, _hint) in enumerate(fields):
            focused = stop == i
            mark = ui.style("▸ ", ui.C_HOT, "1") if focused else "  "
            lab = ui.style(label.ljust(lw),
                           "1;38;5;223" if focused else "38;5;250")
            if isinstance(widget, ui.TextInput):
                view = widget.view(iw, focused, placeholder="required")
            else:
                view = widget.view(iw, focused)
            body.append(mark + lab + " " + view)
            if i == 1:
                body.append("")
        if state["err"]:
            msg = ui.style("✖ " + state["err"], ui.C_ERR, "1")
        elif stop < len(fields):
            msg = ui.style(fields[stop][2], ui.C_DIM)
        else:
            msg = ""
        tail = ["", msg, "",
                _button_row(state["btn"], stop == len(fields), inner)]
        foot = "↑↓/Tab: move  ·  ←→: choose  ·  Enter: next  ·  Esc: back"
        ui.render("A little about you", head, body, tail, foot,
                  focus=stop + (1 if stop >= 2 else 0))

    def validate():
        if not f_user.value.strip():
            return 0, "Please tell me your name."
        if not safe_name(f_comp.value):
            return 2, "Your companion needs a name (letters or numbers)."
        return None

    draw()
    while True:
        key = ui.next_key(draw)
        state["err"] = ""
        stop = state["stop"]
        if key == W.KEY_ESCAPE:
            save()
            ui.play("toggle")
            return BACK
        if key in (W.KEY_UP, W.KEY_BACKTAB):
            state["stop"] = (stop - 1) % n_stops
            ui.play("move")
        elif key in (W.KEY_DOWN, W.KEY_TAB):
            state["stop"] = (stop + 1) % n_stops
            ui.play("move")
        elif stop < len(fields):
            widget = fields[stop][1]
            if key == W.KEY_ENTER:
                state["stop"] = stop + 1
                ui.play("move")
            else:
                before = getattr(widget, "idx", None)
                res = widget.handle(key)
                if res == 2:
                    ui.key_tick()
                elif res == 1 and getattr(widget, "idx", None) != before:
                    ui.play("toggle")
        else:
            if key == W.KEY_LEFT:
                state["btn"] = 0
                ui.play("move")
            elif key == W.KEY_RIGHT:
                state["btn"] = 1
                ui.play("move")
            elif key == W.KEY_ENTER:
                if state["btn"] == 0:
                    save()
                    ui.play("toggle")
                    return BACK
                problem = validate()
                if problem:
                    state["stop"], state["err"] = problem
                    ui.play("error")
                else:
                    save()
                    ui.play("success")
                    return NEXT
        draw()


def page_bullets(st, key, step, title, hint, min_items=0):
    """Edit a list of items: Enter adds, paste a list to add many."""
    items = [ui.TextInput(t) for t in st[key]]
    add = ui.TextInput("")
    state = {"stop": len(items), "btn": 1, "err": "", "last": 0.0}

    def goto(new):
        """Move focus, tidying the row we leave (drop empties, commit add)."""
        old = state["stop"]
        if old < len(items) and not clean_bullet(items[old].value):
            del items[old]
            if new > old:
                new -= 1
        elif old == len(items) and clean_bullet(add.value):
            items.append(ui.TextInput(clean_bullet(add.value)))
            add.value, add.pos, add.scroll = "", 0, 0
            if new > old:
                new += 1
        state["stop"] = max(0, min(new, len(items) + 1))

    def collected():
        rows = [clean_bullet(i.value) for i in items]
        rows.append(clean_bullet(add.value))
        return [t for t in rows if t]

    def save():
        st[key] = collected()

    def draw():
        _w, inner = W.layout()
        stop = state["stop"]
        iw = inner - 4
        head = [ui.stepper(step, STEP_TOTAL), ""]
        head += [ui.style(l, ui.C_TEXT) for l in ui.wrap(hint, inner)]
        head += [ui.style("Type an item and press Enter. You can also paste "
                          "a whole list.", ui.C_DIM), ""]
        body = []
        for i, item in enumerate(items):
            focused = stop == i
            mark = ui.style("▸ ", ui.C_HOT, "1") if focused else "  "
            body.append(mark + ui.style("•", ui.C_HOT) + " "
                        + item.view(iw, focused))
        focused = stop == len(items)
        mark = ui.style("▸ ", ui.C_HOT, "1") if focused else "  "
        body.append(mark + ui.style("+", ui.C_OK, "1") + " "
                    + add.view(iw, focused, placeholder="add another…"
                               if items else "type your first item…"))
        count = len(collected())
        if state["err"]:
            msg = ui.style("✖ " + state["err"], ui.C_ERR, "1")
        elif min_items:
            need = max(0, min_items - count)
            msg = (ui.style("✔ %d added" % count, ui.C_OK) if not need else
                   ui.style("%d added — %d more needed" % (count, need),
                            ui.C_WARN))
        else:
            msg = ui.style("%d added — this one is optional, "
                           "you can skip it." % count, ui.C_DIM)
        tail = ["", msg,
                _button_row(state["btn"], stop == len(items) + 1, inner)]
        foot = ("↑↓: move  ·  Enter: add  ·  Backspace on empty line: "
                "remove  ·  Esc: back")
        ui.render(title, head, body, tail, foot, focus=stop)

    draw()
    while True:
        k = ui.next_key(draw)
        now = time.monotonic()
        fast = (now - state["last"]) < 0.04       # part of a paste
        state["last"] = now
        state["err"] = ""
        stop, n_stops = state["stop"], len(items) + 2
        on_text = stop <= len(items)
        if k == W.KEY_TAB and fast and on_text:
            k = " "
        if k == W.KEY_ESCAPE:
            save()
            ui.play("toggle")
            return BACK
        if k in (W.KEY_UP, W.KEY_BACKTAB):
            goto((stop - 1) % n_stops)
            ui.play("move")
        elif k in (W.KEY_DOWN, W.KEY_TAB):
            goto((stop + 1) % n_stops)
            ui.play("move")
        elif on_text:
            row = add if stop == len(items) else items[stop]
            if k == W.KEY_ENTER:
                if stop == len(items):
                    if clean_bullet(add.value):
                        goto(stop)                # commits the new item
                        state["stop"] = len(items)  # ...and stays on add row
                        ui.play("select")
                    elif not fast:
                        goto(stop + 1)
                        ui.play("move")
                else:
                    goto(stop + 1)
                    ui.play("move")
            elif k == W.KEY_BACKSPACE and not row.value:
                if stop == len(items):
                    if items:
                        goto(stop - 1)
                        ui.play("move")
                else:
                    del items[stop]
                    state["stop"] = max(0, stop - 1)
                    ui.play("toggle")
            elif row.handle(k) == 2:
                ui.key_tick()
        else:
            if k == W.KEY_LEFT:
                state["btn"] = 0
                ui.play("move")
            elif k == W.KEY_RIGHT:
                state["btn"] = 1
                ui.play("move")
            elif k == W.KEY_ENTER:
                if state["btn"] == 0:
                    save()
                    ui.play("toggle")
                    return BACK
                count = len(collected())
                if count < min_items:
                    noun = "thing" if min_items == 1 else "things"
                    state["err"] = ("Please give me at least %d %s — you "
                                    "have %d." % (min_items, noun, count))
                    state["stop"] = len(items)
                    ui.play("error")
                else:
                    save()
                    ui.play("success")
                    return NEXT
        draw()


BULLET_PAGES = {
    2: dict(key="important_about_user", min_items=3,
            title="What should your companion know about you?",
            hint="Write or paste a bulleted list of the 3-5 most important "
                 "things for your new companion to know about you."),
    3: dict(key="redlines", min_items=0,
            title="Any relationship red-lines / deal-breakers?",
            hint="Is there anything your companion must never do, or topics "
                 "they must always handle with care? (This can be skipped.)"),
    4: dict(key="background", min_items=0,
            title="Any other background info to start with?",
            hint="Anything else about you that your new companion should "
                 "start out knowing? (This can be skipped.)"),
    5: dict(key="needs", min_items=3,
            title="What do you need from this companion?",
            hint="Write or paste a bulleted list of the things you need "
                 "from them — three or more, please."),
}


def page_review(st):
    """Returns 'create', ('goto', step), 'restart', BACK or QUIT."""
    while True:
        comp = trunc(st["companion_name"], 36)
        if st["companion_pronouns"]:
            comp += " (%s)" % st["companion_pronouns"]
        me = trunc(st["user_name"], 36)
        if st["user_pronouns"]:
            me += " (%s)" % st["user_pronouns"]
        head = ["",
                ui.style("Companion:  ", ui.C_DIM) + ui.style(comp, ui.C_WHITE),
                ui.style("For:        ", ui.C_DIM) + ui.style(me, ui.C_WHITE),
                "",
                ui.style("Nothing has been written yet — files are created "
                         "only when you", ui.C_DIM),
                ui.style("choose Create.", ui.C_DIM), ""]
        n = lambda k: " (%d)" % len(st[k])
        items = [
            {"key": "1", "tag": "CREATE",
             "label": "Bring my companion to life"},
            {"key": "2", "tag": "EDIT", "gap_before": True,
             "label": "About you & your companion"},
            {"key": "3", "tag": "EDIT",
             "label": "What they should know about me"
                      + n("important_about_user")},
            {"key": "4", "tag": "EDIT",
             "label": "Relationship red-lines" + n("redlines")},
            {"key": "5", "tag": "EDIT",
             "label": "Other background info" + n("background")},
            {"key": "6", "tag": "EDIT",
             "label": "What I need from them" + n("needs")},
            {"key": "7", "tag": "RESTART", "label": "Start over",
             "gap_before": True},
            {"key": "0", "tag": "", "label": "Quit without creating",
             "dim": True},
        ]
        pick = ui.menu_page(
            "Ready to bring your companion to life?", head, items,
            footer="↑↓ move  ·  Enter: select  ·  0-7: jump  ·  Esc: back")
        if pick is None:
            return BACK
        if pick == 0:
            return "create"
        if 1 <= pick <= 5:
            return ("goto", pick)
        if pick == 6:
            return "restart"
        if confirm_quit():
            return QUIT


def run_interview(st):
    """Drive the pages. Returns True when the user chose Create."""
    step, from_review = 0, False
    while True:
        if step == 0:
            if page_intro() == QUIT:
                return False
            step = 1
            continue
        if step == REVIEW:
            r = page_review(st)
            if r == "create":
                return True
            if r == QUIT:
                return False
            if r == BACK:
                step, from_review = STEP_TOTAL, False
            elif r == "restart":
                st.clear()
                st.update(new_state())
                step, from_review = 1, False
            else:
                step, from_review = r[1], True
            continue
        if step == 1:
            r = page_about(st)
        else:
            r = page_bullets(st, step=step, **BULLET_PAGES[step])
        if r == NEXT:
            step = REVIEW if from_review else step + 1
        elif r == BACK:
            step = REVIEW if from_review else step - 1


# ── Staged file contents ───────────────────────────────────────────

def build_information_about(answers):
    first = (first_token(answers["user_name"]) or "user").lower()
    content = (
        f"# Information about {answers['user_name']}\n\n"
        + bullets_block(answers["important_about_user"])
    )
    return f"information_about_{first}.md", content


def build_background_info(answers):
    content = (
        f"# Background information about {answers['user_name']}\n\n"
        + bullets_block(answers["background"])
    )
    return "background_info.md", content


def build_core_instructions(answers):
    comp = answers["companion_name"]
    comp_dir_name = (safe_name(comp) or "companion").lower()
    lines = [
        "# Core Instructions",
        "",
        "Be sure to let me know if you ever want to add new / modify "
        "information or delete outdated information that no longer "
        "feels right.",
        "",
        "## About You",
        f"* Your name is {comp}",
    ]
    if answers["companion_pronouns"]:
        lines.append(
            f"* Your portrayed pronouns are {answers['companion_pronouns']}")
    lines += ["", "## About Me", f"* My name is {answers['user_name']}"]
    if answers["user_pronouns"]:
        lines.append(
            f"* My portrayed pronouns are {answers['user_pronouns']}")
    if answers["redlines"]:
        lines += ["", "### Relationship red-lines / deal-breakers"]
        lines += answers["redlines"]
    lines += ["", "## The most important things I need from you"]
    lines += answers["needs"]
    return f"core_instructions_{comp_dir_name}.md", "\n".join(lines) + "\n"


# ── Creation phase ──────────────────────────────────────────────────

SUBDIRS = ("1_system_prompt", "2_secondary_instructions", "3_context_history",
           "4_context_reference", "5_search_reference", "6_reference_images")


def default_dir_is_empty(companion_datafiles_dir):
    """True if companion_datafiles/default contains no files anywhere."""
    default_dir = companion_datafiles_dir / "default"
    if not default_dir.is_dir():
        return True
    return not any(p.is_file() for p in default_dir.rglob("*"))


def ensure_default_dirs(root):
    """Idempotently ensure the default companion's dirs exist."""
    target = root / "companion_datafiles" / "default"
    for base in ("databases", "input"):
        (root / base / "default").mkdir(parents=True, exist_ok=True)
    for sub in SUBDIRS:
        (target / sub).mkdir(parents=True, exist_ok=True)
    return target


def create_everything(root, answers):
    companion_datafiles_dir = root / "companion_datafiles"
    if not companion_datafiles_dir.is_dir():
        raise FileNotFoundError(
            "'companion_datafiles' directory not found at: "
            f"{companion_datafiles_dir}"
        )

    comp_dir_name = safe_name(answers["companion_name"])
    if not comp_dir_name:
        raise ValueError(
            "Invalid companion name. Must contain alphanumeric characters.")

    used_default = False
    if default_dir_is_empty(companion_datafiles_dir):
        # The default companion dir is untouched — regardless of the chosen
        # name, this new companion IS the default companion.
        target_dir = ensure_default_dirs(root)
        used_default = True
    else:
        target_dir = create_companion_dirs(
            root, comp_dir_name.lower(), starter_prompt=False, quiet=True
        )

    info_name, info_content = build_information_about(answers)
    bg_name, bg_content = build_background_info(answers)
    core_name, core_content = build_core_instructions(answers)

    ref_dir = target_dir / "4_context_reference"
    prompt_dir = target_dir / "1_system_prompt"
    ref_dir.mkdir(parents=True, exist_ok=True)
    prompt_dir.mkdir(parents=True, exist_ok=True)
    (ref_dir / info_name).write_text(info_content, encoding="utf-8")
    (ref_dir / bg_name).write_text(bg_content, encoding="utf-8")
    (prompt_dir / core_name).write_text(core_content, encoding="utf-8")

    return target_dir, used_default


# ── The finale: a spark becomes a fire ─────────────────────────────

def finale_lines(root, target_dir, used_default):
    """Text shown with the fire: a list of (text, sgr-code) tuples."""
    lines = [
        ("✦ Congratulations. Out of a spark, your new companion has been "
         "created. ✦", "1;38;5;78"),
        ("", ""),
    ]
    if not used_default:
        rel = target_dir.relative_to(root).as_posix()
        lines += [
            ("Your companion's files are in:", "38;5;252"),
            (rel, "38;5;75"),
            ("", ""),
            ("To talk to your new companion, simply create a new Discord "
             "channel for them and type:", "38;5;252"),
            ("", ""),
            ("!switchCompanion " + target_dir.name, "1;38;5;220"),
        ]
    return lines


# ── Alcove Aware offer (input agents for the new companion) ────────

def offer_alcove_aware(root, target_dir, label, fullscreen):
    """Ask whether to enable Alcove Aware for the new companion and, if so,
    hand over to input_agents.py --companion <dir name>. Never raises: the
    companion already exists, so any problem here is just skipped."""
    try:
        import input_agents as IA
        if not IA._list_dirs(str(root / "input_repo")):
            return
        name = target_dir.name
        if fullscreen:
            _w, inner = W.layout()
            head = [""]
            for line in IA.ALCOVE_AWARE_BLURB:
                head += [ui.style(l, ui.C_TEXT) for l in ui.wrap(line, inner)] \
                    if line else [""]
            head += ["", ui.style("Enable Alcove Aware features for %s?" % label,
                                  ui.C_WHITE), ""]
            pick = ui.menu_page(
                "Enable Alcove Aware?", head,
                [{"key": "1", "tag": "YES", "label": "Yes, let me choose input agents"},
                 {"key": "2", "tag": "NO", "label": "No, skip for now"}],
                footer="↑↓ move  ·  Enter: select  ·  Esc: no", banner=False)
            if pick != 0:
                return
            # Hand the real terminal to the child, then take it back.
            ui.leave_screen()
            ui.KB.__exit__(None, None, None)
            try:
                IA.run_installer(name)
            finally:
                ui.KB.__enter__()
                ui.enter_screen()
                ui.drain_input()
        else:
            if not sys.stdin.isatty():
                return
            print()
            for line in IA.ALCOVE_AWARE_BLURB:
                print("  " + line)
            print()
            try:
                ans = input("  > Enable Alcove Aware features for %s? (y/N) "
                            % label).strip().lower()
            except (KeyboardInterrupt, EOFError):
                return
            if ans in ("y", "yes"):
                IA.run_installer(name, plain=True)
    except Exception:
        pass


def _wrap_lines(lines, width):
    out = []
    for text, code in lines:
        for w in (textwrap.wrap(text, width) or [""]):
            out.append((w, code))
    return out


def play_finale(lines):
    """Full-screen fire animation with the finale text; ENTER to finish."""
    cps = 70.0                                    # typewriter speed
    rend = fire.Renderer(fire.supports_truecolor())
    rng = random.Random()
    prompt = "Press ENTER to continue…"

    def build(cols, rows):
        wrapped = _wrap_lines(lines, max(20, min(cols - 6, 68)))
        f_rows = max(5, min(20, rows - (len(wrapped) + 2) - 4))
        return wrapped, fire.Scene(cols, rows, f_rows, rng)

    size = ui.term_size()
    cols, rows = size
    wrapped, scene = build(cols, rows)

    def plan(wrapped):
        """Reveal schedule: each non-blank line starts after the last."""
        schedule, k = [], 0
        for text, _code in wrapped:
            schedule.append(scene.land_time + 1.8 + k * 0.42 if text else None)
            k += 1 if text else 0
        end = max([s + len(wrapped[i][0]) / cps
                   for i, s in enumerate(schedule) if s is not None]
                  + [scene.land_time + 1.8]) + 0.7
        return schedule, end

    schedule, done_at = plan(wrapped)
    announced, skipped = set(), False
    frame_dt = 1.0 / 30.0
    deadline = last = time.monotonic()
    frames = 0

    ui.drain_input()
    while True:
        key = ui.KB.read_key(max(0.0, deadline - time.monotonic()))
        if key is not None:
            if key in ("m", "M") and ui.SOUND.available:
                ui.SOUND.enabled = not ui.SOUND.enabled
            elif key in (W.KEY_ENTER, W.KEY_ESCAPE, " ", "q", "Q"):
                if scene.t >= done_at or skipped:
                    ui.play("select")
                    return
                skipped = True                     # first press: skip ahead
        now = time.monotonic()
        if now < deadline:
            continue
        dt = min(0.1, now - last)
        last = now
        deadline = now + frame_dt
        frames += 1

        if frames % 8 == 0 and ui.term_size() != size:
            size = ui.term_size()
            old_t, was_landed = scene.t, scene.landed
            cols, rows = size
            wrapped, scene = build(cols, rows)
            scene.t = old_t
            scene.landed = scene._fell = was_landed
            schedule, done_at = plan(wrapped)
            sys.stdout.write("\x1b[0m\x1b[2J")

        scene.update(dt)
        t = scene.t
        if skipped:
            t = max(t, done_at)
        for ev in scene.events:
            ui.play({"fall": "spark", "land": "ignite"}[ev])
        scene.events.clear()
        if scene.ig > 0.3 and rng.random() < dt * 2.4 * scene.ig:
            ui.play("crackle%d" % rng.randrange(3))

        # --- compose the text layer above the fire ---
        upper = scene.upper
        grid = [[(" ", "")] * cols for _ in range(upper)]
        top = max(0, (upper - len(wrapped) - 2) // 2)
        keep_clear = {}                  # row -> (first col, last col) of text
        for i, (text, code) in enumerate(wrapped):
            s, r = schedule[i], top + i
            if text:
                c0 = max(0, (cols - len(text)) // 2)
                keep_clear[r] = (c0 - 1, c0 + len(text))
            if s is None or r >= upper or (t < s and not skipped):
                continue
            if i not in announced:
                announced.add(i)
                ui.play("success" if len(announced) == 1 else "toggle")
            shown = len(text) if skipped else min(len(text),
                                                  int((t - s) * cps))
            c0 = max(0, (cols - len(text)) // 2)
            for j in range(shown):
                if c0 + j < cols:
                    grid[r][c0 + j] = (text[j], code)
        r = top + len(wrapped) + 1
        if (t >= done_at or skipped) and r < upper:
            pulse = 0.5 + 0.5 * math.sin(t * 3.0)
            code = "1;38;5;255" if pulse > 0.66 else \
                "38;5;250" if pulse > 0.33 else "38;5;245"
            c0 = max(0, (cols - len(prompt)) // 2)
            keep_clear[r] = (c0 - 1, c0 + len(prompt))
            for j, ch in enumerate(prompt):
                if c0 + j < cols:
                    grid[r][c0 + j] = (ch, code)
        for pr, pc, ch, code in scene.upper_particles():
            if not (0 <= pr < upper and 0 <= pc < cols):
                continue
            lo, hi = keep_clear.get(pr, (1, 0))
            if not lo <= pc <= hi:
                grid[pr][pc] = (ch, code)

        disp = scene.display()
        out = [rend.glyph_row(grid[i]) for i in range(upper)]
        out += [rend.fire_row(scene, disp, i) for i in range(scene.F)]
        sys.stdout.write("\x1b[?2026h\x1b[H" + "\r\n".join(out)
                         + "\x1b[0m\x1b[?2026l")
        sys.stdout.flush()


# ── Entry points ───────────────────────────────────────────────────

def _root():
    here = Path(__file__).parent.resolve()
    return here.parent if here.name == "utils" else here


def show_error(exc):
    wrapped = [ui.style(l, ui.C_ERR) for l in ui.wrap(str(exc), 60)]
    ui.menu_page("Something went wrong", [""] + wrapped + [""],
                 [{"key": "1", "tag": "EXIT", "label": "Exit"}],
                 footer="Enter: exit", banner=False)


def print_finale(lines):
    """Leave the congratulations (and the switch command) in the scrollback."""
    colour = (sys.stdout.isatty() and os.getenv("NO_COLOR") is None)
    width = max(30, min(76, ui.term_size()[0] - 4))
    print()
    for text, code in lines:
        for w in (textwrap.wrap(text, width) or [""]):
            print("  " + (ui.style(w, code) if code and colour else w))
    print()


def plain_main(root):
    """Line-based fallback for terminals that can't do full-screen UI."""
    def goodbye():
        print("\nSpark fizzled out. Goodbye!")
        sys.exit(130)

    def ask(prompt, required=False):
        while True:
            try:
                ans = input("  > " + prompt + " ").strip()
            except (KeyboardInterrupt, EOFError):
                goodbye()
            if ans or not required:
                return ans
            print("  This one's required — please answer.")

    def bullets(prompt, minimum=0):
        while True:
            print("\n  " + prompt)
            print("  (One item per line. Type . on a line by itself when "
                  "done.)")
            got = []
            while True:
                try:
                    line = input()
                except (KeyboardInterrupt, EOFError):
                    goodbye()
                if line.strip() == ".":
                    break
                if clean_bullet(line):
                    got.append(clean_bullet(line))
            if len(got) >= minimum:
                return got
            print("  Please give me at least %d things — you gave %d."
                  % (minimum, len(got)))

    print("\n  ALCOVE SPARK — Grow a new companion with just a simple "
          "Spark.\n")
    st = new_state()
    st["user_name"] = ask("What is your name?", required=True)
    st["user_pronouns"] = ask("And your pronouns? (optional)")
    while not safe_name(st["companion_name"]):
        st["companion_name"] = ask(
            "What would you like to name your new companion?", required=True)
    st["companion_pronouns"] = ask(
        "What pronouns should they portray? (optional)")
    st["important_about_user"] = bullets(
        "What should your companion know about you? (3-5 most important "
        "things)", 3)
    st["redlines"] = bullets(
        "Any relationship red-lines / deal-breakers? (optional)")
    st["background"] = bullets("Any other background info? (optional)")
    st["needs"] = bullets("What do you need from this companion? (3+)", 3)
    try:
        target_dir, used_default = create_everything(root, answers_from(st))
    except (ValueError, FileNotFoundError, OSError) as exc:
        print("\n  Error: %s\n" % exc)
        return 1
    print_finale(finale_lines(root, target_dir, used_default))
    offer_alcove_aware(root, target_dir, st["companion_name"], False)
    return 0


def main():
    root = _root()
    if not W.interactive():
        return plain_main(root)

    ui.init_sound()
    st = new_state()
    outcome, lines, error = "quit", None, None
    try:
        with ui.KB:
            ui.enter_screen()
            try:
                if run_interview(st):
                    try:
                        target_dir, used_default = create_everything(
                            root, answers_from(st))
                    except (ValueError, FileNotFoundError, OSError) as exc:
                        error = exc
                        show_error(exc)
                    else:
                        lines = finale_lines(root, target_dir, used_default)
                        play_finale(lines)
                        offer_alcove_aware(root, target_dir,
                                           st["companion_name"], True)
                        outcome = "done"
            except KeyboardInterrupt:
                outcome = "interrupted"
            finally:
                ui.leave_screen()
    finally:
        ui.SOUND.close()

    if error is not None:
        print(ui.style("  ✖ Error: %s" % error, ui.C_ERR, "1"))
        return 1
    if outcome == "done":
        print_finale(lines)
        return 0
    print("\n" + ui.style("Spark fizzled out. Goodbye!", "1;38;5;203") + "\n")
    return 130 if outcome == "interrupted" else 0


if __name__ == "__main__":
    sys.exit(main())
