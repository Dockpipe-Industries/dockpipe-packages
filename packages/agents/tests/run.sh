#!/usr/bin/env bash
set -euo pipefail
tests=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
export QT_QPA_PLATFORM=offscreen
exec python3 -B -m unittest discover -s "$tests" -p 'test_*.py'
