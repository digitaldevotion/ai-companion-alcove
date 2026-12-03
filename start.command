#!/bin/sh
cd "$(dirname "$0")"
echo "hostname:"
/usr/libexec/PlistBuddy -c "Print :System:Network:HostNames:LocalHostName" /Library/Preferences/SystemConfiguration/preferences.plist

# ── Stop any previous Alcove instance FIRST ─────────────────────────
# Runs BEFORE the version-check prompt so nothing from a previous run
# (bot, boot vector init, etc.) keeps working in the background while
# the user sits at the y/n prompt. alcove.pid preserves the parent PID
# across !restart re-execs (see modules/commands.py).
#
# NOTE: the vector init runs as a SUBPROCESS (see vectors.py
# _run_init_in_subprocess) whose "-c" command line matches NEITHER
# "modules.main" NOR "modules/alcove.py" — killing the bot PID alone
# leaves it running (orphaned, still writing to the old log that a
# previous run's `tail -f` is streaming into this terminal). Kill it
# explicitly by its script marker.
PIDFILE="alcove.pid"
pkill -f "_init_vector_store_inner" 2>/dev/null
if [ -f "$PIDFILE" ]; then
    OLD_PID=$(cat "$PIDFILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        kill "$OLD_PID" 2>/dev/null
        echo "Killed previous Alcove process (PID $OLD_PID)"
        sleep 1
    else
        echo "Stale PID file found (PID $OLD_PID not running) — cleaning up"
    fi
    rm -f "$PIDFILE"
else
    pkill -f "modules.main" 2>/dev/null; pkill -f "modules/alcove.py" 2>/dev/null
    sleep 1
fi

# ── Phase 1: version check in the FOREGROUND ─────────────────────
# Runs interactively so the upgrade y/n prompt (and the upgrade
# assistant it hands off to) have a working stdin. Exit codes:
#   0  = no update (or declined) — continue to launch below
#   42 = upgrade assistant ran — do NOT relaunch from this old dir
#   1 = aborted — do not launch
python3 -u modules/alcove.py --check-updates
RC=$?
if [ $RC -eq 42 ]; then
    echo ""
    echo "Upgrade complete. Restart Alcove from the new directory when ready."
    echo "(This old directory was NOT relaunched.)"
    exit 42
fi
if [ $RC -ne 0 ]; then
    echo ""
    echo "Alcove did not start (exit code $RC)."
    exit $RC
fi

# ── Phase 2: launch in the BACKGROUND ──────────────────────────────
# Only reached after the version check passed with "no upgrade". No
# stdin needed in this phase — the version check already ran above.
# The log lives in the project's logs/ directory (created below) so
# the daily purge task (modules/purge.py, LOG_RETENTION_DAYS) can
# sweep it by age like every other log in there.
mkdir -p logs
STAMP=$(date +%Y%m%d_%H%M%S)
# The shell passes its PID into the filename, then exec keeps that PID.
nohup sh -c 'exec python3 -u modules/alcove.py --launch --log-file "logs/alcove_$$_$1.log"' sh "$STAMP" </dev/null >/dev/null 2>&1 &
PID=$!
LOGFILE="logs/alcove_${PID}_${STAMP}.log"
touch "$LOGFILE" || exit 1
echo "$PID" > "$PIDFILE"
echo "Alcove started (PID $PID, log: $LOGFILE)"
tail -f "$LOGFILE" &
