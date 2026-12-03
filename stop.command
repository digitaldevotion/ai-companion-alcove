#!/bin/sh
# ── Stop a running Alcove instance (this install) ──────────────────
# Kills the bot process tree found via alcove.pid (validated) or by
# command-line match, including the vector-store init subprocess and
# any input watchdogs it spawned. See modules/shutdown.py.
cd "$(dirname "$0")"
python3 -u modules/shutdown.py
