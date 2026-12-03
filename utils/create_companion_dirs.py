#!/usr/bin/env python3
# ============================================
# Alcove — Create Companion Dirs Tool
# Helper script to bootstrap a new companion folder structure automatically.
#
# Full-screen, arrow-key driven interface (same look and feel as the upgrade
# assistant and input agent manager); plain text prompts when there is no
# interactive terminal. At the end it offers to enable Alcove Aware (input
# agents) for the new companion by handing over to
# input_agents.py --companion <name>.
# ============================================

import os
import re
import sys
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


def ask(prompt, default=None):
    if default:
        parsed_prompt = f"{prompt} [{default}]: "
    else:
        parsed_prompt = f"{prompt}: "
    answer = input(parsed_prompt).strip()
    return answer if answer else default


def normalize_name(name):
    """Normalize a companion name into a safe directory name."""
    return re.sub(r'[^a-zA-Z0-9_\-]+', '', name).strip().lower()


def create_companion_dirs(root, normalized_name, starter_prompt=True, quiet=False):
    """Create the folder structure for a companion.

    Args:
        root: Alcove root directory (Path). Must contain (or will contain)
              companion_datafiles/, databases/ and input/.
        normalized_name: Safe, lowercase directory name for the companion.
        starter_prompt: Also write a generic starter 1_system_prompt/prompt.txt.
        quiet: Suppress informational output (still raises on errors).

    Returns:
        Path to the companion's directory inside companion_datafiles/.

    Raises:
        ValueError: On invalid/reserved/duplicate names.
        FileNotFoundError: If companion_datafiles cannot be located.
    """
    def say(msg):
        if not quiet:
            print(msg)

    root = Path(root)
    companion_datafiles_dir = root / "companion_datafiles"
    databases_dir = root / "databases"
    input_dir = root / "input"

    if not companion_datafiles_dir.is_dir():
        raise FileNotFoundError(
            f"'companion_datafiles' directory not found at: {companion_datafiles_dir}"
        )

    if not normalized_name:
        raise ValueError("Invalid companion name. Must contain alphanumeric characters.")

    if normalized_name.lower() == "default":
        raise ValueError("'default' is reserved for the primary fallback companion.")

    target_dir = companion_datafiles_dir / normalized_name

    if target_dir.is_dir():
        raise ValueError(
            f"A companion named '{normalized_name}' already exists at: {target_dir}"
        )

    say(f"Creating workspace for companion: **{normalized_name}**")
    say("-" * 56)

    # Subfolders to create
    subdirs = [
        "1_system_prompt",
        "2_secondary_instructions",
        "3_context_history",
        "4_context_reference",
        "5_search_reference",
        "6_reference_images",
    ]

    for sub in subdirs:
        (target_dir / sub).mkdir(parents=True, exist_ok=True)
        say(f"  ➕ Created: {normalized_name}/{sub}/")

    # Also ensure the companion's lowercase directories exist in databases/
    # and input/, plus a default directory for the default companion
    # (idempotent — only created if missing).
    for base_dir, label in ((databases_dir, "databases"), (input_dir, "input")):
        base_dir.mkdir(parents=True, exist_ok=True)
        for comp_name in (normalized_name, "default"):
            comp_path = base_dir / comp_name
            if comp_path.is_dir():
                say(f"  ✔️ Exists: {label}/{comp_name}/")
            else:
                comp_path.mkdir(parents=True, exist_ok=True)
                say(f"  ➕ Created: {label}/{comp_name}/")

    return target_dir


SUBDIR_LABELS = (
    "1_system_prompt", "2_secondary_instructions", "3_context_history",
    "4_context_reference", "5_search_reference", "6_reference_images",
)

NEXT_STEPS = [
    "1. Paste or write your custom data files inside those directories.",
    "2. Start or restart Alcove.",
    "3. In Discord, switch a channel to this companion on-demand by calling:",
]


def _root():
    here = Path(__file__).parent.resolve()
    return here.parent if here.name == "utils" else here


def _noop(*_args):
    pass


def _make_fullscreen():
    """(wizard, upgrade_ui, FullScreenUI) when the terminal supports it."""
    try:
        import wizard as W
        needed = ("Sound", "Keyboard", "layout", "LOGO", "interactive")
        if all(hasattr(W, n) for n in needed) and W.interactive():
            import upgrade_ui as U
            U.set_branding("Add Companion Directory", "Alcove Add Companion Directories")
            return W, U, U.FullScreenUI(_noop, _noop)
    except Exception:
        pass
    return None


def _check_name(root, text):
    """Validation for the name prompt -> (state, [messages])."""
    if not text.strip():
        return "empty", []
    n = normalize_name(text)
    if not n:
        return "bad", ["The name needs at least one letter or number."]
    if n == "default":
        return "bad", ["'default' is reserved for the primary fallback companion."]
    if (root / "companion_datafiles" / n).is_dir():
        return "bad", [f"A companion named '{n}' already exists."]
    return "ok", [f"Folder name: {n}"]


def _run_fullscreen(W, U, ui, root):
    import input_agents as IA
    _w, inner = W.layout()

    head = [""] + U.fmt(
        ["This utility sets up the folder structure to add a new AI companion. "
         "You can then drop their personality, prompt and reference files "
         "into those folders.",
         "",
         "You only need it for an additional companion beyond the first "
         "(default) one."], inner, ()) + [""]
    text = U.input_page(
        "Add new companion dirs", head, "Name of your new companion", "",
        lambda t: _check_name(root, t),
        footer="Enter: create  ·  Esc: quit",
        hint="Type a name, e.g. Sherlock or Alice.", complete=False)
    if text is None:
        return 0
    name = normalize_name(text)

    try:
        target_dir = create_companion_dirs(root, name, quiet=True)
    except (ValueError, FileNotFoundError, OSError) as exc:
        U.scroll_page("Could not create the companion", ["❌ " + str(exc)], "error", "Exit")
        return 1

    aware_line = None
    if IA._list_dirs(str(root / "input_repo")):
        wanted = IA._fs_confirm(
            U, W, "Enable Alcove Aware?",
            IA.ALCOVE_AWARE_BLURB,
            f"Enable Alcove Aware features for {name}? (Y/N)",
            "Yes, let me choose input agents", "No, skip for now",
            default_no=False)
        if wanted:
            with ui.suspended("Alcove Aware input agents", prompt=False):
                IA.run_installer(name)
            got = IA.installed_agents(name)
            aware_line = ("✅ Alcove Aware agents installed: " + ", ".join(got)) if got \
                else "⬜ No Alcove Aware agents were installed."
        else:
            aware_line = ("Alcove Aware skipped. Add input agents any time from the admin "
                          "wizard (Add/Remove Alcove Aware Input Agents).")

    report = [f"✅ Companion '{name}' is ready!", "", "Folders created in:", f"   {target_dir}"]
    report += ["   ➕ " + sub + "/" for sub in SUBDIR_LABELS]
    report += ["", f"Also ensured: databases/{name}/ and input/{name}/", ""]
    if aware_line:
        report += [aware_line, ""]
    report += ["Next steps:"] + ["  " + t for t in NEXT_STEPS]
    report += [f"       !switchCompanion {name}"]
    U.scroll_page("Companion created", report, "ok", "Done")
    return 0


def _run_plain(root):
    print()
    print("=" * 56)
    print("  Alcove — New Companion Bootstrapper")
    print("=" * 56)
    print()
    print("This utility will automatically set up the folder structure")
    print("for a new AI Companion. You can then drop their customized")
    print("personality, prompt, and reference files into these folders.")
    print()
    print("NOTE: You only need to use this utility if you are creating")
    print("an additional companion beyond the first (default) one.")
    print()

    # Ask for companion name
    name = ask("Enter the name of your new companion (e.g., Sherlock, Alice)")
    if not name:
        print("❌ Error: No companion name provided. Exiting.")
        return 1

    normalized_name = normalize_name(name)

    try:
        target_dir = create_companion_dirs(root, normalized_name)
    except (ValueError, FileNotFoundError) as exc:
        print(f"❌ Error: {exc}")
        return 1

    # Offer Alcove Aware (input agents) for the new companion.
    import input_agents as IA
    if IA._list_dirs(str(root / "input_repo")) and sys.stdin.isatty():
        print()
        for line in IA.ALCOVE_AWARE_BLURB:
            print(line)
        print()
        answer = ask(f"Enable Alcove Aware features for {normalized_name}? (y/N)")
        if answer and answer.lower() in ("y", "yes"):
            IA.run_installer(normalized_name, plain=True)

    print()
    print("=" * 56)
    print("🎉 Success! Companion files is ready!")
    print("=" * 56)
    print()
    print(f"Your companion folders have been created at:")
    print(f"📂 {target_dir}")
    print()
    print("Next steps:")
    print(f"  1. Paste or write your custom data files inside those directories.")
    print(f"  2. Start or restart Alcove.")
    print(f"  3. In Discord, switch this channel's companion on-demand by calling:")
    print(f"     !switchCompanion {normalized_name}")
    print()
    return 0


def main(argv=None):
    root = _root()
    try:
        if "--plain" not in (argv if argv is not None else sys.argv[1:]):
            fs = _make_fullscreen()
        else:
            fs = None
        if fs is not None:
            W, U, ui = fs
            try:
                ui.open()
            except Exception:
                fs = None
        if fs is not None:
            try:
                return _run_fullscreen(W, U, ui, root)
            finally:
                ui.close()                 # always hand the real terminal back
        return _run_plain(root)
    except (KeyboardInterrupt, EOFError):
        print()
        print("Cancelled by user.")
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
