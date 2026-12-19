#!/usr/bin/env bash
# GitHub runner setup. The installer owns archive, SDK, tool and source validation.
set -euo pipefail
umask 077
export LC_ALL=C
test "$(uname -sm)" = "Linux x86_64"
role=${1:-catalog}
case "$role" in
  catalog|runtime|store) ;;
  *) exit 2 ;;
esac
root=$(pwd -P)
: "${GITHUB_ENV:?select a private environment output file}"
case "$root${RUNNER_TEMP:-}${DOCKPIPE_INSTALL_CACHE:-}" in
  *$'\n'*|*$'\r'*) exit 2 ;;
esac
package=packages/cloud/storage/resolvers/r2/dockpipe.cloudflare.r2bulk
version=0.2.1
case "${DOCKPIPE_RELEASE_CHANNEL:?release channel required}" in
  staging) tag_suffix=-staging ;;
  stable|production) tag_suffix= ;;
  *) exit 2 ;;
esac
base="https://github.com/Dockpipe-Industries/dockpipe-packages/releases/download/dockpipe.cloudflare.r2bulk-v$version-linux-x64$tag_suffix"
pins="$root/release/r2bulk-candidates/$version/linux-x64.inputs.json"
lock="$root/release/r2bulk-candidates/$version/linux-x64.lock.json"
work=$(mktemp -d "${RUNNER_TEMP:-/tmp}/bulk.XXXXXXXX")
pin() {
  jq -er --arg key "$1" 'select(.schema == 1 and .target == "linux-x64" and .version == "0.2.1")
    | .[$key] | select(test("^[0-9a-f]{64}$"))' "$pins"
}

verify() {
  if [[ ! -f $1 || -L $1 || "$(sha256sum < "$1" | cut -d' ' -f1)" != "$2" ]]; then
    echo "Unverified native input $1" >&2
    exit 1
  fi
}

fetch() {
  local name=$1 expected=$2
  if [[ -n ${R2_BULK_INPUTS_DIR:-} ]]; then
    verify "$R2_BULK_INPUTS_DIR/$name" "$expected"
    cp "$R2_BULK_INPUTS_DIR/$name" "$work/$name"
  else
    curl -qfsSL --proto '=https' --proto-redir '=https' --max-redirs 3 --max-time 120 \
      --max-filesize 16777216 "$base/$name" -o "$work/$name"
  fi
  verify "$work/$name" "$expected"
  chmod 700 "$work/$name"
}

lock_sha=$(pin lock_sha256)
verify "$lock" "$lock_sha"
sdk=$(pin sdk_sha256)
installer=$(pin installer_sha256)
fetch r2bulk-installer "$installer"
# Keep the signature beside the installer for the independent offline workflow check.
for asset in SHA256SUMS SHA256SUMS.sig; do
  if [[ -n ${R2_BULK_INPUTS_DIR:-} ]]; then
    file="$R2_BULK_INPUTS_DIR/$asset"
    test -f "$file"
    test ! -L "$file"
    head -c 16385 "$file" > "$work/$asset"
  else
    curl -qfsSL --proto '=https' --proto-redir '=https' --max-redirs 3 --max-time 120 \
      --max-filesize 16384 "$base/$asset" -o "$work/$asset"
  fi
done
mode=online
cache="$work/cache"
if [[ -n ${R2_BULK_INPUTS_DIR:-} ]]; then
  mode=offline
  cache=${DOCKPIPE_INSTALL_CACHE:?offline cache required}
fi

export PIPELANG_APPLICATION_STEPS=33554432
verify_bootstrap() {
  bash "$root/release/r2bulk-candidates/0.2.1/verify.sh" "$work/r2bulk-installer" "$lock" "$@"
  if [[ $mode == online && $tag_suffix == -staging ]]; then
    bash "$root/release/r2bulk-candidates/0.2.1/stage-cache.sh" "$cache"
    mode=offline
  fi
}

if [[ $role != catalog ]]; then
  verify_bootstrap
  "$work/r2bulk-installer" "$root" "$cache" "$mode" "$role" "$sdk" \
    "$work/verified.env" "$lock" "$lock_sha"
  {
    printf 'DOCKPIPE_INSTALLER_BIN=%s\nDOCKPIPE_INSTALLER_SHA256=%s\n' "$work/r2bulk-installer" "$installer"
    printf 'DOCKPIPE_INSTALL_LOCK=%s\nDOCKPIPE_INSTALL_LOCK_SHA256=%s\n' "$lock" "$lock_sha"
    printf 'DOCKPIPE_INSTALL_MODE=offline\nDOCKPIPE_INSTALL_CACHE=%s\n' "$cache"
    printf 'PIPELANG_SDK_MANIFEST_SHA256=%s\n' "$sdk"
  } >> "$GITHUB_ENV"
  exit 0
fi

suite=$(pin suite_sha256)
(
  cd "$package"
  sha256sum tests/native/src/*.pipe assets/uploader/src/*.pipe assets/uploader/compiler-budget.json
) > "$work/sources.sha256"
verify "$work/sources.sha256" "$(pin sources_sha256)"
fetch r2bulk-tests "$suite"
verify_bootstrap "$work/r2bulk-tests"
mkdir "$work/project"
cp dockpipe.config.json "$work/project/"
source_dir=workflows/package/package-store-publish/assets/publisher/src
mkdir -p "$work/project/$source_dir"
cp "$source_dir/Publisher.pipe" "$work/project/$source_dir/"
"$work/r2bulk-installer" "$work/project" "$cache" "$mode" store "$sdk" "$work/store.env" "$lock" "$lock_sha"
installed="$work/project/.toolchains/r2bulk/packages/workflows/dockpipe.cloudflare.r2bulk"
tools="$installed/tools.lock.json"
verify "$tools" "$(jq -er .tools_lock_sha256 "$lock")"
bulk=$(jq -er .bulk_sha256 "$tools")
data=$(jq -er .data_sha256 "$tools")
runtime=$(jq -er .runtime_sha256 "$tools")
store=$(jq -er .store_sha256 "$tools")
verify "$installed/bin/runtime" "$runtime"
verify "$installed/bin/store" "$store"
verify "$installed/bin/bulk" "$bulk"
verify "$installed/bin/pipelang-data" "$data"
export R2_BULK_SHA256="$bulk" PIPELANG_DATA_SHA256="$data" PIPELANG_SDK_MANIFEST_SHA256="$sdk"
bash "$installed/tests/run.sh"

{
  printf 'RUNTIME_PUBLISHER_SHA256=%s\nSTORE_PUBLISHER_SHA256=%s\n' "$runtime" "$store"
  printf 'R2_BULK_INSTALLED_ROOT=%s\n' "$installed"
  printf 'R2_BULK_TEST_BIN=%s\nR2_BULK_TEST_SHA256=%s\n' "$work/r2bulk-tests" "$suite"
  printf 'R2_BULK_SHA256=%s\nPIPELANG_DATA_SHA256=%s\n' "$bulk" "$data"
  printf 'PIPELANG_SDK_MANIFEST_SHA256=%s\n' "$sdk"
} >> "${GITHUB_ENV:?}"
