#!/usr/bin/env python3
# ============================================
# Alcove — download_update.py
# Explicit update check: downloads and installs a new Alcove release
# on demand — the same flow the bot's startup version check runs.
# ============================================
#
# Usage (normally invoked by the wizard's DOWNLOAD menu option):
#   python3 download_update.py          (Mac / Linux)
#   python  download_update.py          (Windows)
#
# What this script does:
#   1. Reuses the update machinery from modules/alcove.py — the
#      latest.txt check, the y/n download prompt, the archive
#      download/install, the dependency installer, and the handoff
#      to the new install's upgrade.py assistant.
#   2. Bypasses CHECK_FOR_UPDATES_AT_STARTUP: the user asked for this
#      check explicitly, so the "unattended server" gate doesn't
#      apply here.
#   3. Prints a friendly result when no upgrade happened (up to
#      date / declined / failed) — feedback the silent startup check
#      never needs, but a menu pick does.
#
# Exit codes:
#   0  = no upgrade was performed (up to date / declined / failed)
#   42 = UPGRADE_EXIT_CODE — an upgrade ran to completion; do NOT
#        relaunch the old install (the wizard exits after this)
#   other nonzero = the upgrade assistant started but aborted (user
#        answered "no" to the shutdown confirmation because Alcove is
#        still running, cancelled, or errored) — finish manually with
#        the NEW install's utils/upgrade.py

import os
import sys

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


# modules/alcove.py must be importable; the wizard may run us from
# anywhere, so compute the project root from this file's location.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_MODULES_DIR = os.path.join(_ROOT, "modules")
if _MODULES_DIR not in sys.path:
    sys.path.insert(0, _MODULES_DIR)

try:
    import alcove
except Exception as e:
    # Most likely a fresh machine: dependencies aren't installed yet,
    # so alcove.py's own imports (certifi, ...) fail.
    print()
    print("  Could not load Alcove's updater:")
    print(f"      {e}")
    print()
    print("  Run the dependency installer first, then try again:")
    print("      python3 utils/install_deps.py")
    print()
    sys.exit(1)

print("  Checking for a newer version of Alcove...")
print()
status = alcove.check_for_update(force=True)

# We only get here when NO upgrade ran — a successful upgrade exits
# the whole process with code 42 from inside check_for_update().
print()
if status == "current":
    print(f"  You are on the latest version"
          f" (v{alcove._format_version(alcove.VERSION)}).")
elif status == "declined":
    print("  A newer version is available — you chose to skip it.")
    print("  Re-run this option anytime to upgrade.")
elif status == "advise_only":
    pass  # advice was already printed by the check itself
else:
    # "error" or "failed" — the details were printed above.
    print("  The update check could not be completed —")
    print("  see the message above.")
print()
sys.exit(0)
