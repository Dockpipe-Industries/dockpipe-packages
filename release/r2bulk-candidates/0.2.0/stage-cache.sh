#!/usr/bin/env bash
# Populate a fresh hosted cache from the staging tag before offline installation.
set -euo pipefail
umask 077
test "${DOCKPIPE_RELEASE_CHANNEL:?}" = staging
cache=${1:?}
lock=release/r2bulk-candidates/0.2.0/linux-x64.lock.json
base=https://github.com/Dockpipe-Industries/dockpipe-packages/releases/download/dockpipe.cloudflare.r2bulk-v0.2.0-linux-x64-staging
manifest=$(jq -er '.manifest_sha256 | select(test("^[0-9a-f]{64}$"))' "$lock")
archive=$(jq -er '.archive_sha256 | select(test("^[0-9a-f]{64}$"))' "$lock")
mkdir "$cache"
mkdir "$cache/$manifest"

fetch() {
  local name=$1 digest=$2 limit=$3
  local file="$cache/$manifest/$name"
  curl -qfsSL --proto '=https' --proto-redir '=https' --max-redirs 3 --max-time 120 \
    --max-filesize "$limit" "$base/$name" -o "$file"
  test "$(sha256sum < "$file" | cut -d' ' -f1)" = "$digest"
}

fetch packages-store-manifest.json "$manifest" 1048576
fetch dockpipe-workflow-dockpipe.cloudflare.r2bulk-0.2.0.tar.gz "$archive" 67108864
