#!/usr/bin/env bash
set -euo pipefail
tests=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
export QT_QPA_PLATFORM=offscreen
case "${AGENTS_REQUIRE_OFFSCREEN:-0}" in
    1) exec python3 -IB "$tests/qualify_offscreen.py" ;;
    0) ;;
    *) echo 'AGENTS_REQUIRE_OFFSCREEN must be 0 or 1.' >&2; exit 2 ;;
esac
exec python3 -B -m unittest discover -s "$tests" -p 'test_*.py'
