#!/usr/bin/env bash
set -euo pipefail
umask 077

tests=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${RUNNER_TEMP:?}/review-build.XXXXXXXX")
output=$(mktemp -d "$RUNNER_TEMP/review-tests.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT

# Same Linux x64 bootstrap archive as Dockpipe's CLI builder.
pin=f576b9a435658d7f8d57e689cd3961995b7cc7268140cb350a9bdffa60cb374c
archive=${REVIEW_TOOLCHAIN_ARCHIVE:-}
if [[ -z "$archive" ]]; then
    archive="$work/toolchain.zip"
    origin=https://packages.staging.dockpipe.com/packages/candidates/native-bootstrap
    curl --disable --proto '=https' --proto-redir '=https' --location --fail --silent --show-error \
        --max-time 120 --max-filesize 40000000 --output "$archive" \
        "$origin/$pin/cli-toolchain-linux-x64.zip"
fi
echo "$pin  $archive" | sha256sum -c -
export REVIEW_TOOLCHAIN="$work/toolchain"
python3 -m zipfile -e "$archive" "$REVIEW_TOOLCHAIN"
chmod 700 "$REVIEW_TOOLCHAIN/link/pipelang-objectc" "$REVIEW_TOOLCHAIN/sdk/bin/"* \
    "$REVIEW_TOOLCHAIN/sdk/share/pipelang-model/native-application/"{pipelang-objectc,pipelang-packages,pipelang-data}

# The published libraries use a newer package manager than the compiler bundle.
revision=897107e70cc989539db9467b59b09bbaae5a8f0b
sdk_hash=a9dcfad48d9e585d2fa734466bc0e10947c01cd8128bdd18602c53fcb544d75f
sdk_archive=${REVIEW_PACKAGE_SDK_ARCHIVE:-}
if [[ -z "$sdk_archive" ]]; then
    sdk_archive="$work/package-sdk.tar.gz"
    release="https://github.com/Dockpipe-Industries/pipelang/releases/download/sdk-dev-$revision"
    curl --disable --proto '=https' --proto-redir '=https' --location --fail --silent --show-error \
        --max-time 120 --max-filesize 67108864 --output "$sdk_archive" \
        "$release/pipelang-sdk-linux-x64.tar.gz"
fi
echo "$sdk_hash  $sdk_archive" | sha256sum -c -
tar -xzf "$sdk_archive" -C "$work" sdk
export REVIEW_PACKAGE_SDK="$work/sdk"

"$tests/build.sh" "$output"
(cd "$output" && sha256sum -c SHA256SUMS)

# Export only known executables after the entire build and schema checks pass.
record_binary() {
    local name=$1
    local variable=$2
    local checksum=$3
    local digest
    digest=$(sha256sum < "$output/$name")
    printf '%s=%s\n' "$variable" "$output/$name"
    printf '%s=%s\n' "$checksum" "${digest%% *}"
}

{
    record_binary review REVIEW_BIN REVIEW_SHA256
    record_binary suite REVIEW_SUITE REVIEW_SUITE_SHA256
    record_binary stack-suite REVIEW_STACK_SUITE REVIEW_STACK_SUITE_SHA256
    record_binary precedence REVIEW_PRECEDENCE_BIN REVIEW_PRECEDENCE_SHA256
} >> "${GITHUB_ENV:?}"
