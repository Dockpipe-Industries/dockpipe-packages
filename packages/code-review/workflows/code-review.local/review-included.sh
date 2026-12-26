#!/usr/bin/env bash
# Trusted local Linux launcher. Use a verified resolver outside the reviewed tree.
set -euo pipefail
umask 077
# Resolve host utilities independently from provider tools.
provider_path=$PATH
export PATH=/usr/bin:/bin
[[ $# == 9 || $# == 11 || $# == 12 ]]
case "$9" in
    confirmed-included|confirmed-included-batch) ;;
    confirmed-included-ranked|confirmed-included-batch-ranked)
        [[ "$7" == codex && $# == 9 ]]
        ;;
    *) exit 2 ;;
esac
root=$(realpath -e -- "$1")
journal=$(realpath -e -- "$6")
provider=$7
resolver=$(realpath -e -- "$8")
transport=$(realpath -e -- "$(dirname "$0")/assets/provider-io.sh")
binary=$(realpath -e -- "${REVIEW_BIN:?select a verified review binary}")
[[ "$root" != / && "$journal/" != "$root/"* && "$resolver/" != "$root/"* ]]
[[ "$binary" != "$root/"* && "$transport" != "$root/"* ]]
[[ -d "$journal" && -O "$journal" && $(stat -c %a "$journal") == 700 ]]
[[ "$provider" == codex || "$provider" == claude ]]
[[ ":$provider_path:" != *::* ]]
IFS=: read -ra tools <<<"$provider_path"
for directory in "${tools[@]}"; do
    [[ "$directory" == /* && "$(realpath -m -- "$directory")/" != "$root/"* ]]
done
[[ "$REVIEW_SHA256" =~ ^[0-9a-f]{64}$ && "$RESOLVER_SHA256" =~ ^[0-9a-f]{64}$ ]]
[[ "$(sha256sum <"$binary")" == "$REVIEW_SHA256  -" ]]
[[ -z $(find "$resolver" ! -type d ! -type f -print -quit) ]]
digest=$(
    cd "$resolver"
    find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1
)
[[ "$digest" == "$RESOLVER_SHA256" ]]
identity=$(printf '%s\n' "$digest" "$REVIEW_SHA256" "$(sha256sum <"$transport")" | sha256sum | cut -d' ' -f1)
steps=65536
if [[ "$9" == *-ranked ]]; then
    steps=4194304
elif [[ "$9" == confirmed-included-batch ]]; then
    steps=1048576
fi
# A benchmark pin authorizes exactly one Codex request in a fresh journal.
expected_request=${REVIEW_EXPECTED_REQUEST_SHA256:-}
if [[ -n "$expected_request" ]]; then
    [[ "$expected_request" =~ ^[0-9a-f]{64}$ && "$provider" == codex ]]
    [[ "$9" == confirmed-included || "$9" == confirmed-included-ranked ]]
    [[ -z $(find "$journal" -mindepth 1 -print -quit) ]]
fi
context=()
if [[ $# -ge 11 ]]; then
    plan=$(realpath -e -- "${10}")
    [[ -f "$plan" && "$plan" != "$root/"* && "${11}" =~ ^[0-9a-f]{64}$ ]]
    context=("$plan" "${11}" "${@:12}")
    steps=1048576
fi
cd "$journal"
exec /usr/bin/systemd-run --user --quiet --scope -p MemoryMax=1G -p TasksMax=128 \
    /usr/bin/timeout -k 5 150 /usr/bin/env -i PATH="$provider_path" HOME="$HOME" LC_ALL=C \
    REVIEW_EXPECTED_REQUEST_SHA256="$expected_request" \
    PIPELANG_APPLICATION_STEPS="$steps" \
    DOCKPIPE_AGENTS_DISABLE_MCP="${DOCKPIPE_AGENTS_DISABLE_MCP:-}" \
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_NO_LAZY_FETCH=1 \
    GIT_NO_REPLACE_OBJECTS=1 GIT_ALLOW_PROTOCOL= \
    "$binary" "$root" "$2" "$3" "$4" "$5" "$journal" "$provider" "$transport" \
    "$resolver" "$identity" "$9" "${context[@]}"
