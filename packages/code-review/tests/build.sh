#!/usr/bin/env bash
set -euo pipefail
tests=$(cd "$(dirname "$0")" && pwd)
assets="$tests/../workflows/code-review.local/assets"
destination=${1:?Select an existing absolute output directory}
[[ "$destination" == /* && -d "$destination" ]]
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
"$tests/restore.sh" "$work/restore"
export REVIEW_PACKAGE_REFERENCES="$work/restore/.pipelang/references.json"

"$assets/build.sh" "$destination/review"
cp -R "$assets/." "$work/"
cp "$tests/../benchmark/learning/ContextRanker.pipe" "$work/src/"
cp "$tests"/*.pipe "$work/src/"
"$work/build.sh" "$destination/suite" Suite
"$work/build.sh" "$destination/stack-suite" StackSuite
"$work/build.sh" "$destination/example-score" ExampleScore
"$work/build.sh" "$work/schema-cases" SchemaCases
PIPELANG_APPLICATION_STEPS=1048576 timeout 15 "$work/schema-cases"
# Compile the standalone policy suite independently of the Go adapter.
mkdir "$work/precedence"
cp "$assets/build.sh" "$assets/budget.json" "$work/precedence/"
cp -R "$tests/../benchmark/precedence/shared/src" "$work/precedence/"
jq '.libraries |= map(select(.sdk_library))' "$assets/libraries.json" > "$work/precedence/libraries.json"
"$work/precedence/build.sh" "$destination/precedence" Precedence
cd "$destination"
sha256sum review suite stack-suite example-score precedence > SHA256SUMS
