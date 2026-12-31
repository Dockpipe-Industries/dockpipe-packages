#!/usr/bin/env bash
set -euo pipefail
project=$(cd "$(dirname "$0")" && pwd)
entry=${2:-Review}
bundle=${REVIEW_TOOLCHAIN:?Set REVIEW_TOOLCHAIN to the installed SDK, link and platform bundle}
sdk="$bundle/sdk"
llvm=${LLVM_ROOT:?Set LLVM_ROOT to LLVM 22}
manifest="$sdk/share/pipelang-model/sdk-manifest.json"
digest=561ec5a3b45c45a5b3ec007fa98cd0e20b575df21002d12e236c550dec6593d3
echo "$digest  $manifest" | sha256sum -c --status
echo "8b7e847700faf8e890fb41609aa57034a05b74a8d76f1fbdee031810e5484cf2  $sdk/bin/pipelang" | sha256sum -c --status

target=${3:-linux-x64}
case "$entry/$target" in
    */linux-x64)
        link="$bundle/link"
        provider="$bundle/platform/host.json"
        link_digest=cf091a540aaa8fa319096a8a7ba6bb3e53426d9357327ca7d7856daf3e19fd94
        provider_digest=54ebd6e125d6c207a06e0f478f2ed823a85caf8197822eaf5260b6a69d34c592
        ;;
    Precedence/windows-x64|Precedence/windows-arm64)
        link="$bundle/$target"
        provider="$link/sdk/share/pipelang-model/native-application/platform.json"
        if [[ "$target" == windows-x64 ]]; then
            link_digest=f1fc7efee6312410660a00d5a50d47feb3d0bc6015b4847eb091b1025f43a92e
            provider_digest=6b944fef34c715637305ed4e8c04d9afd4c9b828b4db2808ccad13210216d058
        else
            link_digest=99524d6599c9542e58cdf27b4a01e0539d2f06572850aee0d3acf3d80276c6d0
            provider_digest=87ed72333c1d097ce13132f1bdbab8319cba9f56dddeb2113c4251f7f40dad8c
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
    cp "$references" "$stage/libraries.json"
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
