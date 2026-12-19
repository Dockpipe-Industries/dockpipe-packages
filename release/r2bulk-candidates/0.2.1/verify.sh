#!/usr/bin/env bash
# Bootstrap boundary shared by the two standalone consumers. Never run a download to authenticate itself.
set -euo pipefail
umask 077
export LC_ALL=C
root=$(pwd -P)
pins="$root/release/r2bulk-candidates/0.2.1"
case "${DOCKPIPE_RELEASE_CHANNEL:?release channel required}" in
  staging) public="$pins/staging-public.pem" ;;
  stable|production) public="$pins/production-public.pem" ;;
  *) echo "Unsupported release channel" >&2; exit 2 ;;
esac
installer=${1:?installer required}
lock=${2:?release lock required}
suite=${3:-}
suffix=
openssl=/usr/bin/openssl
case "$(uname -sm)" in
  "Linux x86_64") target=linux-x64 ;;
  "Darwin arm64") target=macos-arm64 ;;
  MINGW*" x86_64"|MSYS*" x86_64")
    target=windows-x64
    suffix=.exe
    openssl='/c/Program Files/Git/ucrt64/bin/openssl.exe'
    ;;
  *) exit 2 ;;
esac

digest() {
  test -f "$1" && test ! -L "$1" || return 1
  local hash
  if command -v sha256sum >/dev/null; then
    hash=$(sha256sum < "$1") || return 1
  else
    hash=$(shasum -a 256 < "$1") || return 1
  fi
  printf '%s' "${hash%% *}"
}

directory=$(dirname "$installer")
work=$(mktemp -d)
trap 'rm -f -- "$work/SHA256SUMS" "$work/signature"; rmdir "$work"' EXIT
bounded_copy() {
  test -f "$1" && test ! -L "$1" || exit 1
  head -c 16385 "$1" > "$2"
  test -s "$2"
  test "$(wc -c < "$2")" -le 16384
}
bounded_copy "$directory/SHA256SUMS" "$work/SHA256SUMS"
bounded_copy "$directory/SHA256SUMS.sig" "$work/signature"
if [[ ! -f $public || -L $public ]]; then
  echo "Missing reviewed r2bulk key $public" >&2
  exit 1
fi
# The two trust roots must remain distinct even during rotation.
key_identity() {
  test -f "$1" && test ! -L "$1" || return 1
  "$openssl" pkey -pubin -in "$1" -outform DER | "$openssl" dgst -sha256
}
staging=$(key_identity "$pins/staging-public.pem")
production=$(key_identity "$pins/production-public.pem")
if [[ $staging == "$production" ]]; then
  echo "Duplicate r2bulk signing keys" >&2
  exit 1
fi
# Require one complete short-form P-256 DER signature. Reject trailing bytes on every host.
read -r tag length < <(od -An -tu1 -N2 "$work/signature")
test "$tag" = 48
test "$length" -le 70
test "$(wc -c < "$work/signature")" -eq "$((length + 2))"
"$openssl" dgst -sha256 -verify "$public" -signature "$work/signature" "$work/SHA256SUMS" >/dev/null

# Consume only literal basenames in the producer's order. No path from the download is opened.
names=(dockpipe-workflow-dockpipe.cloudflare.r2bulk-0.2.1.tar.gz
  "$target.inputs.json" "$target.lock.json" packages-store-manifest.json
  provenance.json qualification.json "r2bulk-installer$suffix" "r2bulk-tests$suffix" source-inventory.json)
hashes=()
while IFS= read -r line || [[ -n $line ]]; do
  index=${#hashes[@]}
  test "$index" -lt "${#names[@]}"
  hash=${line:0:64}
  [[ $hash =~ ^[a-f0-9]{64}$ ]]
  test "$line" = "$hash  ${names[$index]}"
  hashes+=("$hash")
done < "$work/SHA256SUMS"
test "${#hashes[@]}" -eq "${#names[@]}"
test "$(digest "$pins/$target.inputs.json")" = "${hashes[1]}"
test "$(digest "$pins/$target.lock.json")" = "${hashes[2]}"
test "$(digest "$lock")" = "${hashes[2]}"
test "$(digest "$installer")" = "${hashes[6]}"
if [[ -n $suite ]]; then
  test "$(digest "$suite")" = "${hashes[7]}"
fi
# The PipeLang installer checks the signed lock's manifest and archive against their bytes.
