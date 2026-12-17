#!/usr/bin/env bash
set -euo pipefail
package_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# The standalone resolver ships its own copy of the protocol reference.
if ! cmp -s "$package_root/README.md" "$package_root/resolvers/claude-cli/README.md"; then
    echo "The packaged Claude CLI protocol reference differs from the package README." >&2
    exit 1
fi

PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s "${package_root}/tests" -p 'test_*.py'
