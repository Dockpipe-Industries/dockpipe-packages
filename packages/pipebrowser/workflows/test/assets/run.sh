#!/usr/bin/env bash
set -euo pipefail
dockpipe_bin="${DOCKPIPE_BIN:?Select the locked Dockpipe CLI}"
source_dir="$("$dockpipe_bin" scope source packages/pipebrowser)"
cmake -S "$source_dir" -B native -DBUILD_TESTING=ON -DCMAKE_BUILD_TYPE=Release -DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL
cmake --build native --config Release --parallel 2
ctest --test-dir native -C Release --output-on-failure
cmake --install native --config Release --prefix "$PWD/sdk"
cmake -S "$source_dir/tests/consumer" -B consumer -DCMAKE_PREFIX_PATH="$PWD/sdk" -DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL
cmake --build consumer --config Release --parallel 2
qt_runtime="$(cat native/qt-runtime-directory.txt)"
export QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software
export QTWEBENGINE_CHROMIUM_FLAGS=--disable-gpu
case "$(uname -s)" in
  Linux*)
    LD_LIBRARY_PATH="$qt_runtime${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ./consumer/pipebrowser-consumer
    ;;
  Darwin*)
    qt_frameworks="$(cd "$qt_runtime/../../.." && pwd)"
    DYLD_FRAMEWORK_PATH="$qt_frameworks${DYLD_FRAMEWORK_PATH:+:$DYLD_FRAMEWORK_PATH}" ./consumer/pipebrowser-consumer
    ;;
  MINGW*|MSYS*)
    PATH="$PWD/sdk/bin:$qt_runtime:$PATH" ./consumer/Release/pipebrowser-consumer.exe
    ;;
  *)
    echo 'Installed SDK proof requires Linux, macOS or Windows.' >&2
    exit 1
    ;;
esac

if [[ -n "${PIPEBROWSER_CANDIDATE_OUTPUT:-}" ]]; then
  "${PIPEBROWSER_PYTHON:-python3}" "$source_dir/release/pack-sdk.py" --sdk "$PWD/sdk" \
    --output "$PIPEBROWSER_CANDIDATE_OUTPUT" --variant browser \
    --build-directory "$PWD/native" --platform "${PIPEBROWSER_PLATFORM:?producer platform}" --source-sha "${GITHUB_SHA:?exact source SHA}"
fi
