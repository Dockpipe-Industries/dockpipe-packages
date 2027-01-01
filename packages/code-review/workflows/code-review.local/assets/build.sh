#!/usr/bin/env bash
set -euo pipefail
project=$(cd "$(dirname "$0")" && pwd)
entry=${2:-Review}
bundle=${REVIEW_TOOLCHAIN:?Set REVIEW_TOOLCHAIN to the installed SDK, link and platform bundle}
sdk="$bundle/sdk"
llvm=${LLVM_ROOT:?Set LLVM_ROOT to LLVM 22}
manifest="$sdk/share/pipelang-model/sdk-manifest.json"
digest=fba28b0404371fe5b1da64ea4a4670aaea69515468f798a4d1e0275d7535e51b
echo "$digest  $manifest" | sha256sum -c --status
echo "163e3faad524298d4b3c68398c5d9427bd278f0c7385f889723bddf84de198e7  $sdk/bin/pipelang" | sha256sum -c --status

target=linux-x64
link="$bundle/link"
provider="$bundle/platform/host.json"
link_digest=ca6c217980e110d89cf37111435cef4601253c7fc0ceb4148142d79586ba4aed
provider_digest=54ebd6e125d6c207a06e0f478f2ed823a85caf8197822eaf5260b6a69d34c592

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
    references=${REVIEW_PACKAGE_REFERENCES:?Run the package restore before compiling}
    jq -e --slurpfile restored "$references" '
        .libraries += $restored[0].libraries
    ' "$project/libraries.json" >"$stage/libraries.json"
    project=$stage
fi

"$sdk/bin/pipelang" build \
    --resource-budget "$project/budget.json" \
    --project-root "$project" --project-entry "$entry.pipe" --entry "Dockpipe.Review.$entry.Run" \
    --source-libraries "$project/libraries.json" \
    --sdk-prefix "$sdk" --sdk-manifest "$manifest" --sdk-manifest-sha256 "$digest" \
    --target "$target" --profile release --llc "$llvm/bin/llc" --linker "$llvm/bin/ld.lld" \
    --link-sdk "$link" --link-sdk-sha256 "$link_digest" \
    --native-dependencies "$provider" --native-dependencies-sha256 "$provider_digest" \
    --output "${1:?Select a native output path}"
