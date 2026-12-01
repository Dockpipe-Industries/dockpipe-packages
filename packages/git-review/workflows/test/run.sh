#!/usr/bin/env bash
set -euo pipefail

: "${GO_BIN:?Set GO_BIN to an absolute reviewed Go executable}"
[[ "$GO_BIN" = /* && -x "$GO_BIN" ]] || { echo "GO_BIN must be absolute and executable" >&2; exit 1; }
package_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

cd "$package_root/tools"
exec env GOWORK=off GOTOOLCHAIN=local "$GO_BIN" test ./...
