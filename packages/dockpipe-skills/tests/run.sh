#!/usr/bin/env bash
set -euo pipefail

package_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
assets="$package_dir/workflows/skills.export/assets"
exporter="$assets/scripts/export.sh"
temporary="$(mktemp -d)"
trap 'rm -rf "$temporary"' EXIT
export LC_ALL=C

grep -Fxq "namespace: dockpipe-skills" "$package_dir/workflows/skills.export/config.yml"

expected=(
    dockpipe-agentic-yaml
    dockpipe-core-review
    dockpipe-objective-execution
    dockpipe-package-authoring
    dockpipe-pr-stacks
    dockpipe-repository-setup
    dockpipe-task-handoff
    dockpipe-token-optimization
    dockpipe-yaml-workflows
)

printf '%s\n' "${expected[@]}" > "$temporary/expected"
DOCKPIPE_SKILLS_OUTPUT="" bash "$exporter" > "$temporary/list"
diff -u "$temporary/expected" "$temporary/list"

export DOCKPIPE_SKILLS_OUTPUT="$temporary/exported skills"
bash "$exporter"

for name in "${expected[@]}"; do
    document="$DOCKPIPE_SKILLS_OUTPUT/$name/SKILL.md"
    cmp "$assets/skills/$name/SKILL.md" "$document"
    grep -q '^description: .' "$document"

    if grep -q 'dorkpipe-' "$document"; then
        echo "Legacy reference in $name" >&2
        exit 1
    fi
done

if bash "$exporter" 2>/dev/null; then
    echo 'Export must refuse existing destinations' >&2
    exit 1
fi

bash "$package_dir/tests/task-skill-lifecycle.sh" "$DOCKPIPE_SKILLS_OUTPUT"
