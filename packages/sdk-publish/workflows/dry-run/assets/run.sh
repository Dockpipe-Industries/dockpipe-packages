#!/usr/bin/env bash
set -euo pipefail

assets="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source_root="$("${DOCKPIPE_BIN:?Select the locked Dockpipe CLI}" scope source)"

run_root="$(mktemp -d "$PWD/sdk-dry-run.XXXXXXXX")"
exec python3 -E -s -B "$assets/dry_run.py" \
  --root "$source_root" \
  --manifest "${SDK_RELEASE_MANIFEST:-sdk-release.json}" \
  --output "$run_root/release"
