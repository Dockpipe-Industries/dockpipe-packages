#!/usr/bin/env bash
set -euo pipefail
umask 077
binary=${REVIEW_BIN:?Set REVIEW_BIN to the installed native review executable}
expected=${REVIEW_SHA256:?Set REVIEW_SHA256 to its verified digest}
[[ "$binary" == /* && "$expected" =~ ^[0-9a-f]{64}$ ]]
actual=$(sha256sum < "$binary")
[[ "${actual%% *}" == "$expected" ]]
ulimit -v 524288
exec /usr/bin/timeout 60 /usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C \
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_NO_LAZY_FETCH=1 \
    GIT_NO_REPLACE_OBJECTS=1 GIT_ALLOW_PROTOCOL= \
    "$binary" "$DOCKPIPE_WORKDIR" HEAD HEAD local
