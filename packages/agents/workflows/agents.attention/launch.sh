#!/usr/bin/env bash
set -euo pipefail
assets=$("$DOCKPIPE_BIN" scope resolver dockpipe.agents assets-dir --workdir "$DOCKPIPE_WORKDIR")
exec python3 -B "$assets/desktop.py" attention
