#!/usr/bin/env python3
# ============================================
# Alcove — input_watchdog.py
# Per-script supervisor for input/<companion>/[subdir/]start.py scripts.
#
# Launched (fire-and-forget) by modules/main.py at process start ONLY
# (sentinel-guarded in on_ready so gateway reconnects / !switchCompanion
# never respawn it). This watchdog is NOT a daemon:
#   - It supervises exactly one start.py, one level deep: it Popen's the
#     script with cwd set to the script's own directory (so poorly-written
#     scripts with relative paths still resolve against their location)
#     and redirects the child's stdout/stderr to the log path it is given
#     (a timestamped logs/input_<companion>[_<agent>]_*.log file chosen
#     by main.py's launcher — swept daily by modules/purge.py).
#   - It exits when the child exits (mirroring the exit code).
#   - It kills the child and exits when its OWN parent dies — i.e. when
#     main.py is killed via SIGKILL, closed via console-close, or exits
#     for any reason — detected via os.getppid() polling: on Windows,
#     Linux, and macOS a child gets reparented when its parent dies, so
#     a changed ppid means the launching process is gone.
#
# Duplicate suppression across !restart (os.execv keeps the SAME pid, so
# pre-restart watchdogs survive): an OS-managed exclusive lock
# (fcntl.flock on POSIX / msvcrt.locking on Windows) on <script dir>/start.lock.
# The lock is released automatically by the OS when the holding process
# dies — including via SIGKILL — so a stale lock is impossible and the
# lock FILE never needs manual cleanup (its contents are irrelevant).
#
# Usage (invoked by main.py, not meant to be run by hand):
#   python utils/input_watchdog.py <python_exe> <start.py abs path> <log abs path>
# ============================================

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

if __package__:
    from .runtime_log import start_log_writer
else:
    from runtime_log import start_log_writer

# Poll interval for child-exit / parent-death detection. 2s is plenty:
# the stakes are "child outlives a dead parent by <=2s", which is fine.
_POLL_SECONDS = 2

# Platform lock imports (stdlib only, conditional).
_IS_WINDOWS = (os.name == "nt")
if not _IS_WINDOWS:
    import fcntl
else:
    import msvcrt


def _acquire_lock(lock_path):
    # Try to take the OS-managed exclusive lock on lock_path. Returns an
    # open file object (hold it for the process lifetime) on success, or
    # None if another watchdog already holds the lock (script is running).
    # O_CREAT + O_RDWR: create the anchor file if missing; contents unused.
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        if _IS_WINDOWS:
            # Lock the first byte region, non-blocking. Overlapped/other
            # holders raise OSError; a fresh (unwritten) file is fine —
            # msvcrt can lock a zero-length file's byte 0.
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Return a file object so the fd stays open (and locked) until
        # process exit; closing it would release the lock.
        return os.fdopen(fd, "r+")
    except OSError:
        # Lock held elsewhere — another instance is serving this script.
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def main():
    if len(sys.argv) < 4:
        print("input_watchdog: usage: input_watchdog.py <python_exe> <start.py> <log>", file=sys.stderr)
        return 2

    python_exe = sys.argv[1]
    script_path = Path(sys.argv[2]).resolve()
    log_path = Path(sys.argv[3]).resolve()

    if not script_path.is_file():
        print(f"input_watchdog: start script not found: {script_path}", file=sys.stderr)
        return 2

    script_dir = script_path.parent

    # Auto-refresh: if this script belongs to an installed input agent
    # (input/<companion>/<agent>/start.py), copy the latest start.py over
    # it from input_repo/<agent>/start.py before launching, so the
    # installed copy is always in sync with the repo source. Level-1
    # companion scripts (input/<companion>/start.py) and agents with no
    # repo counterpart are left untouched.
    #
    # Depth check: only input/<companion>/<agent>/start.py qualifies —
    # for it, script_dir.parent.parent is the input/ dir.
    agent_name = script_dir.name
    comp_dir = script_dir.parent          # input/<companion>
    input_dir = comp_dir.parent           # input/
    if input_dir.name == "input":
        project_root = input_dir.parent    # project root
        repo_script = project_root / "input_repo" / agent_name / "start.py"
        if repo_script.is_file():
            try:
                if repo_script.read_bytes() != script_path.read_bytes():
                    shutil.copy2(str(repo_script), str(script_path))
                    print(f"🔄 input_watchdog: refreshed {script_path} "
                          f"from input_repo/{agent_name}/start.py")
            except OSError as e:
                print(f"⚠️ input_watchdog: could not refresh from "
                      f"input_repo/{agent_name}/start.py ({e}) — "
                      f"launching existing copy", file=sys.stderr)

    lock_file = _acquire_lock(script_dir / "start.lock")
    if lock_file is None:
        print(f"↩️ input_watchdog: another instance is already running "
              f"{script_path} — skipping (lock held)")
        return 0

    # Belt-and-braces cd: Popen(cwd=...) below is what the child sees, but
    # chdir here too so anything the watchdog itself ever spawns (or any
    # relative path we touch) also resolves against the script's dir.
    try:
        os.chdir(str(script_dir))
    except OSError as e:
        print(f"input_watchdog: could not chdir to {script_dir}: {e}", file=sys.stderr)
        return 2

    parent_pid = os.getppid()

    # print(f"🚀 input_watchdog: launching {script_path} "
    #       f"(cwd: {script_dir}, log: {log_path}, parent pid: {parent_pid})")
    try:
        log_writer = start_log_writer(log_path)
    except OSError as e:
        print(f"input_watchdog: cannot open log {log_path} ({e}) — "
              f"falling back to inherited stdout", file=sys.stderr)
        log_writer = None

    log_pipe = log_writer.stdin if log_writer is not None else None
    try:
        child = subprocess.Popen(
            [python_exe, "-u", str(script_path)],
            cwd=str(script_dir),
            stdout=log_pipe,
            stderr=subprocess.STDOUT if log_pipe is not None else None,
        )
    except Exception as e:
        print(f"input_watchdog: failed to launch {script_path}: {e}", file=sys.stderr)
        return 2
    finally:
        if log_pipe is not None:
            log_pipe.close()

    # print(f"🟢 input_watchdog: started {script_path} (pid {child.pid})")

    while True:
        if log_writer is not None:
            log_writer.poll()
        code = child.poll()
        if code is not None:
            print(f"🏁 input_watchdog: {script_path} exited (code {code})")
            return code
        # Parent-death: when the launcher (main.py — or this watchdog's
        # direct spawner) dies, we get reparented and getppid() changes.
        # Console-close and SIGKILL both land here on Windows/Linux/macOS.
        if os.getppid() != parent_pid:
            # print(f"🛑 input_watchdog: parent gone — killing "
            #       f"{script_path} (pid {child.pid})")
            try:
                child.kill()
            except OSError:
                pass
            return 0
        time.sleep(_POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
