#!/usr/bin/env bash
# Assemble a Windows link SDK from published runtime and LLVM-MinGW inputs.
set -euo pipefail
umask 077

target=${1:?Select windows-x64 or windows-arm64}
archive=${2:?Select the matching PipeLang Windows SDK archive}
bundle=${REVIEW_TOOLCHAIN:?Select the installed Linux compiler bundle}
mingw=${LLVM_MINGW_ROOT:?Select the LLVM-MinGW UCRT toolchain}
[[ "$bundle" == /* && "$mingw" == /* ]]

case "$target" in
    windows-x64)
        architecture=x86_64
        digest=bda8f809bab8f6080699bacc2534107f7f672be3bb3f5b67dc5e48e74606e23e
        ;;
    windows-arm64)
        architecture=aarch64
        digest=f44ddb0edbc0b2fb5921433524e50e7925925ab2b3488594d59ceea5c823ad02
        ;;
    *)
        echo "Unsupported Windows target $target" >&2
        exit 2
        ;;
esac

echo "$digest  $archive" | sha256sum -c -
destination="$bundle/$target"
[[ ! -e "$destination" ]]
stage=$(mktemp -d "$bundle/.windows.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT

runtime=sdk/share/pipelang-model/native-application
tar -xzf "$archive" -C "$stage" "$runtime"
mkdir "$stage/link"
cp "$bundle/$runtime/pipelang-objectc" "$stage/"
cp "$stage/$runtime/libpipelang_native_app_runtime.a" "$stage/link/"

compiler="$mingw/bin/$architecture-w64-mingw32-clang++"
inputs=(
    crt2.o crtbegin.o crtend.o libc++.a libmingw32.a libunwind.a libmoldname.a
    libmingwex.a libmsvcrt.a libpthread.a libadvapi32.a libshell32.a libuser32.a
    libkernel32.a libws2_32.a libntdll.a libcrypt32.a libbcrypt.a libuserenv.a
    libsynchronization.a libbcryptprimitives.a
)
for input in "${inputs[@]}"; do
    source_path=$("$compiler" "-print-file-name=$input")
    [[ "$source_path" == /* && -f "$source_path" ]]
    cp "$source_path" "$stage/link/$input"
done
resource=$("$compiler" -print-resource-dir)
cp "$resource/lib/windows/libclang_rt.builtins-$architecture.a" "$stage/link/"

# The shared build checks the resulting manifest against its target pin.
"$bundle/sdk/bin/pipelang-sdk-tool" manifest --prefix "$stage" \
    --manifest "$stage/link-sdk.json" --roots pipelang-objectc link
mv -T "$stage" "$destination"
