#!/usr/bin/env bash
set -euo pipefail

package_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
: "${GO_BIN:=$(command -v go)}"
if [[ "$GO_BIN" != /* || ! -x "$GO_BIN" ]]; then
    echo 'GO_BIN must identify an executable by absolute path' >&2
    exit 1
fi

cd "$package_root/resolvers/codex-app-server/assets"
env GOWORK=off GOTOOLCHAIN=local GOPROXY=off GONOPROXY=none "$GO_BIN" test -mod=readonly ./...
python3 -IB "$package_root/workflows/test/test_launcher.py"
GO_BIN="$GO_BIN" python3 -IB "$package_root/workflows/test/test_installed.py"
