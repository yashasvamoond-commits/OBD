#!/usr/bin/env bash
# Build the Android APK.
#
# Prerequisites (once per machine):
#   sudo apt install build-essential git python3 python3-venv python3-pip \
#                    openjdk-17-jdk autoconf libtool pkg-config zlib1g-dev \
#                    libncurses5-dev libncursesw5-dev libtinfo5 cmake libffi-dev \
#                    libssl-dev
#   python3 -m venv .venv && . .venv/bin/activate
#   pip install buildozer
#
# Usage:
#   ./build.sh            # debug APK
#   ./build.sh release    # release APK (needs a keystore prompt from buildozer)
set -euo pipefail
cd "$(dirname "$0")"

# 1) stage the shared package + definitions next to main.py
python3 ../tools/sync_shared.py

# 2) build (first run downloads the Android SDK/NDK - can take a long time)
if [[ "${1:-}" == "release" ]]; then
    buildozer -v android release
else
    buildozer -v android debug
fi

echo
echo "APK(s) in android/bin/:"
ls -lh bin/*.apk 2>/dev/null || true
