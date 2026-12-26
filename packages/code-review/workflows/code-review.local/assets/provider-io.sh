#!/usr/bin/env bash
# Keep the control stream open until the resolver closes its turn.
set -euo pipefail
umask 077
assets=$1
provider=$2
root=$3
request=$4
[[ "$assets" == /* && "$root" == "$PWD" && "$request" == "$root/request.jsonl" ]]
[[ "$provider" == codex || "$provider" == claude ]]
[[ -f "$assets/adapter.py" && -f "$assets/agents-provider.json" ]]
/usr/bin/jq -e --arg provider "$provider" '
    .v == 1 and .id == $provider and .command == ["python3", "adapter.py"] and
    (.capabilities | index("read_only") != null)
' "$assets/agents-provider.json" >/dev/null
work=$(mktemp -d "$root/transport.XXXXXXXX")
trap 'rm -f -- "$work/input" "$request"; rmdir -- "$work/empty" "$work"' EXIT
mkdir "$work/empty"
mkfifo "$work/input"
exec 3<>"$work/input"
cd "$work/empty"
# Reject API-key sessions even with an explicit inclusion attestation.
# The caller still needs independent confirmation that overflow billing is off.
if [[ "$provider" == codex ]]; then
    /usr/bin/env -i HOME="$HOME" PATH="$PATH" codex login status 2>&1 |
        grep -Fx "Logged in using ChatGPT" >/dev/null
else
    /usr/bin/env -i HOME="$HOME" PATH="$PATH" claude auth status --json |
        /usr/bin/jq -e '.loggedIn == true and .apiProvider == "firstParty" and
            .authMethod == "claude.ai" and (.subscriptionType == "pro" or .subscriptionType == "max")' >/dev/null
fi
# Keep the exact bytes being checked private until they pass the pin.
expected_request=${REVIEW_EXPECTED_REQUEST_SHA256:-}
if [[ -n "$expected_request" ]]; then
    [[ "$provider" == codex && "$expected_request" =~ ^[0-9a-f]{64}$ ]]
    [[ -f "$request" && ! -L "$request" && $(stat -c %s "$request") -le 20481 ]]
    packet=$(cat "$request")
    actual=$(printf '%s\n' "$packet" | /usr/bin/sha256sum)
    [[ "$actual" == "$expected_request  -" ]]
    [[ "$(/usr/bin/sha256sum <"$request")" == "$actual" ]]
    (
        set -o noclobber
        printf '%s\n' "$expected_request" >"$root/request.sha256"
    )
    printf '%s\n' "$packet" >&3 &
else
    cat "$request" >&3 &
fi
writer=$!
/usr/bin/env -i HOME="$HOME" PATH="$PATH" LC_ALL=C.UTF-8 DOCKPIPE_AGENTS_PROMPT_ONLY=1 DOCKPIPE_REVIEW_EPHEMERAL=1 \
    DOCKPIPE_AGENTS_DISABLE_MCP="${DOCKPIPE_AGENTS_DISABLE_MCP:-}" \
    /usr/bin/python3 -IB "$assets/adapter.py" <&3
wait "$writer"
