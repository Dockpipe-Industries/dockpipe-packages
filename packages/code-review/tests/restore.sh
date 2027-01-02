#!/usr/bin/env bash
# Restore the locked source packages with the bound host SDK. The reviewer
# compiler independently checks the installed library inventories.
set -euo pipefail
umask 077

tests=$(cd "$(dirname "$0")" && pwd)
work=${1:?Select a private restore directory}
sdk=${REVIEW_PACKAGE_SDK:?Set REVIEW_PACKAGE_SDK to the installed package SDK}
manifest="$sdk/share/pipelang-model/sdk-manifest.json"
digest=561ec5a3b45c45a5b3ec007fa98cd0e20b575df21002d12e236c550dec6593d3
echo "$digest  $manifest" | sha256sum -c -
"$sdk/bin/pipelang-sdk-tool" verify --prefix "$sdk" --manifest "$manifest" --sha256 "$digest"

mkdir -p "$work/src"
cp "$tests/registry/"pipelang{,.lock,.host}.json "$work/"
cd "$work"
cache=${REVIEW_PACKAGE_CACHE:-"$work/cache"}
args=(--cache "$cache")
case ${REVIEW_PACKAGE_OFFLINE:-0} in
    0) cp /etc/ssl/certs/ca-certificates.crt pipelang-production.ca ;;
    1) args+=(--offline) ;;
    *) echo "REVIEW_PACKAGE_OFFLINE must be 0 or 1" >&2; exit 2 ;;
esac
"$sdk/bin/pipelang" package install "${args[@]}"
