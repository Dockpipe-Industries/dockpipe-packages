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

target=${3:-linux-x64}
case "$entry/$target" in
    */linux-x64)
        link="$bundle/link"
        provider="$bundle/platform/host.json"
        link_digest=ca6c217980e110d89cf37111435cef4601253c7fc0ceb4148142d79586ba4aed
        provider_digest=54ebd6e125d6c207a06e0f478f2ed823a85caf8197822eaf5260b6a69d34c592
        ;;
    Precedence/windows-x64|Precedence/windows-arm64)
        link="$bundle/$target"
        provider="$link/sdk/share/pipelang-model/native-application/platform.json"
        if [[ "$target" == windows-x64 ]]; then
            link_digest=d8800153260dc5bc0dbb24e61c43eac3639ff3f0aac539e7fec977fec7867512
            provider_digest=69a91c9159cb2b46b99c7ed55b3f58d01b3d03995db993b104dafd649245f2cd
        else
            link_digest=f9d3b233f31d67165dc060c6d527efa5683853cc63055d82a29a369f3ccbff40
            provider_digest=b0c81e7450d86473cfc8a7b551008ef05ac7f1599ec71ef7010771ba26c24f57
        fi
        ;;
    *)
        echo "Unsupported reviewer target $target for $entry" >&2
        exit 2
        ;;
esac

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
