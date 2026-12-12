#!/usr/bin/env bash
set -euo pipefail
# Serialize cold extraction of the shared resolver on Linux.
scope=("$DOCKPIPE_BIN" scope resolver dockpipe.agents assets-dir --workdir "$DOCKPIPE_WORKDIR")
if [[ $OSTYPE == linux* ]] && command -v flock >/dev/null; then
    assets=$(flock --timeout 15 "$DOCKPIPE_WORKDIR" "${scope[@]}")
else
    assets=$("${scope[@]}")
fi
exec python3 -B "$assets/desktop.py" attention
