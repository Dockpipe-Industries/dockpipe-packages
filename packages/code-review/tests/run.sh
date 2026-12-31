#!/usr/bin/env bash
set -euo pipefail
umask 077
packages=$(cd "$(dirname "$0")/../.." && pwd)
review=${REVIEW_BIN:?Set REVIEW_BIN to the pinned native review executable}
suite=${REVIEW_SUITE:?Set REVIEW_SUITE to the pinned PipeLang test executable}
stack_suite=${REVIEW_STACK_SUITE:?Set REVIEW_STACK_SUITE to the pinned stack test executable}

verify_binary() {
    local binary=$1
    local expected=$2
    local actual
    [[ "$binary" == /* && "$expected" =~ ^[0-9a-f]{64}$ ]]
    actual=$(sha256sum < "$binary")
    [[ "${actual%% *}" == "$expected" ]]
}

verify_binary "$review" "${REVIEW_SHA256:?Missing executable digest}"
verify_binary "$suite" "${REVIEW_SUITE_SHA256:?Missing test executable digest}"
verify_binary "$stack_suite" "${REVIEW_STACK_SUITE_SHA256:?Missing stack executable digest}"

verify_binary "${REVIEW_PRECEDENCE_BIN:?Missing PipeLang precedence executable}" \
    "${REVIEW_PRECEDENCE_SHA256:?Missing precedence digest}"

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ALLOW_PROTOCOL=
export GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1 LC_ALL=C
PIPELANG_APPLICATION_STEPS=4194304 timeout 180 "$suite" check "$packages" "$work" "$review"
timeout 180 "$stack_suite" turns "$packages" "$work"
PIPELANG_APPLICATION_STEPS=1048576 timeout 180 "$stack_suite" stack "$packages" "$work" "$review"
PIPELANG_APPLICATION_STEPS=1048576 timeout 180 "$suite" context "$work"
PIPELANG_APPLICATION_STEPS=1048576 timeout 180 "$stack_suite" stack-budget "$packages" "$work" "$review"

# Only the invented precedence fixtures may execute. Reviewed source is data.
(
    cd "$packages/code-review/benchmark/precedence"
    export GOENV=off GOWORK=off GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local
    export CGO_ENABLED=0 PIPELANG_APPLICATION_STEPS=4194304
    timeout 30 "$REVIEW_PRECEDENCE_BIN" check
    echo "PASS shared PipeLang precedence contracts, controls and abstentions"
    timeout 120 go test -mod=readonly -buildvcs=false -count=1 ./...
)
