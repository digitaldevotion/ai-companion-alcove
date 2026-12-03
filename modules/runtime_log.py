"""Write redirected process output without keeping the log file open."""

import os
from pathlib import Path
import subprocess
import sys


def start_log_writer(path):
    # Check the destination before redirecting any output. The writer opens
    # it again for each append so Drive can pick up changes during a run.
    with open(path, "ab"):
        pass
    return subprocess.Popen(
        [sys.executable, "-u", str(Path(__file__).resolve()), str(path)],
        stdin=subprocess.PIPE,
    )


def write_log(path):
    log_failed = False
    while chunk := sys.stdin.buffer.read1(64 * 1024):
        # read1 delivers whatever is currently available, including partial
        # lines. It doesn't wait for a newline, a full buffer, or process exit.
        try:
            with open(path, "ab") as log:
                log.write(chunk)
                log.flush()
                os.fsync(log.fileno())
            log_failed = False
        except OSError as error:
            if sys.stderr is None:
                continue
            if not log_failed:
                print(f"Could not write runtime log {path}: {error}", file=sys.stderr)
                log_failed = True
            # Keep draining the pipe and preserve output on the original
            # stderr if the log destination becomes temporarily unavailable.
            sys.stderr.buffer.write(chunk)
            sys.stderr.buffer.flush()


if __name__ == "__main__":
    write_log(sys.argv[1])
