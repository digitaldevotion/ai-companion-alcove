# ============================================
# Alcove — prompt_sections.py
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt
# file for more information.
# ============================================
#
# Single source of truth for prompt section markers.
#
# Standard (one grammar for all prompt-level structure):
#   * Every section boundary — system block or ephemeral user-turn
#     injection — is a dash fence: --- BEGIN NAME --- / --- END NAME ---.
#     Fence lines are markdown-inert (a line containing text can never
#     parse as a horizontal rule, setext underline, or bullet), so
#     verbatim file content with its own markdown headers can never blur
#     into or escape the prompt's structure. File content inside a fence
#     stays byte-verbatim — its own ## headers become content, not
#     structure.
#   * Markdown headers are legal only INSIDE file content (semantic to
#     that file) and in authored scaffolding prose — never as a
#     prompt-level section boundary.
#   * Per-item labels inside a block use [Label] brackets, matching the
#     [source_file] convention used by vector search results.
#   * Block names are ALL CAPS nouns, repeated in the END marker so the
#     pair is self-validating and greppable.
#   * Dash fences can never be mistaken for the XML-style tool-call tags
#     (<react>, <readSkill>, ...) the model is told to emit, so section
#     structure and the tool namespace stay orthogonal.
#
# Centralizing the markers here prevents drift: search.py and vectors.py
# each hardcoded their own copy of the search wrapper, and the vector path
# double-wrapped as a result.


def begin(name):
    """Opening fence for a prompt section, e.g. --- BEGIN TOOL DEFINITIONS ---."""
    return f"--- BEGIN {name} ---"


def end(name):
    """Closing fence for a prompt section; repeats the name for self-validation."""
    return f"--- END {name} ---"


def item(label):
    """Per-item label inside a section block, e.g. [Tool 1]."""
    return f"[{label}]"


def wrap(name, body):
    """Wrap body in a BEGIN/END fence, normalizing trailing newlines."""
    return begin(name) + "\n" + body.rstrip("\n") + "\n" + end(name)


# Hedge line for injected search context: signals the content is
# best-effort reference material, not directives.
SEARCH_HEDGE = (
    "The following search results may or may not provide additional "
    "useful context. Use where needed/appropriate."
)


def wrap_search_context(raw_results):
    """Fence raw search results with the standard hedge line.

    This is the ONLY place the SEARCH CONTEXT block is assembled — both
    the semantic (search.py) and vector (vectors.py) paths feed raw,
    unwrapped results through here exactly once.
    """
    return wrap("SEARCH CONTEXT", f"{SEARCH_HEDGE}\n\n{raw_results}")
