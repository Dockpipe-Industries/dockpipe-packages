#!/usr/bin/env bash
set -euo pipefail

: "${GO_BIN:?Set GO_BIN to an absolute reviewed Go executable}"
: "${GIT_REVIEW_OUTPUT_DIR:?Set an absolute absent resolver candidate path}"
[[ "$GO_BIN" = /* && -x "$GO_BIN" ]] || { echo "GO_BIN must be absolute and executable" >&2; exit 1; }
[[ "$GIT_REVIEW_OUTPUT_DIR" = /* && ! -e "$GIT_REVIEW_OUTPUT_DIR" ]] || { echo "Output must be absolute and absent" >&2; exit 1; }

package_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
target_os="${GOOS:-$("$GO_BIN" env GOOS)}"
target_arch="${GOARCH:-$("$GO_BIN" env GOARCH)}"
case "$target_os/$target_arch" in
    linux/amd64|linux/arm64|darwin/amd64|darwin/arm64|windows/amd64|windows/arm64) ;;
    *) echo "Unsupported target: $target_os/$target_arch" >&2; exit 1 ;;
esac

candidate="$(mktemp -d "${GIT_REVIEW_OUTPUT_DIR}.XXXXXX")"
trap 'rm -rf -- "$candidate"' EXIT
cp "$package_root/resolvers/git-review/"{package.yml,profile} "$candidate/"
mkdir -p "$candidate/assets/tooling/bin"
executable=dockpipe-git-review
if [[ "$target_os" == windows ]]; then
    executable+=.exe
fi

cd "$package_root/tools"
GOWORK=off GOTOOLCHAIN=local CGO_ENABLED=0 GOOS="$target_os" GOARCH="$target_arch" \
    "$GO_BIN" build -trimpath -buildvcs=false -o "$candidate/assets/tooling/bin/$executable" ./cmd/dockpipe-git-review
mv -- "$candidate" "$GIT_REVIEW_OUTPUT_DIR"
printf 'Candidate: %s\nTarget: %s/%s\n' "$GIT_REVIEW_OUTPUT_DIR" "$target_os" "$target_arch"
