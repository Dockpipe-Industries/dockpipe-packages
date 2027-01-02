#!/usr/bin/env bash
set -euo pipefail

tests="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 -E -s -B -m unittest discover -s "$tests" -p 'test_*.py'
