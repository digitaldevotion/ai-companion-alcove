#!/usr/bin/env python3
# ============================================
# Alcove — shutdown.py
# Stops a running Alcove instance (this install only)
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
#
# Run by STOP.BAT / stop.command, and by START.BAT before relaunching so
# nothing from a previous run (bot, boot vector init, input watchdogs)
# keeps working in the background while the user sits at the y/n prompt.
# Stdlib only — runs on any Python 3, no venv, no config.py needed.
#
# Finding the instance to stop:
#   1. alcove.pid (written by start.command / START.BAT), but ONLY if
#      that PID is still alive AND its command line looks like Alcove —
#      PIDs get reused, and upgrade.py copies *.pid files into new
#      installs. Killing just this PID's process tree guarantees we
#      never touch another Alcove install on the same machine.
#   2. No (or stale) PID file → fall back to matching command lines of
#      every running interpreter, like start.command's pkill fallback:
#        modules[/\]alcove.py      the launcher (either phase)
#        modules.main              the bot (python -u -m modules.main)
#        _init_vector_store_inner  the vector-store init subprocess
#      Input watchdogs and their input/<companion>/start.py children
#      never match by name — they are caught as descendants of a root.
#      When command lines contain absolute paths, matches belonging to
#      a different Alcove install are skipped.
#
# Killing:
#   POSIX    SIGTERM the whole target set, wait up to 5 s, SIGKILL the
#            survivors.
#   Windows  Hidden-console processes have no graceful stop, so
#            taskkill /PID <root> /T /F per root (kills the entire tree,
#            including the venv python.exe stub that parents the real
#            interpreter). The haptics per-command dead-man timer
#            backstops device cleanup the skipped atexit handler would
#            have done.
#
# Exit codes: 0 whether or not anything was running; 1 only when a
# process could not be stopped (e.g. access denied).

import json
import os
import re
import signal
import subprocess
import sys
import time

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PID_FILE = os.path.join(_PROJECT_ROOT, "alcove.pid")
_QUIET = "--quiet" in sys.argv
_IS_WINDOWS = os.name == "nt"
_OWN_PID = os.getpid()

_MATCHERS = [
    re.compile(r"modules[/\\]alcove\.py", re.IGNORECASE),
    re.compile(r"modules[./\\]main\b", re.IGNORECASE),
    re.compile(r"_init_vector_store_inner"),
]

_TERM_WAIT_SECONDS = 5.0


def _note(msg):
    if not _QUIET:
        print(msg)


def _warn(msg):
    print(f"  ! shutdown: {msg}", file=sys.stderr)


def _is_python_cmd(cmd):
    # POSIX lists every process, so a shell (`sh -c "... modules/alcove.py"`),
    # editor or grep that merely MENTIONS an Alcove path must not match.
    # Require argv[0] to be a Python interpreter (python, python3.12,
    # macOS's Python.app "Python"). Windows enumeration is already limited
    # to python.exe / pythonw.exe by name (and its quoted command lines
    # can hold spaces), so it skips this check. An interpreter path
    # containing spaces isn't recognised on POSIX; the alcove.pid route
    # still covers it.
    if _IS_WINDOWS:
        return True
    parts = cmd.split(None, 1)
    if not parts:
        return False
    base = re.split(r"[/\\]", parts[0].strip('"'))[-1].lower()
    return base.startswith("python")


def _looks_like_alcove(cmd):
    return _is_python_cmd(cmd) and any(m.search(cmd) for m in _MATCHERS)


def _names_our_install(cmd):
    # Absolute paths in a command line let us tell installs apart;
    # relative launches (start.command / START.BAT) can't be checked.
    # Compare both the symlink-resolved and unresolved root - macOS
    # /tmp vs /private/tmp (and symlinked home dirs) differ between
    # os.getcwd() and the path the process was launched with.
    cmd = os.path.normcase(cmd)
    real = os.path.realpath(_PROJECT_ROOT)
    candidates = {_PROJECT_ROOT, real}
    if real.startswith("/private/"):  # macOS /tmp, /var, /etc symlinks
        candidates.add(real[len("/private"):])
    return any(os.path.normcase(r) in cmd for r in candidates)


def _enumerate_processes():
    # Return {pid: (ppid, command)} for every process that could be
    # Alcove, or None when the process list is unreadable. Windows lists
    # python/pythonw via Get-CimInstance (wmic is gone from newer
    # builds); POSIX lists everything via ps, dropping zombies (already
    # dead - reporting them as failures would be wrong).
    procs = {}
    if _IS_WINDOWS:
        script = (
            "$OutputEncoding = [Console]::OutputEncoding = "
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process -Filter "
            '"Name=\'python.exe\' OR Name=\'pythonw.exe\'" | '
            "Select-Object ProcessId, ParentProcessId, CommandLine | "
            "ConvertTo-Json -Compress"
        )
        try:
            raw = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True, timeout=120,
            ).stdout
        except (OSError, subprocess.SubprocessError) as e:
            _warn(f"could not list processes ({e})")
            return None
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return procs
        try:
            rows = json.loads(text)
        except ValueError:
            _warn("could not parse the PowerShell process list")
            return None
        if isinstance(rows, dict):  # ConvertTo-Json emits a bare object
            rows = [rows]
        for row in rows:
            try:
                pid = int(row["ProcessId"])
                ppid = int(row.get("ParentProcessId") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            procs[pid] = (ppid, row.get("CommandLine") or "")
    else:
        try:
            raw = subprocess.run(
                ["ps", "-axo", "pid=,ppid=,state=,command="],
                capture_output=True, timeout=60,
            ).stdout
        except (OSError, subprocess.SubprocessError) as e:
            _warn(f"could not list processes ({e})")
            return None
        for line in raw.decode("utf-8", errors="replace").splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) < 4 or parts[2].upper().startswith("Z"):
                continue
            try:
                pid, ppid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            procs[pid] = (ppid, parts[3])
    return procs


def _read_pid_file():
    try:
        with open(_PID_FILE, "r", encoding="utf-8", errors="replace") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _remove_pid_file(reason):
    try:
        os.remove(_PID_FILE)
    except OSError:
        pass
    print(f"  alcove.pid removed ({reason})")


def _descendants(roots, procs):
    # PIDs anywhere below the given roots - the venv stub -> real
    # interpreter -> modules.main -> vector-init / input watchdogs ->
    # input start.py chain.
    children = {}
    for pid, (ppid, _cmd) in procs.items():
        children.setdefault(ppid, []).append(pid)
    found, stack = set(), list(roots)
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def _posix_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but is not ours to signal - still alive
    return True


def _stop_posix(targets):
    # SIGTERM first (a clean-ish stop when something handles it), wait up
    # to _TERM_WAIT_SECONDS, then SIGKILL the survivors.
    failed = []
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:  # already gone
            pass
        except PermissionError:
            failed.append(pid)
    alive = [p for p in targets if p not in failed]
    deadline = time.time() + _TERM_WAIT_SECONDS
    while alive and time.time() < deadline:
        time.sleep(0.25)
        alive = [p for p in alive if _posix_alive(p)]
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.5)
    for pid in alive:
        if _posix_alive(pid):
            failed.append(pid)
    return failed


def _stop_windows(roots):
    # "not found" from taskkill just means the process died between the
    # enumerate and the kill - not a failure.
    failed = []
    for pid in roots:
        try:
            proc = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as e:
            failed.append(pid)
            _warn(f"taskkill failed for PID {pid} ({e})")
            continue
        out = ((proc.stdout or b"") + (proc.stderr or b""))
        out = out.decode("utf-8", errors="replace").lower()
        if proc.returncode != 0 and "not found" not in out:
            failed.append(pid)
            _warn(f"could not stop PID {pid} ({out.strip()[:200]})")
    return failed


def main():
    procs = _enumerate_processes()
    if procs is None:
        return 1

    # Every Alcove-looking process except ourselves (PIDs that merely
    # belong to a venv stub, the launcher, the bot, or vector init).
    raw_matched = {
        pid for pid, (_ppid, cmd) in procs.items()
        if pid != _OWN_PID and _looks_like_alcove(cmd)
    }

    # The PID file wins when its PID is still a live Alcove process -
    # it names THIS install exactly (upgrade.py copies it into new
    # installs; PIDs get reused; both are handled by the validity check).
    pid_file_pid = _read_pid_file()
    pidfile_root = None
    if pid_file_pid is not None:
        if pid_file_pid in raw_matched:
            pidfile_root = pid_file_pid
        else:
            _remove_pid_file("stale - PID no longer running as Alcove")

    if pidfile_root is not None:
        roots = [pidfile_root]
    else:
        # Command-line fallback. If any match names this install via an
        # absolute path, restrict to those; relative launches (the
        # normal start.command / START.BAT case) can't be told apart, so
        # all matches are taken, as with start.command's pkill fallback.
        matched = raw_matched
        named = {pid for pid in matched if _names_our_install(procs[pid][1])}
        if named and named != matched:
            print(f"  Skipping {len(matched - named)} process(es) "
                  "belonging to another Alcove install")
            matched = named
        # Roots only: a matched process with a matched parent (e.g. the
        # modules.main child of the launcher, or the real interpreter
        # under the venv stub on Windows) dies with its subtree.
        roots = sorted(pid for pid in matched if procs[pid][0] not in matched)

    if not roots:
        _note("Alcove does not appear to be running.")
        return 0

    targets = set(roots) | _descendants(roots, procs)
    targets.discard(_OWN_PID)

    _note("Stopping Alcove...")
    for pid in roots:
        cmd = procs[pid][1]
        via = "  (alcove.pid)" if pid == pidfile_root else ""
        _note(f"  PID {pid} - {cmd[:110]}{via}")
    extra = len(targets) - len(roots)
    if extra:
        _note(f"  (plus {extra} child process[es])")

    if _IS_WINDOWS:
        failed = _stop_windows(roots)
    else:
        failed = _stop_posix(targets)

    # Verify against a fresh process list - anything from the target set
    # still showing up could not be stopped.
    procs2 = _enumerate_processes()
    if procs2 is not None:
        survivors = {p for p in targets if p in procs2}
        if survivors:
            failed = sorted(set(failed) | survivors)

    if failed:
        for pid in failed:
            _warn(f"could not stop PID {pid}")
        print("  Some Alcove processes could not be stopped.", file=sys.stderr)
        return 1

    if _QUIET:
        for pid in roots:
            print(f"Stopped previous Alcove process (PID {pid})")
    else:
        print(f"Stopped {len(targets)} process(es). Alcove is no longer running.")

    if pid_file_pid is not None and pidfile_root is not None:
        _remove_pid_file("its process was stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
