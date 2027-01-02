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
mkdir "$REVIEW_TOOLCHAIN"
python3 - "$archive" "$REVIEW_TOOLCHAIN" <<'PY'
import sys
import zipfile

with zipfile.ZipFile(sys.argv[1]) as archive:
    for name in archive.namelist():
        if name.startswith(("link/", "platform/")):
            archive.extract(name, sys.argv[2])
PY

# Use the same SDK for locked restore and native compilation.
revision=609e5fa16998c6a57675cdeb1cd05e7b8aab96f6
sdk_hash=9059677cb30ede3c180b3a18ef467e9816daef6b5724dfa1c589d9d5b6c9df83
sdk_archive=${REVIEW_PACKAGE_SDK_ARCHIVE:-}
if [[ -z "$sdk_archive" ]]; then
    sdk_archive="$work/package-sdk.tar.gz"
    release="https://github.com/Dockpipe-Industries/pipelang/releases/download/sdk-dev-$revision"
    curl --disable --proto '=https' --proto-redir '=https' --location --fail --silent --show-error \
        --max-time 120 --max-filesize 67108864 --output "$sdk_archive" \
        "$release/pipelang-sdk-linux-x64.tar.gz"
fi
echo "$sdk_hash  $sdk_archive" | sha256sum -c -
tar -xzf "$sdk_archive" -C "$REVIEW_TOOLCHAIN" sdk
export REVIEW_PACKAGE_SDK="$REVIEW_TOOLCHAIN/sdk"
runtime="$REVIEW_PACKAGE_SDK/share/pipelang-model/native-application"
link="$REVIEW_TOOLCHAIN/link"
chmod 700 "$link/pipelang-objectc"
cp "$runtime/pipelang-objectc" "$runtime/libpipelang_native_app_runtime.a" "$link/"
"$REVIEW_PACKAGE_SDK/bin/pipelang-sdk-tool" manifest --prefix "$link" --manifest "$link/link-sdk.json" \
    --roots pipelang-objectc libpipelang_native_app_runtime.a crt1.o crti.o crtbeginT.o crtend.o crtn.o \
    libstdc++.a libgcc.a libgcc_eh.a libc.a libm.a
sha256sum "$link/link-sdk.json" | cut -d " " -f 1 > "$link/link-sdk.sha256"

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
