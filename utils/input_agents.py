#!/usr/bin/env python3
# ============================================
# Alcove — Input Agent Manager Tool
# Installs / updates input agents from input_repo/ into
# input/<companion_name>/<agent_name>/, or removes input
# agents already installed at that location.
#
# Full-screen, arrow-key driven interface (same look and feel as the
# upgrade assistant, see upgrade_ui.py); falls back to plain text
# prompts when there is no interactive terminal (or with --plain).
#
# Usage:
#   python3 utils/input_agents.py
#       Interactive manager: install / remove, pick a companion, pick
#       agents, optionally adjust each agent's firing interval.
#   python3 utils/input_agents.py --companion NAME
#       Used by utils/upgrade.py, create_companion_dirs.py and spark.py:
#       goes straight to the agent picker for companion NAME and installs
#       with each agent's default interval (no interval questions).
#   python3 utils/input_agents.py --install-default
#       Same as --companion default.
#   --plain   plain text prompts instead of the full-screen interface
# ============================================

import argparse
import json
import os
import re
import shutil
import sys
import textwrap
import threading
from datetime import datetime

_WIDTH = 80  # assumed terminal width for wrapping descriptions


def _find_root():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(script_dir) == "utils":
        return os.path.dirname(script_dir)
    return script_dir


# ── Shared by the scripts that offer Alcove Aware ──────────────────────

ALCOVE_AWARE_BLURB = [
    "Alcove Aware lets your companion stay aware of the world, and of "
    "itself, between conversations.",
    "",
    "Small background \"input agents\" quietly feed it things like the "
    "weather, the moon phase, current news and events, an emotional-state "
    "engine, and little events from its day. Your companion works them into "
    "conversation naturally.",
]


def run_installer(companion, plain=False):
    """Run the agent picker for *companion* in a child process (so it owns
    the terminal). Returns the exit code, or None if it could not start.
    The caller is responsible for releasing / restoring its own screen."""
    import subprocess
    cmd = [sys.executable, os.path.abspath(__file__), "--companion", companion]
    if plain:
        cmd.append("--plain")
    try:
        return subprocess.run(cmd, cwd=_find_root()).returncode
    except (OSError, KeyboardInterrupt):
        return None


def installed_agents(companion):
    """Names of the input agents currently installed for *companion*."""
    return _list_dirs(os.path.join(_find_root(), "input", companion))


def _list_dirs(path):
    # Sorted list of visible subdirectories of *path* (skips hidden
    # entries like .DS_Store and __pycache__ caches).
    if not os.path.isdir(path):
        return []
    return sorted(
        entry for entry in os.listdir(path)
        if os.path.isdir(os.path.join(path, entry))
        and not entry.startswith(".")
        and entry != "__pycache__"
    )


def _ignore_entry(name):
    # Entries never copied from input_repo/ (hidden files, bytecode caches).
    return name.startswith(".") or name == "__pycache__"


def _collect_relative_files(src):
    # All visible files under *src*, as paths relative to *src*.
    rels = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if not _ignore_entry(d)]
        for fn in filenames:
            if _ignore_entry(fn):
                continue
            rels.append(os.path.relpath(os.path.join(dirpath, fn), src))
    return sorted(rels)


def _copy_contents(src, target, quiet=False):
    # Copy every visible file/subdirectory of *src* into *target*,
    # overwriting existing entries. Returns the number of items copied.
    # quiet=True suppresses the per-item output (full-screen mode).
    count = 0
    for entry in sorted(os.listdir(src)):
        if _ignore_entry(entry):
            continue
        s = os.path.join(src, entry)
        d = os.path.join(target, entry)
        if os.path.isdir(s):
            shutil.copytree(s, d, dirs_exist_ok=True,
                            ignore=lambda _dir, names: [n for n in names if _ignore_entry(n)])
            if not quiet:
                print(f"  ➕ Copied  {entry}/")
        else:
            shutil.copy2(s, d)
            if not quiet:
                print(f"  ➕ Copied  {entry}")
        count += 1
    return count


def _registry_description(agent_dir):
    # Read the "description" field from an agent's _registry.json.
    # Returns None if the file is missing, unreadable, or has no
    # non-empty description.
    path = os.path.join(agent_dir, "_registry.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        desc = data.get("description")
        if isinstance(desc, str) and desc.strip():
            return desc.strip()
    return None


def _registry_interval(agent_dir):
    # Read the "interval_seconds" field from an agent's _registry.json.
    # Returns None if the file is missing, unreadable, or has no valid
    # positive numeric interval.
    path = os.path.join(agent_dir, "_registry.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        interval = data.get("interval_seconds")
        if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval > 0:
            return interval
    return None


def _builtin_default_interval(agent_dir):
    # The agent's built-in DEFAULT_INTERVAL_SECONDS from its start.py,
    # or None if absent/unparseable. Used as the prompt default only
    # when _registry.json carries no interval_seconds of its own.
    path = os.path.join(agent_dir, "start.py")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    match = re.search(
        r"^\s*DEFAULT_INTERVAL_SECONDS\s*=\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.MULTILINE,
    )
    if match is None:
        return None
    value = float(match.group(1))
    return int(value) if value == int(value) else value


def _agent_descriptions(base_dir, agents):
    # {agent_name: description-or-None} for every agent under *base_dir*.
    return {
        name: _registry_description(os.path.join(base_dir, name))
        for name in agents
    }


def ask_number(prompt, lo, hi):
    while True:
        print()
        raw = input(prompt).strip()
        try:
            n = int(raw)
        except ValueError:
            print("  ⚠️  Please enter a number.")
            continue
        if lo <= n <= hi:
            return n
        print(f"  ⚠️  Please enter a number between {lo} and {hi}.")


def ask_yes_no(prompt, default=False):
    suffix = "[Y/n]" if default else "[y/N]"
    print()
    raw = input(f"{prompt} {suffix}: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes")


def _format_duration(seconds):
    # Compact human-readable rendering of an interval in seconds
    # (e.g. 60 -> "1 minute", 43200 -> "12 hours").
    seconds = int(seconds) if seconds == int(seconds) else seconds
    if seconds >= 60 and seconds % 60 == 0:
        if seconds % 3600 == 0:
            n, unit = seconds // 3600, "hour"
        else:
            n, unit = seconds // 60, "minute"
    else:
        n, unit = seconds, "second"
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def ask_interval_seconds(prompt, default):
    # Ask how often an agent should fire, in seconds. Empty input
    # (Return) accepts *default*; otherwise a positive number is
    # required. Loops until valid input is given.
    while True:
        raw = input(
            f"{prompt} \n   (Return = {default} ({_format_duration(default)})): "
        ).strip()
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            print("  ⚠️  Please enter a number of seconds, or press Return for the default.")
            continue
        if value <= 0:
            print("  ⚠️  The interval must be greater than zero seconds.")
            continue
        return int(value) if value == int(value) else value


def _select_from_list(title, items, descriptions=None):
    # Returns the chosen item, or None if the user picks 0) Cancel.
    print()
    print(title)
    descs = descriptions or {}
    numw = len(str(len(items)))
    # Pad names so descriptions align; keep >= 30 columns for the text.
    pad = max((len(name) for name in items), default=0)
    pad = max(0, min(pad, _WIDTH - 3 - numw - 2 - 3 - 30))
    # Column where description text starts: after "   N) <padded name> — ".
    desc_col = 3 + numw + 2 + pad + 3
    avail = _WIDTH - desc_col
    for i, name in enumerate(items, 1):
        base = f"   {i:>{numw}}) {name}"
        desc = descs.get(name)
        if not desc:
            print(base)
            continue
        lines = textwrap.wrap(desc, width=avail) if avail >= 20 else [desc]
        print(f"{base.ljust(desc_col - 3)} — {lines[0]}")
        for line in lines[1:]:
            print(f"{' ' * desc_col}{line}")
    print(f"\n   {0:>{numw}}) Cancel       — Quit without making any changes")
    idx = ask_number(f"  Enter a number (0-{len(items)}): ", 0, len(items))
    return None if idx == 0 else items[idx - 1]


def _agent_default_interval(target):
    # The interval an installed agent ships with: _registry.json first,
    # then the start.py built-in, then 1800 seconds.
    default = _registry_interval(target)
    if default is None:
        default = _builtin_default_interval(target) or 1800
    return default


def _write_interval(target, value):
    # Rewrite interval_seconds in <target>/_registry.json.
    # Returns None on success, or an error string.
    registry_path = os.path.join(target, "_registry.json")
    try:
        with open(registry_path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["interval_seconds"] = value
        with open(registry_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
    except (OSError, ValueError) as exc:
        return f"Could not update interval_seconds in {registry_path}: {exc}"
    return None


def _ask_and_set_interval(target, companion, agent):
    # Offer to adjust the firing interval (interval_seconds) in the
    # freshly copied _registry.json. Pressing Return keeps the default
    # (the interval the agent ships with) and leaves the file untouched;
    # entering a different number rewrites that field.
    if not os.path.isfile(os.path.join(target, "_registry.json")):
        return
    default = _agent_default_interval(target)
    print()
    value = ask_interval_seconds(
        f"  How often should the '{agent}' input agent fire, in seconds?",
        default,
    )
    if value == default:
        return
    err = _write_interval(target, value)
    if err:
        print()
        print(f"  ⚠️  {err}")
        return
    print()
    print(f"  ⏱️  Interval set to {value} seconds ({_format_duration(value)}) in")
    print(f"     input/{companion}/{agent}/_registry.json")


def _install_flow(repo_dir, input_dir, companion):
    agents = _list_dirs(repo_dir)
    if not agents:
        print()
        print("❌ Error: No input agents found in input_repo/. Nothing to install.")
        return 1

    agent = _select_from_list(
        "  Select the input agent to install:",
        agents,
        _agent_descriptions(repo_dir, agents),
    )
    if agent is None:
        print()
        print("Aborted. No changes were made.")
        return 0
    src = os.path.join(repo_dir, agent)
    target = os.path.join(input_dir, companion, agent)

    print()
    print("  Ready to install:")
    print(f"    Agent:  {agent}")
    print(f"    From:   input_repo/{agent}/")
    print(f"    Into:   input/{companion}/{agent}/")
    if not ask_yes_no("  Confirm this selection and proceed with the install?", False):
        print("  Aborted. No changes were made.")
        return 0

    # Conflict check: does the target already contain any file we would copy?
    conflicts = []
    if os.path.isdir(target):
        conflicts = [
            rel for rel in _collect_relative_files(src)
            if os.path.exists(os.path.join(target, rel))
        ]

    if conflicts:
        print()
        print("  ⚠️  WARNING: This agent appears to be already installed for this")
        print("     companion — the following existing files would be overwritten:")
        for rel in conflicts:
            print(f"       - {rel}")
        if not ask_yes_no("  Reinstall (overwrite) it anyway?", False):
            print("  Aborted. No changes were made.")
            return 0

    os.makedirs(target, exist_ok=True)
    print()
    count = _copy_contents(src, target)
    _ask_and_set_interval(target, companion, agent)
    print()
    print(f"✅ Install complete! {count} item(s) copied to input/{companion}/{agent}/")
    print()
    print("📝 Note: The agent will not start until the next time you restart Alcove.")
    return 0


def _remove_flow(input_dir, companion):
    comp_input = os.path.join(input_dir, companion)
    agents = _list_dirs(comp_input)
    if not agents:
        print()
        print(f"❌ Error: No input agents are installed for companion '{companion}'")
        print(f"   at input/{companion}/. Nothing to remove.")
        return 1

    agent = _select_from_list(
        f"  Input agents installed for '{companion}':",
        agents,
        _agent_descriptions(comp_input, agents),
    )
    if agent is None:
        print()
        print("Aborted. No changes were made.")
        return 0
    target = os.path.join(comp_input, agent)

    print()
    print(f"  Ready to REMOVE: input/{companion}/{agent}/")
    if not ask_yes_no(f"  Permanently remove the '{agent}' input agent?", False):
        print("  Aborted. No changes were made.")
        return 0

    shutil.rmtree(target)
    print()
    print(f"🗑️  Removed input/{companion}/{agent}/")
    print()
    print("✅ Removal complete!")
    print()
    print("📝 Note: The agent will keep running until the next time you restart Alcove.")
    return 0


def _run_manager():
    root = _find_root()
    repo_dir = os.path.join(root, "input_repo")
    datafiles_dir = os.path.join(root, "companion_datafiles")
    input_dir = os.path.join(root, "input")

    print()
    print("=" * 56)
    print("  Alcove — Input Agent Manager")
    print("=" * 56)
    print()
    print("This utility installs (or updates) input agents from input_repo/")
    print("into input/<companion_name>/<agent_name>/, or removes input agents")
    print("already installed at that location.")
    print()

    if not os.path.isdir(repo_dir):
        print(f"❌ Error: 'input_repo' directory not found at: {repo_dir}")
        return 1
    if not os.path.isdir(datafiles_dir):
        print(f"❌ Error: 'companion_datafiles' directory not found at: {datafiles_dir}")
        return 1

    # A. Choose action
    print("  What would you like to do?")
    print()
    print("   1) Install / Reinstall an input agent")
    print("   2) Remove an installed input agent")
    print("   3) Abort / Quit")
    action = ask_number("  Enter a number (1-3): ", 1, 3)
    if action == 3:
        print()
        print("Aborted. No changes were made.")
        return 0

    # B. Choose companion
    companions = _list_dirs(datafiles_dir)
    if not companions:
        print()
        print("❌ Error: No companion directories found in companion_datafiles/.")
        return 1
    # Always list 'default' as option 1; remaining companions follow sorted.
    companions.sort(key=lambda name: (name != "default", name))
    companion = _select_from_list("  Select the companion:", companions)
    if companion is None:
        print()
        print("Aborted. No changes were made.")
        return 0
    print()
    print(f"  ➜ Selected companion: {companion}")

    # B1 / B2
    if action == 1:
        return _install_flow(repo_dir, input_dir, companion)
    return _remove_flow(input_dir, companion)


# ── Logging ────────────────────────────────────────────────────────────
# Everything the user sees is also written to logs/input_agents_<ts>.log
# (naming shared with the other utilities; swept by the daily purge task).
# Plain mode goes through a stdout/stderr tee; full-screen mode sends the
# equivalent plain text to the log so it never holds ANSI codes.

_LOG_FH = None
_LOG_LOCK = threading.Lock()
_LOG_PATH = None


class _TeeStream:
    # Write-through wrapper: console stream AND the log file.
    def __init__(self, stream, log_fh):
        self._stream = stream
        self._log = log_fh

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            self._log.write(data)
            self._log.flush()
        except Exception:
            pass
        return len(data) if data else 0

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._stream.isatty()
        except Exception:
            return False

    def fileno(self):
        return self._stream.fileno()


def _start_tee_log():
    # Never let logging break the tool: returns None on any failure.
    global _LOG_FH, _LOG_PATH
    try:
        logs_dir = os.path.join(_find_root(), "logs")
        os.makedirs(logs_dir, exist_ok=True)
        path = os.path.join(
            logs_dir, f"input_agents_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
        fh = open(path, "w", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = _TeeStream(sys.stdout, fh)
        sys.stderr = _TeeStream(sys.stderr, fh)
        _LOG_FH, _LOG_PATH = fh, path
    except Exception:
        pass


def _log_raw(text):
    if _LOG_FH is None:
        return
    with _LOG_LOCK:
        try:
            _LOG_FH.write(text)
            _LOG_FH.flush()
        except Exception:
            pass


def _log_line(text=""):
    _log_raw(text + "\n")


# ── Full-screen interface ──────────────────────────────────────────────

def _fs_confirm(U, W, title, lines, question, yes, no, default_no=True):
    _w, inner = W.layout()
    head = [""] + U.fmt(lines, inner, ()) + ([""] if lines else []) \
        + U.fmt([question], inner, (U.C_WHITE,)) + [""]
    pick = U.menu_page(
        title, head,
        [{"key": "1", "tag": "YES", "label": yes},
         {"key": "2", "tag": "NO", "label": no}],
        footer="↑↓ move  ·  Enter: select  ·  Esc: no",
        focus=1 if default_no else 0, esc=1)
    return pick == 0


def _fs_ask_interval(U, W, agent, default, desc):
    # Full-screen interval prompt. Returns the interval in seconds
    # (the default when Enter is pressed on it, or on Esc).
    _w, inner = W.layout()
    intro = [f"How often should the '{agent}' input agent fire?"]
    if desc:
        intro.append(desc)
    head = [""] + U.fmt(intro, inner, ()) + [""]

    def validate(text):
        if not text:
            return "ok", [f"Default: {_format_duration(default)}"]
        try:
            value = float(text)
        except ValueError:
            return "bad", ["Enter a number of seconds."]
        if value <= 0:
            return "bad", ["The interval must be greater than zero seconds."]
        value = int(value) if value == int(value) else value
        return "ok", [f"Every {_format_duration(value)}"]

    got = U.input_page(
        f"Interval: {agent}", head,
        f"Seconds between runs (default {default}, {_format_duration(default)})",
        str(default), validate,
        footer="Enter: accept  ·  Esc: keep default",
        hint="Type a number of seconds, or press Enter to keep the default.",
        complete=False)
    if not got:
        return default
    value = float(got)
    return int(value) if value == int(value) else value


def _fs_install(U, W, root, companion, ask_intervals, summary):
    repo_dir = os.path.join(root, "input_repo")
    input_dir = os.path.join(root, "input")
    _w, inner = W.layout()
    agents = _list_dirs(repo_dir)
    if not agents:
        U.scroll_page("Nothing to install",
                      ["❌ No input agents found in input_repo/."], "error", "Exit")
        return 1
    descs = _agent_descriptions(repo_dir, agents)
    items = []
    for name in agents:
        installed = os.path.isdir(os.path.join(input_dir, companion, name))
        items.append({"label": name, "desc": descs.get(name) or "",
                      "note": "already installed" if installed else ""})

    head = [""] + U.fmt(
        [f"Pick the Alcove Aware input agents to install for companion '{companion}'. "
         "Each one runs quietly in the background and feeds your companion "
         "information between conversations."], inner, ()) + [""]
    picks = U.checklist_page("Install input agents", head, items)
    if not picks:
        _log_line("Answer: no input agents selected")
        U.scroll_page("No changes", ["No input agents were selected.",
                                     "No changes were made."], "info", "Done")
        return 0
    chosen = [agents[i] for i in picks]
    _log_line("Answer: selected agents = " + ", ".join(chosen))

    # Conflicts: files that would be overwritten by a reinstall.
    conflicts = []
    for name in chosen:
        src = os.path.join(repo_dir, name)
        target = os.path.join(input_dir, companion, name)
        if os.path.isdir(target):
            conflicts += [f"{name}/{rel}" for rel in _collect_relative_files(src)
                          if os.path.exists(os.path.join(target, rel))]
    if conflicts:
        shown = conflicts[:12]
        lines = ["Some of these agents are already installed for this companion. "
                 "These existing files would be overwritten:"] \
            + ["  - " + c for c in shown]
        if len(conflicts) > len(shown):
            lines.append("  ... and %d more" % (len(conflicts) - len(shown)))
        ok = _fs_confirm(U, W, "Reinstall?", lines,
                         "Overwrite them and continue?",
                         "Yes, overwrite", "No, cancel")
        _log_line("Answer: overwrite existing = " + ("yes" if ok else "no"))
        if not ok:
            U.scroll_page("No changes", ["No changes were made."], "info", "Done")
            return 0

    report, failed, installed = [], False, []
    for name in chosen:
        src = os.path.join(repo_dir, name)
        target = os.path.join(input_dir, companion, name)
        try:
            os.makedirs(target, exist_ok=True)
            count = _copy_contents(src, target, quiet=True)
        except OSError as exc:
            failed = True
            report.append(f"❌ {name}: could not install ({exc})")
            _log_line(f"Failed: {name}: {exc}")
            continue
        installed.append(name)
        report.append(f"✅ {name}  →  input/{companion}/{name}/  ({count} item(s))")
        _log_line(f"Installed: {name} -> input/{companion}/{name}/ ({count} items)")
        if ask_intervals and os.path.isfile(os.path.join(target, "_registry.json")):
            default = _agent_default_interval(target)
            value = _fs_ask_interval(U, W, name, default, descs.get(name))
            if value != default:
                err = _write_interval(target, value)
                if err:
                    failed = True
                    report.append(f"⚠ {name}: {err}")
                else:
                    report.append(f"     interval set to {value} seconds "
                                  f"({_format_duration(value)})")
                    _log_line(f"Interval: {name} = {value}")

    report.append("")
    if not ask_intervals and installed:
        report.append("Each agent uses its default interval. To change how often one "
                      "fires, run the Input Agent Manager from the admin wizard "
                      "(Add/Remove Alcove Aware Input Agents) and reinstall it, "
                      "or edit interval_seconds in its _registry.json.")
        report.append("")
    report.append("Note: the agents start the next time you restart Alcove.")
    summary += ["", f"Installed {len(installed)} input agent(s) for '{companion}':"] \
        + ["  " + n for n in installed] + [""]
    U.scroll_page("Install complete" if not failed else "Install finished with problems",
                  report, "ok" if not failed else "warn", "Done")
    return 1 if failed and not installed else 0


def _fs_remove(U, W, root, companion, summary):
    input_dir = os.path.join(root, "input")
    comp_input = os.path.join(input_dir, companion)
    _w, inner = W.layout()
    agents = _list_dirs(comp_input)
    if not agents:
        U.scroll_page("Nothing to remove",
                      [f"❌ No input agents are installed for companion '{companion}' "
                       f"at input/{companion}/."], "error", "Exit")
        return 1
    descs = _agent_descriptions(comp_input, agents)
    items = [{"label": n, "desc": descs.get(n) or ""} for n in agents]
    head = [""] + U.fmt([f"Pick the input agents to REMOVE from companion '{companion}'."],
                        inner, ()) + [""]
    picks = U.checklist_page("Remove input agents", head, items)
    if not picks:
        U.scroll_page("No changes", ["No input agents were selected.",
                                     "No changes were made."], "info", "Done")
        return 0
    chosen = [agents[i] for i in picks]
    ok = _fs_confirm(U, W, "Remove input agents?",
                     ["These will be permanently removed:"]
                     + ["  - input/%s/%s/" % (companion, n) for n in chosen],
                     "Remove them?", "Yes, remove", "No, cancel")
    _log_line("Answer: remove %s = %s" % (", ".join(chosen), "yes" if ok else "no"))
    if not ok:
        U.scroll_page("No changes", ["No changes were made."], "info", "Done")
        return 0
    report, removed, failed = [], [], False
    for name in chosen:
        try:
            shutil.rmtree(os.path.join(comp_input, name))
        except OSError as exc:
            failed = True
            report.append(f"❌ {name}: could not remove ({exc})")
            continue
        removed.append(name)
        report.append(f"✅ Removed input/{companion}/{name}/")
        _log_line(f"Removed: input/{companion}/{name}/")
    report += ["", "Note: removed agents keep running until the next time you restart Alcove."]
    summary += ["", f"Removed {len(removed)} input agent(s) from '{companion}'.", ""]
    U.scroll_page("Removal complete" if not failed else "Removal finished with problems",
                  report, "ok" if not failed else "warn", "Done")
    return 1 if failed and not removed else 0


def _run_fullscreen(U, W, root, guided_companion, summary):
    repo_dir = os.path.join(root, "input_repo")
    datafiles_dir = os.path.join(root, "companion_datafiles")
    _w, inner = W.layout()

    if guided_companion:
        _log_line(f"Mode: install into '{guided_companion}' (called by another script)")
        if not os.path.isdir(repo_dir):
            U.scroll_page("Cannot continue",
                          [f"❌ 'input_repo' directory not found at: {repo_dir}"],
                          "error", "Exit")
            return 1
        return _fs_install(U, W, root, guided_companion, False, summary)

    for path, label in ((repo_dir, "input_repo"), (datafiles_dir, "companion_datafiles")):
        if not os.path.isdir(path):
            U.scroll_page("Cannot continue",
                          [f"❌ '{label}' directory not found at: {path}"], "error", "Exit")
            return 1

    head = [""] + U.fmt(
        ["Install (or update) input agents from input_repo/ into "
         "input/<companion>/<agent>/, or remove agents already installed there."],
        inner, ()) + [""]
    action = U.menu_page(
        "What would you like to do?", head,
        [{"key": "1", "tag": "INSTALL", "label": "Install / Reinstall input agents"},
         {"key": "2", "tag": "REMOVE", "label": "Remove installed input agents"},
         {"key": "0", "tag": "", "label": "Quit", "gap_before": True, "dim": True}],
        footer="↑↓ move  ·  Enter: select  ·  0-9: jump  ·  Esc: quit", esc=2)
    if action in (None, 2):
        return 0

    companions = _list_dirs(datafiles_dir)
    if not companions:
        U.scroll_page("Cannot continue",
                      ["❌ No companion directories found in companion_datafiles/."],
                      "error", "Exit")
        return 1
    companions.sort(key=lambda name: (name != "default", name))
    items = [{"key": str(i + 1), "tag": "COMPANION", "label": name}
             for i, name in enumerate(companions)]
    items.append({"key": "0", "tag": "", "label": "Cancel", "gap_before": True, "dim": True})
    head = [""] + U.fmt(["Select the companion:"], inner, ()) + [""]
    pick = U.menu_page("Which companion?", head, items,
                       footer="↑↓ move  ·  Enter: select  ·  0-9: jump  ·  Esc: quit",
                       esc=len(items) - 1)
    if pick is None or pick >= len(companions):
        return 0
    companion = companions[pick]
    _log_line(f"Answer: companion = {companion}")

    if action == 0:
        return _fs_install(U, W, root, companion, True, summary)
    return _fs_remove(U, W, root, companion, summary)


def _make_fullscreen():
    # (wizard module, upgrade_ui module, FullScreenUI) when the terminal
    # supports it, else None.
    try:
        import wizard as W
        needed = ("Sound", "Keyboard", "layout", "LOGO", "interactive")
        if all(hasattr(W, n) for n in needed) and W.interactive():
            import upgrade_ui as U
            U.set_branding("Input Agent Manager", "Alcove Input Agent Manager")
            return W, U, U.FullScreenUI(_log_line, _log_raw)
    except Exception:
        pass
    return None


# ── Plain-text "install into default" (used when no full-screen UI) ────

def _plain_install(root, companion):
    repo_dir = os.path.join(root, "input_repo")
    input_dir = os.path.join(root, "input")
    agents = _list_dirs(repo_dir)
    if not agents:
        print()
        print("❌ Error: No input agents found in input_repo/. Nothing to install.")
        return 1
    descs = _agent_descriptions(repo_dir, agents)
    print()
    print(f"  Alcove Aware input agents available for companion '{companion}':")
    print()
    numw = len(str(len(agents)))
    for i, name in enumerate(agents, 1):
        print(f"   {i:>{numw}}) {name}")
        if descs.get(name):
            for line in textwrap.wrap(descs[name], width=_WIDTH - numw - 8):
                print(f"      {' ' * numw}{line}")
    print()
    raw = input("  Enter numbers separated by commas, 'all', or Return to skip: ").strip().lower()
    if not raw:
        print("  Skipped. No changes were made.")
        return 0
    if raw == "all":
        chosen = list(agents)
    else:
        chosen = []
        for part in raw.replace(" ", ",").split(","):
            if part.isdigit() and 1 <= int(part) <= len(agents):
                name = agents[int(part) - 1]
                if name not in chosen:
                    chosen.append(name)
            elif part:
                print(f"  ⚠️  Ignoring '{part}'.")
    if not chosen:
        print("  Nothing selected. No changes were made.")
        return 0
    for name in chosen:
        target = os.path.join(input_dir, companion, name)
        os.makedirs(target, exist_ok=True)
        print()
        print(f"  Installing {name} into input/{companion}/{name}/")
        _copy_contents(os.path.join(repo_dir, name), target)
    print()
    print(f"✅ Installed {len(chosen)} input agent(s) into input/{companion}/")
    print("📝 Note: The agents start the next time you restart Alcove.")
    return 0


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Install, update or remove Alcove Aware input agents.")
    parser.add_argument(
        "--companion", metavar="NAME", default=None,
        help="go straight to the agent picker for companion NAME and install "
             "with each agent's default interval (used by upgrade.py, "
             "create_companion_dirs.py and spark.py)")
    parser.add_argument(
        "--install-default", action="store_true",
        help="same as --companion default")
    parser.add_argument(
        "--plain", action="store_true",
        help="use plain text prompts instead of the full-screen interface")
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.install_default and not args.companion:
        args.companion = "default"
    _start_tee_log()
    root = _find_root()
    if args.companion and (
            os.path.basename(args.companion) != args.companion
            or not os.path.isdir(os.path.join(root, "companion_datafiles", args.companion))):
        print(f"❌ Error: companion '{args.companion}' not found in companion_datafiles/.")
        return 1
    fs = None if args.plain else _make_fullscreen()
    try:
        if fs is not None:
            W, U, ui = fs
            try:
                ui.open()
            except Exception:
                fs = None
        if fs is not None:
            summary = []
            try:
                rc = _run_fullscreen(U, W, root, args.companion, summary)
            finally:
                ui.close()                 # always hand the real terminal back
            if summary and not args.companion:
                ui.set_summary(summary)
                ui.farewell()
            return rc
        if args.companion:
            return _plain_install(root, args.companion)
        return _run_manager()
    except (KeyboardInterrupt, EOFError):
        print()
        print("Cancelled by user.")
        print()
        return 130
    except Exception:
        import traceback
        traceback.print_exc()
        print()
        print("❌ The input agent manager stopped because of an unexpected error.")
        if _LOG_PATH:
            print(f"   Full details are in the log file: {_LOG_PATH}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
