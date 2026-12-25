#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
skills_dir="$script_dir/../skills"
skills=("$skills_dir"/dockpipe-*/SKILL.md)

for document in "${skills[@]}"; do
    directory="$(dirname "$document")"
    name="$(basename "$directory")"

    if ! grep -Fxq "name: $name" "$document"; then
        echo "Invalid skill identity in $document" >&2
        exit 1
    fi
done

if [[ -z "${DOCKPIPE_SKILLS_OUTPUT:-}" ]]; then
    for document in "${skills[@]}"; do
        basename "$(dirname "$document")"
    done
elif [[ "$DOCKPIPE_SKILLS_OUTPUT" == /* ]]; then
    mkdir "$DOCKPIPE_SKILLS_OUTPUT"

    for document in "${skills[@]}"; do
        name="$(basename "$(dirname "$document")")"
        mkdir "$DOCKPIPE_SKILLS_OUTPUT/$name"
        cp "$document" "$DOCKPIPE_SKILLS_OUTPUT/$name/SKILL.md"
    done
else
    echo 'DOCKPIPE_SKILLS_OUTPUT must be an absolute path.' >&2
    exit 2
fi
