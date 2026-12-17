#!/usr/bin/env bash
set -euo pipefail
workflow_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 -IB "$workflow_root/assets/consumer.py"
