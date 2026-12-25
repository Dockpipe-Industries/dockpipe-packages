#!/usr/bin/env bash
set -euo pipefail
dockpipe_bin="${DOCKPIPE_BIN:?Select the locked Dockpipe CLI}"
source_dir="$("$dockpipe_bin" scope source packages/pipebrowser)"
: "${PIPEBROWSER_FLATPAK_OUTPUT:?An isolated output directory is required}"
python3 -B "$source_dir/release/build-flatpak-browser-sdk.py" --output "$PIPEBROWSER_FLATPAK_OUTPUT"
