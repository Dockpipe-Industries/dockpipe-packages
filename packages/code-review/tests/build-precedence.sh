#!/usr/bin/env bash
set -euo pipefail

tests=$(cd "$(dirname "$0")" && pwd)
assets="$tests/../workflows/code-review.local/assets"
output=${1:?Select an absolute output path}
target=${2:-linux-x64}
[[ "$output" == /* ]]

# Keep the policy suite independent of registry libraries and the Go adapter.
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cp "$assets/build.sh" "$assets/budget.json" "$work/"
cp -R "$tests/../benchmark/precedence/shared/src" "$work/"
jq '.libraries |= map(select(.sdk_library))' "$assets/libraries.json" > "$work/libraries.json"
"$work/build.sh" "$output" Precedence "$target"
