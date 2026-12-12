#!/usr/bin/env bash
set -euo pipefail
# This launcher is archived independently, before resolver assets are available.
scope=("$DOCKPIPE_BIN" scope resolver dockpipe.agents assets-dir --workdir "$DOCKPIPE_WORKDIR")
assets=$(python3 -IB - "$DOCKPIPE_WORKDIR" "${scope[@]}" <<'PYTHON'
import os
import signal
import sys


def lock_timeout(signum, frame):
    raise SystemExit("Timed out waiting for Agents resolver extraction.")


workspace, *scope = sys.argv[1:]
if os.name == "posix":
    import fcntl

    descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    signal.signal(signal.SIGALRM, lock_timeout)
    signal.alarm(15)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    signal.alarm(0)
    # Scope owns the lock through exec and releases it on exit.
    os.set_inheritable(descriptor, True)
os.execv(scope[0], scope)
PYTHON
)
exec python3 -B "$assets/desktop.py" attention
