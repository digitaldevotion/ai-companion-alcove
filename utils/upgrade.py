#!/usr/bin/env python3
# ============================================
# Alcove — upgrade.py
# Interactive upgrade assistant: migrates personal files from a previous
# Alcove installation and merges config settings with the new template.
# ============================================
#
# What this script does:
#   1. Prompts for the path to the OLD Alcove directory (or accepts it
#      as an optional command-line argument, skipping the prompt).
#   2. Validates that it looks like a real Alcove install.
#   3. Copies personal files into this (new) directory:
#        - config.py
#        - databases/  (entire tree; vector / Fusion Search data
#          is copied along with it)
#        - companion_datafiles/  (entire folder)
#        - skills/  (personal skill folders not already present)
#        - input/  (per-companion input stream scripts and data)
#        - output/  (entire folder, if present)
#   4. Backs up the freshly copied config.py.
#   5. Merges new config_template.py settings into config.py,
#      preserving all existing user values.
#   5b. Offers Alcove Aware (input agents) for the default companion when
#      the old install had a default companion but no input agents were
#      installed for it; if accepted, hands over to
#      input_agents.py --companion default.
#   6. Installs / verifies Python dependencies (skipped when
#      --skip-deps is passed — the updater already ran them).
#   7. Prints a summary and next steps.
#
# The assistant is a full-screen, arrow-key driven interface (see
# upgrade_ui.py, built on wizard.py: arrows / TAB / ENTER / ESC, number keys
# to jump, M toggles click sounds). It falls back to plain text prompts when
# there is no interactive terminal (or with --plain). Either way every step,
# answer and result is written to logs/upgrade_<timestamp>.log.
#
# Usage:
#   cd /path/to/new-alcove
#   python3 upgrade.py          (Mac / Linux)
#   python  upgrade.py          (Windows)
#   python3 upgrade.py /path/to/old/alcove
#                               (optional: skip the path prompt)
#
# Flags used when launched by alcove.py's updater:
#   --skip-shutdown-confirm     old instance already stopped by launchers
#   --skip-deps                 install_deps.py already ran in the updater
#   --plain                     plain text prompts instead of full-screen

import argparse
import ast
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

import contextlib
import shutil
import threading
import traceback
from datetime import datetime
from pathlib import Path


# ── Tee logging into <project root>/logs/ ──────────────────────────
# Mirror this script's stdout/stderr into a timestamped log file under
# logs/ (naming convention shared with the launcher logs: alcove_ and
# install_deps_ prefixes). Installed after the venv re-exec block above
# so the log captures the post-re-exec run (the pre-exec copy only
# re-execs and prints nothing). When this script runs install_deps via
# `import install_deps`, the subprocess output flows into THIS log too
# (install_deps.main() prints to the same teed stdout). The file is
# swept by the daily purge task (modules/purge.py, LOG_RETENTION_DAYS).
_LOG_FH = None                 # the open log file (set by _start_tee_log)
_LOG_LOCK = threading.Lock()   # the full-screen UI logs from two threads


class _TeeStream:
    """Write-through wrapper: every write goes to the console stream AND
    the shared log file. line_buffering is forced on so progress prints
    flushed with end="", flush=True appear in the file promptly."""

    def __init__(self, stream, log_fh):
        self._stream = stream
        self._log = log_fh

    last_char = "\n"      # last character written (see PlainUI.note)

    def write(self, data):
        if data:
            self.last_char = data[-1]
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            self._log.write(data)
            self._log.flush()
        except Exception:
            pass
        return len(data)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass
        try:
            self._log.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._stream.isatty()
        except Exception:
            return False

    def fileno(self):
        return self._stream.fileno()


def _start_tee_log(prefix):
    """Install the tee wrappers; return the log path (or None on failure —
    logging must never break the upgrade)."""
    global _LOG_FH
    try:
        # ROOT is resolved below from __file__; resolve it early here the
        # same way so the tee is independent of the later sys.path work.
        here = Path(__file__).resolve().parent
        root = here.parent if here.name == "utils" else here
        logs_dir = root / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace",
                      buffering=1)
        sys.stdout = _TeeStream(sys.stdout, log_fh)
        sys.stderr = _TeeStream(sys.stderr, log_fh)
        _LOG_FH = log_fh
        return log_path
    except Exception:
        return None


_LOG_PATH = _start_tee_log("upgrade")

# Add project root and utils dir to sys.path so modules and other utils can be imported
HERE = Path(__file__).parent.resolve()
if HERE.name == "utils":
    ROOT = HERE.parent
else:
    ROOT = HERE

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from modules.upgrade_config import collect_assignments, merge_config, parse_overrides

TEMPLATE_PATH = HERE / "config_template.py"
CONFIG_PATH = ROOT / "config.py"
OVERRIDES_PATH = HERE / "upgrade_overrides.dat"
DATAFILES_DIR = "companion_datafiles"

# Python executable name for displaying example commands back to the user.
# Uses the name of whatever interpreter is currently running this script
# (e.g. "python3" on macOS/Linux, "python.exe" on Windows), stripped of
# the .exe suffix so copy-pasted commands look natural.
PY_CMD = Path(sys.executable).stem or "python"


def _is_location_var_empty(source, var_name):
    """Return True if *var_name* is not defined in *source* or is set to an
    empty string / empty list (i.e. the user relies on auto-discovery)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == var_name):
            val = node.value
            if isinstance(val, ast.Constant) and val.value == "":
                return True
            if isinstance(val, ast.List) and len(val.elts) == 0:
                return True
            return False
    return True


# ── Logging helpers ────────────────────────────────────────────────────────
# Everything the user sees — in either interface — also ends up in the log.
# In plain mode that happens through the tee on stdout; in full-screen mode
# the UI writes its frames to the real console stream underneath the tee and
# sends the equivalent plain text here, so the log never holds ANSI codes.

def log_raw(text):
    """Write text (as-is) to the upgrade log only."""
    if _LOG_FH is None:
        return
    with _LOG_LOCK:
        try:
            _LOG_FH.write(text)
            _LOG_FH.flush()
        except Exception:
            pass


def log_line(text=""):
    log_raw(text + "\n")


# ── Interfaces ─────────────────────────────────────────────────────────────

def ask(prompt, default=None):
    """Prompt the user for input."""
    if default:
        prompt = f"{prompt} [{default}]: "
    else:
        prompt = f"{prompt}: "
    answer = input(prompt).strip()
    return answer if answer else default


class _PlainStep:
    def done(self, mark, text=""):
        print(mark + (" " + text if text else ""))


class PlainUI:
    """The original line-based interface (also the non-interactive fallback)."""

    interactive = False

    def open(self): pass
    def close(self): pass
    def set_summary(self, lines): pass
    def farewell(self): pass
    def task(self, name): pass
    def task_result(self, mark, text=""): pass
    def begin_page(self): pass

    def line(self, text=""):
        print(text)

    def note(self, text):
        # a prompt's answer isn't echoed into the log, so the cursor may be
        # mid-line; start the note on a fresh line
        if getattr(sys.stdout, "last_char", "\n") != "\n":
            log_raw("\n")
        log_line(text)

    def end_page(self, title, kind="info", pause=None):
        if pause:
            input(pause)

    def intro(self, banner, new_dir, old_home, log_path):
        for text in banner:
            print(text)

    def confirm(self, title, lines, question, yes="Yes", no="No", plain_show=True):
        if plain_show:
            for text in lines:
                print(text)
        answer = ask(question)
        return bool(answer) and answer.lower() == "y"

    def pick_old_dir(self, candidates, validate, initial):
        if candidates:
            print()
            print("   Previous Alcove directories found in parent folder:")
            for d in candidates:
                print(f"      • {d}")
            print()
        return ask("Enter the path to your PREVIOUS Alcove directory you wish to upgrade from\n")

    def confirm_start(self, old_dir, new_dir, interactive_pick):
        print()
        print(f"OLD directory: \n{old_dir}")
        print()
        print(f"NEW directory: \n{new_dir}")
        print()
        return True

    def choose_disposition(self, info_lines, option_lines, compact_lines=()):
        for text in list(info_lines) + list(option_lines):
            print(text)
        while True:
            answer = ask("  Enter 1 or 2")
            if answer in ("1", "2"):
                return answer
            print()
            print("   Please type 1 or 2.")
            print()

    def step(self, label):
        print(f"   {label} ... ", end="", flush=True)
        return _PlainStep()

    def run_migration(self, fn, tasks):
        return fn()

    def review_results(self, rc, report, backup_name):
        if rc != 0:
            return
        try:
            input("Please review upgrade results above \nthen press return/enter if ready to continue... ")
        except EOFError:
            pass

    @contextlib.contextmanager
    def suspended(self, title, prompt=True):
        yield


def _make_ui(force_plain=False):
    """Full-screen UI when the terminal supports it, else the plain one."""
    if force_plain:
        return PlainUI()
    try:
        import wizard as W
        needed = ("Sound", "Keyboard", "layout", "LOGO", "interactive")
        if all(hasattr(W, n) for n in needed) and W.interactive():
            import upgrade_ui
            return upgrade_ui.FullScreenUI(log_line, log_raw)
    except Exception:
        pass
    return PlainUI()


def _message(ui, title, lines, kind="error"):
    """Show a closing message (errors / final notes) in either interface."""
    ui.begin_page()
    for text in lines:
        ui.line(text)
    ui.end_page(title, kind)


# ── Main upgrade flow ──────────────────────────────────────────────────────

# Rows of the live checklist (full-screen UI): (task name, label).
TASKS = [
    ("folders", "Auto-discovery folders"),
    ("config", "config.py"),
    ("databases", "databases/"),
    ("datafiles", DATAFILES_DIR + "/"),
    ("skills", "skills/"),
    ("input", "input/"),
    ("output", "output/"),
    ("pid", "*.pid files"),
    ("backup", "Config backup"),
    ("merge", "Merge config settings"),
]


def _clean_path(text):
    """Tidy a typed / pasted / dragged path: quotes and escaped spaces."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    if os.name != "nt":
        text = text.replace("\\ ", " ")
    return text.strip()


def _check_old_dir(path_str):
    """Returns (old_dir, error_lines_or_None) for a user-supplied path."""
    old_dir = Path(path_str).expanduser().resolve()

    # Validate it's not the same directory
    if old_dir == ROOT:
        return old_dir, ["",
                         "❌ That's the same directory as this one!",
                         "   The old Alcove directory must be a DIFFERENT folder.",
                         f"   This (new) directory: {ROOT}"]

    # Validate it looks like an Alcove install
    if not old_dir.is_dir():
        return old_dir, [f"❌ Directory not found: {old_dir}"]

    if not (old_dir / "config.py").exists():
        return old_dir, [f"❌ No config.py found in {old_dir}",
                         "   Are you sure that's an Alcove directory?"]
    return old_dir, None


def _migrate(ui, old_dir):
    """Steps 2c-5: copy personal files and merge config. Returns
    (rc, backup_path, report). Runs in a worker thread in full-screen mode,
    so it must not prompt — it only reports through `ui`."""
    old_config = old_dir / "config.py"

    # ── 2c. Ensure companion_datafiles/ auto-discovery subdirectories exist ──
    # Create the default/ profile directory and its auto-discovery subdirs in
    # the NEW install BEFORE the copy. The companion_datafiles copy below uses
    # dirs_exist_ok=True so old files are merged in on top of these pre-created
    # subdirs rather than wiping them. main.py's periodic auto-discovery then
    # populates the matching config variables from whatever the user drops into
    # each folder.
    ui.task("folders")
    ui.line("── Ensuring auto-discovery subdirectories ──")
    AUTO_DISCOVER_SUBDIRS = [
        "1_system_prompt",
        "2_secondary_instructions",
        "3_context_history",
        "4_context_reference",
        "5_search_reference",
        "6_reference_images",
    ]
    new_datafiles_pre = ROOT / DATAFILES_DIR
    new_datafiles_pre.mkdir(exist_ok=True)
    default_dir = new_datafiles_pre / "default"
    s = ui.step(f"{DATAFILES_DIR}/default/")
    if default_dir.is_dir():
        s.done("✅", "exists")
    else:
        default_dir.mkdir(parents=True, exist_ok=True)
        s.done("➕", "created")
    for sub in AUTO_DISCOVER_SUBDIRS:
        sub_path = default_dir / sub
        s = ui.step(f"{DATAFILES_DIR}/default/{sub}/")
        if sub_path.is_dir():
            s.done("✅", "exists")
        else:
            sub_path.mkdir(parents=True, exist_ok=True)
            s.done("➕", "created")
    ui.task_result("✅", "ready")
    ui.line()

    # ── 3. Copy personal files ──
    ui.line("── Copying personal files ──")
    files_copied = 0

    # config.py
    ui.task("config")
    s = ui.step("config.py")
    shutil.copy2(old_config, CONFIG_PATH)
    s.done("✅")
    files_copied += 1

    # databases/ — copy the entire tree (all companion DBs + registry.db).
    # Hidden files like .DS_Store are always excluded. Vector stores
    # (search_vectors_data/) are always copied along with the rest of
    # the tree (copy_vectors is forced to True).
    ui.task("databases")
    old_dbs_dir = old_dir / "databases"
    if old_dbs_dir.is_dir():
        (ROOT / "databases").mkdir(exist_ok=True)

        has_vector_data = any(
            f.is_file()
            for d in old_dbs_dir.rglob("search_vectors_data") if d.is_dir()
            for f in d.rglob("*")
        )

        copy_vectors = True
        # if has_vector_data:
        #     print()
        #     print("   The old install has Fusion Search vector data")
        #     print("   (databases/<companion>/search_vectors_data/).")
        #     print(" ")
        #     print("   Should I copy it over (y), or skip it (n) ")
        #     answer = ask("   and let the next Alcove run rebuild it? (y/n)")
        #     copy_vectors = bool(answer) and answer.lower() == "y"
        #     print()

        if copy_vectors:
            # Vector stores already present in the new install are removed
            # first so stale Chroma shards don't linger beside the incoming
            # ones (dirs_exist_ok would otherwise merge them).
            for vec_dir in (ROOT / "databases").rglob("search_vectors_data"):
                if vec_dir.is_dir():
                    try:
                        shutil.rmtree(vec_dir)
                    except OSError as e:
                        ui.line(f"⚠  Could not remove existing {vec_dir}: {e}")

        s = ui.step("databases/")

        def _ignore_dbs_tree(directory, contents):
            if copy_vectors:
                return [c for c in contents if c.startswith(".")]
            return [c for c in contents
                    if c == "search_vectors_data" or c.startswith(".")]

        shutil.copytree(old_dbs_dir, ROOT / "databases",
                        dirs_exist_ok=True, ignore=_ignore_dbs_tree)
        db_count = sum(1 for p in (ROOT / "databases").rglob("*.db") if p.is_file())
        if db_count:
            detail = f"{db_count} database file(s)"
            if copy_vectors:
                detail += "; vector data included"
            elif has_vector_data:
                detail += "; vector data skipped (rebuilds on startup)"
            s.done("✅", f"({detail})")
            files_copied += 1
        else:
            s.done("⬜", "(no .db files found)")
    else:
        # Pre-2.0 layout: companion_data.db lived at the install root
        old_root_db = old_dir / "companion_data.db"
        if old_root_db.exists():
            (ROOT / "databases").mkdir(exist_ok=True)
            dest = ROOT / "databases" / "companion_data.db"
            s = ui.step("databases/companion_data.db")
            shutil.copy2(old_root_db, dest)
            s.done("✅", f"({old_root_db.stat().st_size / 1024:.0f} KB)")
            files_copied += 1
        else:
            ui.step("databases/").done("⬜", "not found (starting fresh)")

    # companion_datafiles/
    ui.task("datafiles")
    old_datafiles = old_dir / DATAFILES_DIR
    new_datafiles = ROOT / DATAFILES_DIR
    if old_datafiles.is_dir():
        s = ui.step(f"{DATAFILES_DIR}/")
        file_count = sum(1 for _ in old_datafiles.rglob("*") if _.is_file())

        # Determine which top-level auto-discovery folders to divert into
        # default/ instead of copying to the root of companion_datafiles/.
        LOCATION_VAR_TO_FOLDER = {
            "SYSTEM_PROMPT_LOCATION": "1_system_prompt",
            "INSTRUCTION_LOCATIONS": "2_secondary_instructions",
            "CONTEXT_HISTORY_LOCATIONS": "3_context_history",
            "CONTEXT_REFERENCE_LOCATIONS": "4_context_reference",
            "SEARCH_REFERENCE_LOCATIONS": "5_search_reference",
        }
        old_config_src = old_config.read_text()
        divert_folders = set()
        for var_name, folder_name in LOCATION_VAR_TO_FOLDER.items():
            if _is_location_var_empty(old_config_src, var_name):
                divert_folders.add(folder_name)
        # 6_reference_images has no legacy config variable; divert it into
        # default/ whenever it exists as a legacy top-level folder so it is
        # copied alongside the other diverted auto-discovery folders.
        if (old_datafiles / "6_reference_images").is_dir():
            divert_folders.add("6_reference_images")

        def _ignore_top_auto_discovery(directory, contents):
            if directory == str(old_datafiles):
                return [c for c in contents if c in divert_folders]
            return []

        shutil.copytree(old_datafiles, new_datafiles, dirs_exist_ok=True,
                        ignore=_ignore_top_auto_discovery)
        s.done("✅", f"({file_count} files)")
        files_copied += 1

        # Copy diverted auto-discovery folders into default/ instead.
        migrated = []
        for folder_name in sorted(divert_folders):
            src_folder = old_datafiles / folder_name
            dst_folder = new_datafiles / "default" / folder_name
            if not src_folder.is_dir():
                continue
            src_file_count = sum(1 for _ in src_folder.rglob("*") if _.is_file())
            if src_file_count == 0:
                continue
            shutil.copytree(src_folder, dst_folder, dirs_exist_ok=True)
            migrated.extend(
                f"default/{folder_name}/{f.relative_to(src_folder)}"
                for f in src_folder.rglob("*")
                if f.is_file()
            )
        if migrated:
            ui.line(f"   → {len(migrated)} auto-discovered file(s) diverted into {DATAFILES_DIR}/default/:")
            for f in migrated:
                ui.line(f"      → {f}")
    else:
        ui.step(f"{DATAFILES_DIR}/").done("⬜", "not found (using defaults)")

    # skills/ — copy personal skill directories from the old install. A skill
    # folder is only copied when it does NOT already exist in the new install
    # (so built-in / updated skills win) and its name does NOT start with
    # "test-" (test skills are disposable and skipped on upgrade).
    ui.task("skills")
    old_skills = old_dir / "skills"
    new_skills = ROOT / "skills"
    if old_skills.is_dir():
        new_skills.mkdir(exist_ok=True)

        def _ignore_hidden(directory, contents):
            return [c for c in contents if c.startswith(".")]

        copied_skills = []
        skipped_skills = 0
        for entry in sorted(old_skills.iterdir()):
            if not entry.is_dir():
                continue
            name = entry.name
            if name.startswith("test-"):
                skipped_skills += 1
                continue
            dest = new_skills / name
            if dest.exists():
                skipped_skills += 1
                continue
            shutil.copytree(entry, dest, ignore=_ignore_hidden)
            copied_skills.append(name)

        if copied_skills or skipped_skills:
            s = ui.step("skills/")
            if copied_skills:
                detail = f"{len(copied_skills)} copied"
                if skipped_skills:
                    detail += f", {skipped_skills} skipped"
                s.done("✅", f"({detail})")
                for n in copied_skills:
                    ui.line(f"      → {n}")
                files_copied += 1
            else:
                s.done("⬜", f"({skipped_skills} skipped, none to copy)")
        else:
            ui.step("skills/").done("⬜", "(no skill folders in old install)")
    else:
        ui.step("skills/").done("⬜", "not found (using defaults)")

    # input/ — copy per-companion input stream dirs (start.py scripts,
    # registries, pending event files). start.lock files are OS-managed
    # locks whose contents are irrelevant, so copying them is harmless;
    # hidden entries and __pycache__ dirs are skipped.
    ui.task("input")
    old_input = old_dir / "input"
    if old_input.is_dir():
        s = ui.step("input/")

        def _ignore_input_junk(directory, contents):
            return [c for c in contents
                    if c.startswith(".") or c == "__pycache__"]

        def _is_junk(p):
            return any(part.startswith(".") or part == "__pycache__"
                       for part in p.relative_to(old_input).parts)

        file_count = sum(1 for p in old_input.rglob("*")
                        if p.is_file() and not _is_junk(p))
        shutil.copytree(old_input, ROOT / "input", dirs_exist_ok=True,
                        copy_function=shutil.copy2,
                        ignore=_ignore_input_junk)
        if file_count:
            s.done("✅", f"({file_count} files)")
            files_copied += 1
        else:
            s.done("⬜", "(empty)")
    else:
        ui.step("input/").done("⬜", "not found (starting fresh)")

    # output/ — copy saved media (images/videos) if present. copytree's
    # copy_function (shutil.copy2) preserves file modification timestamps so
    # the retention cleanup continues on the old install's timeline.
    ui.task("output")
    old_output = old_dir / "output"
    if old_output.is_dir():
        s = ui.step("output/")

        def _ignore_output_hidden(directory, contents):
            return [c for c in contents if c.startswith(".")]

        media_count = sum(1 for p in old_output.rglob("*")
                          if p.is_file() and not p.name.startswith("."))
        shutil.copytree(old_output, ROOT / "output", dirs_exist_ok=True,
                        copy_function=shutil.copy2,
                        ignore=_ignore_output_hidden)
        if media_count:
            s.done("✅", f"({media_count} files, timestamps preserved)")
            files_copied += 1
        else:
            s.done("⬜", "(empty)")
    else:
        ui.step("output/").done("⬜", "not found (starting fresh)")

    # *.pid files — copy any PID files (e.g. alcove.pid) from the old install
    # so start.command can kill the previous process by PID instead of falling
    # back to a broad pkill that may hit unrelated Alcove processes.
    ui.task("pid")
    old_pid_files = sorted(old_dir.glob("*.pid"))
    if old_pid_files:
        s = ui.step("*.pid")
        for pid_file in old_pid_files:
            shutil.copy2(pid_file, ROOT / pid_file.name)
        s.done("✅", f"({len(old_pid_files)} pid file(s))")
        files_copied += 1
    else:
        ui.step("*.pid").done("⬜", "not found (start.command will use pkill fallback)")

    ui.line(f"\n   {files_copied} item(s) copied.")

    # ── 4. Back up the (now-copied) config.py ──
    ui.line()
    ui.line("── Merging config settings ──")

    ui.task("backup")
    stamp = datetime.now().strftime("%Y%m%d")
    backup_path = ROOT / f"config_backup_{stamp}.py"
    if backup_path.exists():
        stamp_full = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = ROOT / f"config_backup_{stamp_full}.py"
    shutil.copy2(CONFIG_PATH, backup_path)
    ui.line(f"   📦 Config backup: {backup_path.name}")
    ui.task_result("✅", backup_path.name)

    # ── 5. Merge template + user config ──
    ui.task("merge")
    template_src = TEMPLATE_PATH.read_text()
    user_src = CONFIG_PATH.read_text()

    try:
        collect_assignments(template_src)
    except SyntaxError as e:
        ui.line(f"   ❌ Syntax error in {TEMPLATE_PATH.name}: {e}")
        return 1, backup_path, None

    try:
        collect_assignments(user_src)
    except SyntaxError as e:
        ui.line(f"   ❌ Syntax error in your config.py: {e}")
        ui.line(f"      Fix the error and re-run. Your backup is at {backup_path.name}.")
        return 1, backup_path, None

    try:
        overrides = parse_overrides(OVERRIDES_PATH)
        new_source, report = merge_config(template_src, user_src, overrides=overrides)
    except SyntaxError as e:
        ui.line(f"   ❌ Merged config has a syntax error: {e}")
        ui.line(f"      config.py is unchanged. Backup: {backup_path.name}")
        return 1, backup_path, None

    CONFIG_PATH.write_text(new_source)

    ui.line()
    ui.line(f"   ✅ Merged {report['total']} template variables into config.py")
    ui.line(f"      • {len(report['preserved'])} values preserved from your old config")
    for n in report["preserved"]:
        ui.line(f"          ~ {n}")
    if report.get("renamed"):
        ui.line(f"      • {len(report['renamed'])} variable(s) renamed (old-name values carried over)")
        for n in report["renamed"]:
            ui.line(f"          ~ {n}")
    ui.line(f"      • {len(report['unchanged'])} values already matched the template")
    ui.line(f"      • {len(report['added'])} new variables added with template defaults")
    for n in report["added"]:
        ui.line(f"          + {n}")
    if report["overridden"]:
        ui.line(f"      • {len(report['overridden'])} variable(s) force-replaced with template value (see upgrade_overrides.dat)")
        for n in report["overridden"]:
            ui.line(f"          ! {n}")

    if report["removed"]:
        ui.line()
        ui.line(f"   ⚠  {len(report['removed'])} variable(s) from your old config are NOT in the new template:")
        for n in report["removed"]:
            ui.line(f"          ? {n}")
        ui.line("      These were dropped from config.py but remain in your backup.")

    ui.task_result("✅", f"{report['total']} variables")
    return 0, backup_path, report


# ── Alcove Aware offer ─────────────────────────────────────────────────────

ALCOVE_AWARE_INTRO = [
    "Alcove Aware lets your companion stay aware of the world, and of "
    "itself, between conversations.",
    "",
    "Small background \"input agents\" quietly feed it things like the "
    "weather, the moon phase, current news and events, an emotional-state "
    "engine, and little events from its day. Your companion works them into "
    "conversation naturally.",
    "",
    "Your default companion doesn't have any input agents yet. You can "
    "choose which ones to turn on now, and add or remove them later from "
    "the admin wizard.",
]


def _visible_subdirs(path):
    """Names of visible (not hidden, not __pycache__) subdirectories."""
    try:
        return [e.name for e in Path(path).iterdir()
                if e.is_dir() and not e.name.startswith(".")
                and e.name != "__pycache__"]
    except OSError:
        return []


def _should_offer_alcove_aware(old_dir):
    """True when the OLD install had a default companion
    (companion_datafiles/default/), nothing is installed under
    input/default/<agent>/ in the NEW install after migration, and
    input_repo/ has agents to offer."""
    if not (Path(old_dir) / DATAFILES_DIR / "default").is_dir():
        return False
    if _visible_subdirs(ROOT / "input" / "default"):
        return False
    if not _visible_subdirs(ROOT / "input_repo"):
        return False
    return True


def _offer_alcove_aware(ui, old_dir):
    """Ask whether to enable Alcove Aware for the default companion and, if
    so, run the input agent manager's picker. Never fails the upgrade."""
    try:
        offer = _should_offer_alcove_aware(old_dir)
    except Exception as e:
        ui.note(f"Alcove Aware check failed ({e}); skipping the offer")
        return
    if not offer:
        return
    script = HERE / "input_agents.py"
    if not script.is_file():
        ui.note("Alcove Aware offer skipped: input_agents.py not found")
        return
    if not ui.interactive and not (sys.stdin and sys.stdin.isatty()):
        ui.note("Alcove Aware offer skipped: no interactive terminal")
        return

    wanted = ui.confirm(
        "Enable Alcove Aware?", ALCOVE_AWARE_INTRO,
        "Enable Alcove Aware features for your default companion? (Y/N)",
        yes="Yes, let me choose input agents", no="No, skip for now")
    ui.note("Answer: enable Alcove Aware for default companion = "
            + ("yes" if wanted else "no"))
    if not wanted:
        ui.line()
        ui.line("   Skipped. Add input agents any time from the admin wizard")
        ui.line("   (Add/Remove Alcove Aware Input Agents).")
        return

    import subprocess
    cmd = [sys.executable, str(script), "--companion", "default"]
    if not ui.interactive:
        cmd.append("--plain")
    rc = None
    with ui.suspended("Alcove Aware input agents", prompt=False):
        try:
            rc = subprocess.run(cmd, cwd=str(ROOT)).returncode
        except (OSError, KeyboardInterrupt) as e:
            ui.line(f"   ⚠  Could not run the input agent manager: {e}")
    ui.note(f"Input agent manager finished with exit code {rc}")
    if rc == 0:
        ui.line("   Alcove Aware step finished (see logs/input_agents_*.log).")
    else:
        ui.line("   ⚠  The input agent step did not complete. You can run it later from")
        ui.line(f"      the admin wizard, or:  {PY_CMD} utils/input_agents.py")
    ui.line()


def _run_upgrade(ui, old_home=None, skip_shutdown_confirm=False, skip_deps=False):
    old_home = old_home.strip() if old_home else None
    banner = ["",
              "=" * 56,
              "  Alcove Upgrade Assistant",
              "=" * 56,
              "",
              "This script migrates your personal files and settings",
              "from an existing Alcove installation into this new one."]
    if _LOG_PATH is not None:
        banner.append(f"Log file: {_LOG_PATH}")
    banner.append("")
    ui.intro(banner, ROOT, old_home, _LOG_PATH)

    # ── 0. Make sure the old bot is stopped ──
    if skip_shutdown_confirm:
        ui.line("   Shutdown confirmation skipped — launched by Alcove's updater,")
        ui.line("   which stops the previous Alcove instance before upgrading.")
        ui.line()
    else:
        stopped = ui.confirm(
            "Is Alcove stopped?",
            ["The old Alcove must not be running while its files are copied.",
             "Stop it first (Ctrl+C in its terminal, or end the process)."],
            "Did you shut down the existing Alcove process? (Y/N)",
            yes="Yes, it is stopped", no="No, not yet", plain_show=False)
        ui.note("Answer: old Alcove shut down = " + ("yes" if stopped else "no"))
        if not stopped:
            _message(ui, "Stop Alcove first", [
                "",
                "   Please stop the bot first (Ctrl+C in its terminal or whatever process),",
                "   you normally follow then re-run this script."])
            return 1
        ui.line()

    # ── 1. Validate this directory looks like a new Alcove install ──
    if not TEMPLATE_PATH.exists():
        _message(ui, "Cannot upgrade", [
            "❌ config_template.py not found in this directory.",
            "   Run this script from inside the NEW Alcove folder."])
        return 1

    # ── 1b. List previous Alcove directories in parent folder ──
    previous_alcove_dirs = []
    parent_dir = ROOT.parent
    if parent_dir.is_dir():
        for entry in sorted(parent_dir.iterdir()):
            if entry.is_dir() and entry != ROOT and (entry / "config.py").exists():
                previous_alcove_dirs.append(entry)

    while True:
        # ── 2. Old directory: use the supplied path, or ask ──
        if old_home:
            old_path_str = old_home
        else:
            old_path_str = ui.pick_old_dir(
                previous_alcove_dirs,
                lambda text: _check_old_dir(_clean_path(text)),
                str(ROOT.parent) + os.sep)
            if not old_path_str:
                _message(ui, "No directory chosen", ["❌ No path provided. Exiting."])
                return 1
            if ui.interactive:
                old_path_str = _clean_path(old_path_str)

        old_dir, problem = _check_old_dir(old_path_str)
        if problem:
            _message(ui, "Cannot upgrade", problem)
            return 1
        ui.note(f"Answer: old Alcove directory = {old_dir}")

        # ── 2b. Check if the new directory is next to the old one ──
        old_parent = old_dir.parent
        if ROOT.parent != old_parent:
            head = ["",
                    "⚠  This new directory isn't next to your old install.",
                    f"   Old install:  {old_dir}",
                    f"   Running from: {ROOT}",
                    ""]
            expected_dest = old_parent / ROOT.name
            if expected_dest.exists():
                _message(ui, "Cannot relocate", head + [
                    f"❌ Cannot auto-relocate: {expected_dest} already exists.",
                    "   Remove or rename it first, or move this folder manually."])
                return 1
            move = ui.confirm(
                "Move the new install?", head,
                f"Move this directory to {expected_dest}? (Y/N)",
                yes="Yes, move it next to the old install",
                no="No, continue from the current location")
            ui.note("Answer: move new install next to old = " + ("yes" if move else "no"))
            if not move:
                ui.line()
                ui.line("   Continuing from the current location. You can move it later.")
            else:
                ui.begin_page()
                ui.line()
                s = ui.step(f"Moving {ROOT.name}/ → {old_parent}/")
                try:
                    shutil.copytree(ROOT, expected_dest)
                    s.done("✅")
                    ui.line()
                    ui.line(f"   ✅ Copied to: {expected_dest}")
                    ui.line()
                    ui.line(f"   Please re-run the upgrade from the new location:")
                    if os.name == "nt":
                        ui.line(f"     Windows (Command Prompt):")
                        ui.line(f"       cd /d \"{expected_dest}\"")
                        ui.line(f"     Windows (PowerShell / Windows Terminal):")
                        ui.line(f"       cd \"{expected_dest}\"")
                    else:
                        ui.line(f"     cd \"{expected_dest}\"")
                    rerun_cmd = f"{PY_CMD} upgrade.py"
                    if old_home:
                        rerun_cmd += f" \"{old_dir}\""
                    ui.line(f"     {rerun_cmd}")
                    ui.line()
                    ui.line(f"   (You can delete {ROOT} after confirming the new location works.)")
                    ui.end_page("Copied to the new location", "ok")
                    return 0
                except Exception as e:
                    s.done("❌")
                    ui.line(f"   Failed to copy: {e}")
                    ui.line(f"   Move the folder manually and re-run.")
                    ui.end_page("Could not copy", "error")
                    return 1

        if ui.confirm_start(old_dir, ROOT, interactive_pick=not old_home):
            break

    # ── 3-5. Copy personal files, back up + merge config ──
    rc, backup_path, report = ui.run_migration(lambda: _migrate(ui, old_dir), TASKS)
    if rc != 0:
        ui.review_results(rc, report, None)
        return rc

    # ── 6. Install / verify Python dependencies ──
    ui.line()
    ui.review_results(0, report, backup_path.name)
    ui.line()

    # ── 5b. Offer Alcove Aware (input agents) for the default companion ──
    _offer_alcove_aware(ui, old_dir)
    deps_rc = 0
    if skip_deps:
        # alcove.py's updater already ran the NEW install's
        # install_deps.py before launching us — nothing to do here.
        ui.line("   Dependencies were already installed by the updater — skipping.")
        ui.line()
    else:
        with ui.suspended("Installing / verifying Python dependencies"):
            try:
                import install_deps
                # install_deps installs its own tee log on import; snapshot and
                # restore our streams around the call so the two log files don't
                # nest (each script's output lands in exactly one log).
                _saved_out, _saved_err = sys.stdout, sys.stderr
                try:
                    deps_rc = install_deps.main()
                finally:
                    sys.stdout, sys.stderr = _saved_out, _saved_err
            except Exception as e:
                ui.line(f"   ⚠  Could not run dependency installer: {e}")
                ui.line(f"      Run it manually with:  {PY_CMD} install_deps.py")
                deps_rc = 1
        ui.note(f"Dependency installer finished with exit code {deps_rc}")

    # ── 7. Old directory disposition ──
    ui.line()
    ui.line("=" * 56)
    ui.line("  Upgrade complete!")
    ui.line("=" * 56)
    ui.begin_page()

    # Outcome values used by the next-steps text below:
    #   "renamed"   both renames done — the new install now lives at
    #               the old folder's name and location
    #   "old_saved" old was renamed to *_bu, but the new install could
    #               not take over its name (rename it manually later)
    #   "failed"    nothing was renamed (do both renames manually)
    #   "left"      user chose to keep the old directory in place —
    #               ALSO the only outcome reachable on Windows, which
    #               skips the disposition question entirely (see below)
    outcome = "left"
    backup_name = None

    # Renaming only makes sense when the new install is a SEPARATE
    # directory (not nested inside the old one — renaming a parent
    # would drag the new install along with it).
    nested = old_dir in ROOT.parents
    if nested:
        ui.line()
        ui.line("  Your old Alcove directory is still in place:")
        ui.line(f"      {old_dir}")
        ui.line()
        ui.line("  The new install sits INSIDE the old directory, so it")
        ui.line("  cannot be renamed automatically. Leave things as they")
        ui.line("  are, or move the new folder out by hand and re-run")
        ui.line("  this script from its new location.")
    elif os.name == "nt":
        # Windows cannot rename a directory while any process (including
        # this script and its cmd.exe / START.BAT parent) has it as its
        # current working directory — os.rename would fail with a
        # PermissionError every time. Skip the 1/2 disposition question
        # and just tell the user where the new directory lives and how
        # to finish the renames by hand.
        ui.line()
        ui.line("  Your OLD Alcove directory is still in place:")
        ui.line(f"      {old_dir}")
        ui.line()
        ui.line("  Your NEW Alcove directory is here:")
        ui.line(f"      {ROOT}")
        ui.line()
        ui.line("  Windows cannot rename folders that running programs")
        ui.line("  (including this one) are using, so the rename cannot")
        ui.line("  be done automatically. Start Alcove from the NEW")
        ui.line("  location above, or close any terminals running from")
        ui.line("  these folders and rename manually to keep your old")
        ui.line("  folder name and location:")
        ui.line()
        ui.line("    Windows (Command Prompt):")
        ui.line(f"      ren \"{old_dir}\" \"{old_dir.name}_<date>_bu\"")
        ui.line(f"      ren \"{ROOT}\" \"{old_dir.name}\"")
        ui.line()
        ui.line("    Windows (PowerShell / Windows Terminal):")
        ui.line(f"      Rename-Item \"{old_dir}\" \"{old_dir.name}_<date>_bu\"")
        ui.line(f"      Rename-Item \"{ROOT}\" \"{old_dir.name}\"")
        ui.line()
    else:
        info_lines = [
            "",
            "  Your OLD Alcove directory is still in place:",
            f"      {old_dir}",
            "",
            "  What would you like to do with it?",
            ""]
        option_lines = [
            "   1) Save it as a dated backup, and hand its name and",
            "      location to the new install:",
            "",
            f"        old folder is renamed to: {old_dir.name}_<date>_bu",
            f"        new folder is renamed to: {old_dir.name}",
            "",
            "      (Your start scripts, shortcuts, and paths keep",
            "       working without any changes.)",
            "",
            "   2) Leave the old directory exactly where it is:",
            f"        old install: {old_dir}",
            f"        new install: {ROOT}",
            ""]
        compact_lines = [
            f"1) SWAP: old becomes {old_dir.name}_<date>_bu and the new "
            f"install takes the name {old_dir.name}. Your start scripts "
            "and paths keep working.",
            "2) KEEP: nothing is renamed; old and new stay side by side."]
        disposition = ui.choose_disposition(info_lines, option_lines, compact_lines)
        ui.note(f"Answer: old directory disposition = {disposition}")

        if disposition == "1":
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_name = f"{old_dir.name}_{stamp}_bu"
            backup_dir = old_dir.parent / backup_name
            n = 2
            while backup_dir.exists():
                backup_dir = old_dir.parent / f"{old_dir.name}_{stamp}_{n}_bu"
                n += 1
            ui.line()
            ui.line(f"   Saving old install as:  {backup_dir.name}")
            ui.line(f"   Moving new install to:  {old_dir}")
            ui.line()
            try:
                os.rename(old_dir, backup_dir)
            except OSError as e:
                outcome = "failed"
                ui.line("   ⚠  Could not rename automatically:")
                ui.line(f"        {e}")
                ui.line()
                ui.line("      This usually means a program or terminal is")
                ui.line("      still running from inside that folder.")
                ui.line("      Nothing was changed.")
                ui.line()
                ui.line("      Close any terminals using these folders,")
                ui.line("      then run these commands yourself:")
                ui.line()
                ui.line(f"        mv \"{old_dir}\" \"{backup_dir}\"")
                ui.line(f"        mv \"{ROOT}\" \"{old_dir}\"")
                ui.line()
            else:
                try:
                    os.rename(ROOT, old_dir)
                except OSError as e:
                    outcome = "old_saved"
                    ui.line("   ⚠  Old install was saved, but the new install")
                    ui.line("      could not take over its name:")
                    ui.line(f"        {e}")
                    ui.line()
                    ui.line("      This usually means a program or terminal")
                    ui.line("      is still running from inside the NEW")
                    ui.line("      folder. Start Alcove from its current")
                    ui.line("      location for now, and rename it by hand")
                    ui.line("      later:")
                    ui.line()
                    ui.line(f"        mv \"{ROOT}\" \"{old_dir}\"")
                    ui.line()
                else:
                    outcome = "renamed"
                    ui.line("   ✅ Done — the new install now lives at your")
                    ui.line("      old folder's name and location.")
                    ui.line()
                    ui.line("      Note: if you reached this upgrade from the")
                    ui.line("      admin wizard, exit it (option 0) — the")
                    ui.line("      wizard's own folder was renamed too.")
                    ui.line()
    ui.note(f"Outcome: {outcome}")

    # ── 8. Next steps ──
    ui.line()
    ui.line("  Next steps - CD to your new alcove folder and then:")
    ui.line()
    ui.line("  1. Review config.py — especially any NEW settings listed above.")
    ui.line("     If you will be running this Alcove on a server (or via")
    ui.line("     automated startup scripts) please change:")
    ui.line("         CHECK_FOR_UPDATES_AT_STARTUP = false ")
    ui.line()
    if deps_rc != 0:
        ui.line("  ⚠  Some Python dependencies could not be installed (see above).")
        ui.line(f"     Re-run the installer once the issue is resolved:")
        ui.line(f"       {PY_CMD} install_deps.py")
        ui.line()

    run_path = old_dir if outcome == "renamed" else ROOT
    ui.line("  2. Start Alcove from its new home (full path):")
    ui.line()
    if os.name == "nt":
        ui.line("     Windows (Command Prompt):")
        ui.line(f"       cd /d \"{run_path}\"")
        ui.line(f"         START.BAT")
        ui.line()
        ui.line("     Windows (PowerShell / Windows Terminal):")
        ui.line(f"       cd \"{run_path}\"")
        ui.line(f"         .\\START.BAT")
        ui.line()
    else:
        ui.line(f"       cd \"{run_path}\"")
        ui.line(f"         sh start.command")
        ui.line()
    ui.line("     Watch for any errors or failures during startup.")
    ui.line()
    ui.line("  3. If everything looks good, this is now your Alcove")
    ui.line("     directory.")
    if outcome == "renamed":
        ui.line(f"    Your previous install is saved as: {backup_name}")
        ui.line("     Keep it around for 30 days as a safety net, then delete it.")
    elif outcome == "old_saved":
        ui.line(f"    Your previous install is saved as: {backup_name}")
        ui.line("     Rename the new directory by hand when convenient")
        ui.line("     (see the commands printed above).")
    elif outcome == "failed":
        ui.line("     Perform the two renames by hand when convenient")
        ui.line("     (see the commands printed above), then this is")
        ui.line("     your Alcove directory.")
    else:
        ui.line(f"    Keep your old directory ({old_dir.name}/) around for")
        ui.line("     30 days as a safety net, then delete it.")
    ui.line()
    ui.line(f"  Config backup: {backup_path.name}")
    ui.line()

    # What stays in the terminal scrollback once the full-screen UI closes.
    clean = outcome in ("renamed", "left") and deps_rc == 0
    summary = ["", "Upgrade complete." if clean else "Upgrade complete, with warnings (see the log).",
               "", f"New Alcove folder:  {run_path}", ""]
    if os.name == "nt":
        summary += [f"cd /d \"{run_path}\"", "START.BAT"]
    else:
        summary += [f"cd \"{run_path}\"", "sh start.command"]
    summary += ["", f"Config backup: {backup_path.name}"]
    if _LOG_PATH is not None:
        summary.append(f"Log file: {_LOG_PATH}")
    summary.append("")
    ui.set_summary(summary)
    ui.end_page("Upgrade complete", "ok" if clean else "warn",
                pause="Press return/enter when ready to continue... ")

    return 0


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Migrate personal files and settings from a previous "
                    "Alcove installation into this new one.")
    parser.add_argument(
        "old_home", nargs="?", default=None,
        help="path to the PREVIOUS Alcove directory to upgrade from "
             "(skips the interactive path prompt when supplied)")
    parser.add_argument(
        "--skip-shutdown-confirm", action="store_true",
        help="skip the 'did you shut down the existing Alcove process?' "
             "confirmation (used when launched by alcove.py's updater, "
             "which stops the previous instance before upgrading)")
    parser.add_argument(
        "--skip-deps", action="store_true",
        help="skip the dependency install step (used when launched by "
             "alcove.py's updater, which already ran install_deps.py "
             "before handing control to this script)")
    parser.add_argument(
        "--plain", action="store_true",
        help="use the plain text prompts instead of the full-screen "
             "arrow-key interface")
    return parser.parse_args(argv)


def main():
    args = _parse_args()
    ui = _make_ui(force_plain=args.plain)
    try:
        try:
            ui.open()
        except Exception:
            ui = PlainUI()
        try:
            rc = _run_upgrade(ui, args.old_home,
                              skip_shutdown_confirm=args.skip_shutdown_confirm,
                              skip_deps=args.skip_deps)
        finally:
            ui.close()                     # always hand the real terminal back
    except (KeyboardInterrupt, EOFError):
        print()
        print("Cancelled by user.")
        print()
        return 130
    except Exception:
        traceback.print_exc()              # stderr is tee'd into the log
        print()
        print("❌ The upgrade stopped because of an unexpected error (see above).")
        if _LOG_PATH is not None:
            print(f"   Full details are in the log file: {_LOG_PATH}")
        print()
        return 1
    ui.farewell()
    return rc


if __name__ == "__main__":
    sys.exit(main())
