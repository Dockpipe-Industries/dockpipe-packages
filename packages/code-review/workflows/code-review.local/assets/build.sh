#!/usr/bin/env bash
set -euo pipefail
project=$(cd "$(dirname "$0")" && pwd)
entry=${2:-Review}
bundle=${REVIEW_TOOLCHAIN:?Set REVIEW_TOOLCHAIN to the installed SDK, link and platform bundle}
sdk="$bundle/sdk"
llvm=${LLVM_ROOT:?Set LLVM_ROOT to LLVM 22}
manifest="$sdk/share/pipelang-model/sdk-manifest.json"
digest=3abfd5ec3a96145e245d62c98d9bb0ec9569c58605ff6b3036b94057431b7ad1
echo "$digest  $manifest" | sha256sum -c --status
echo "8fe7b52a30b163e2398e267dac556083c9a923a0aeb4f7ae11604d2e9176449a  $sdk/bin/pipelang" | sha256sum -c --status

# The offline reviewer uses the same training code as the learning experiment.
# Staging keeps generated library references and copied sources outside the package.
if [[ -f "$project/src/LearnedReview.pipe" ]]; then
    umask 077
    stage=$(mktemp -d)
    trap 'rm -rf -- "$stage"' EXIT
    cp -R "$project/src" "$project/budget.json" "$stage/"
    if [[ ! -f "$stage/src/ContextRanker.pipe" ]]; then
        cp "$project/../../../benchmark/learning/ContextRanker.pipe" "$stage/src/"
    fi
    learning=428876e9c76d3eef35cd12b4912c1bc280573d75f4387d330728806fb1fe91ef
    analysis_root=${REVIEW_ANALYSIS_ROOT:-/analysis}
    learning_root=${REVIEW_LEARNING_ROOT:-/learning}
    echo "$learning  $learning_root/library.json" | sha256sum -c --status
    jq --arg hash "$learning" --arg analysis "$analysis_root" --arg learning "$learning_root" '
        (.libraries[] | select(.root == "/analysis").root) = $analysis
        | .libraries += [{root:$learning, descriptor:"library.json", sha256:$hash}]
    ' "$project/libraries.json" >"$stage/libraries.json"
    project=$stage
fi

"$sdk/bin/pipelang" build \
    --resource-budget "$project/budget.json" \
    --project-root "$project" --project-entry "$entry.pipe" --entry "Dockpipe.Review.$entry.Run" \
    --source-libraries "$project/libraries.json" \
    --sdk-prefix "$sdk" --sdk-manifest "$manifest" --sdk-manifest-sha256 "$digest" \
    --target linux-x64 --profile release --llc "$llvm/bin/llc" --linker "$llvm/bin/ld.lld" \
    --link-sdk "$bundle/link" --link-sdk-sha256 2aabc40fa506908e7ea23c19f19c4b49ddbcd6bb71786d71374be94c3aad906b \
    --native-dependencies "$bundle/platform/host.json" \
    --native-dependencies-sha256 54ebd6e125d6c207a06e0f478f2ed823a85caf8197822eaf5260b6a69d34c592 \
    --output "${1:?Select a native output path}"
