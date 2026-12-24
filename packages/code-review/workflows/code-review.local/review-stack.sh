#!/usr/bin/env bash
# Offline stack preview and deterministic replay. Never accepts a provider.
set -euo pipefail
umask 077
export PATH=/usr/bin:/bin
[[ $# == 3 || $# == 5 ]]
binary=$(realpath -e -- "${REVIEW_BIN:?select a verified review binary}")
[[ "$REVIEW_SHA256" =~ ^[0-9a-f]{64}$ ]]
[[ "$(sha256sum <"$binary")" == "$REVIEW_SHA256  -" ]]
root=$(realpath -e -- "$1")
plan=$(realpath -e -- "$3")
[[ "$root" != / && "$binary" != "$root/"* ]]
arguments=("$root" "$2" --stack "$plan")
if [[ $# == 5 ]]; then
    journal=$(realpath -e -- "$5")
    [[ "$journal/" != "$root/"* && -d "$journal" && -O "$journal" && $(stat -c %a "$journal") == 700 ]]
    arguments+=("$4" "$journal")
fi

# One bounded invocation for up to sixteen layers, with the usual per-layer
# step allocation. The review budget is shared by the entire stack.
ulimit -v 524288
exec /usr/bin/timeout -k 5 120 /usr/bin/env -i PATH="$PATH" LC_ALL=C \
    PIPELANG_APPLICATION_STEPS=1048576 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
    GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1 GIT_ALLOW_PROTOCOL= \
    "$binary" "${arguments[@]}"
