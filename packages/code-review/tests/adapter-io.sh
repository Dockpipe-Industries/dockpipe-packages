#!/usr/bin/env bash
set -euo pipefail
packages=$1
if [[ $# == 4 ]]; then
    peer=$2
    root=$3
    request=$4
    resolver=claude-cli
    if [[ "$peer" == codex ]]; then
        resolver=codex-app-server
    fi
    reply=$root/answer
    root=$(mktemp -d "$root/peer.XXXXXXXX")
else
    resolver=$2
    peer=$3
    root=$4
    request=$5
    reply=
fi
mkdir -p "$root/empty" "$root/tools"
ln -s "$(command -v python3)" "$root/tools/python3"
if [[ "$peer" == codex ]]; then
    ln -s "$(command -v go)" "$root/tools/go"
fi
install -m 700 "$packages/agents/tests/delegation_cli.py" "$root/tools/$peer"
cd "$root/empty"
mkfifo "$root/input"
exec 3<>"$root/input"
cat "$request" >&3
exec env -i HOME="$root" PATH="$root/tools" DELEGATION_FIXTURE="$root" \
    DELEGATION_REPLY_FILE="$reply" DOCKPIPE_AGENTS_PROMPT_ONLY=1 DOCKPIPE_REVIEW_EPHEMERAL=1 \
    FIXTURE_CLASSIFICATION=1 GOPROXY=off GOTOOLCHAIN=local GOCACHE="$HOME/.cache/go-build" \
    python3 -IB "$packages/$resolver/resolvers/$resolver/assets/adapter.py" <&3
