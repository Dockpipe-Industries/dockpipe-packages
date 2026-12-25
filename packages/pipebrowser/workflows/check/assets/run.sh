#!/usr/bin/env bash
set -euo pipefail
: "${DOCKPIPE_BIN:?Select the locked Dockpipe CLI}"
for config in packages/pipebrowser/workflows/*/config.yml; do
    "$DOCKPIPE_BIN" workflow validate "$config"
done
