#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$ROOT/scripts/android-sdk-root.sh"
SDK="$(xenoid_android_sdk_root)"
NDK="$(xenoid_ndk_require "$SDK")" || exit 127
CC_BIN="$(xenoid_ndk_tool "$NDK" aarch64-linux-android21-clang)" || exit 127
exec python3 "$ROOT/addons/input-component/prepare.py" --cc "$CC_BIN" --ndk "$NDK"
