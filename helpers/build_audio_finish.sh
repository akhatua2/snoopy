#!/bin/sh
# Builds helpers/audio_finish with WebRTC's audio processing linked in.
#
# WebRTC isn't in Homebrew, so this builds it from the PulseAudio project's
# standalone copy (https://gitlab.freedesktop.org/pulseaudio/webrtc-audio-processing)
# into ~/.cache/snoopy-build the first time. Needs git, ninja and uv (for meson).
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
B=$HOME/.cache/snoopy-build
SRC=$B/webrtc-audio-processing
OUT=$B/webrtc-install

if [ ! -f "$OUT/lib/libwebrtc-audio-processing-2.a" ]; then
    mkdir -p "$B"
    [ -d "$SRC" ] || git clone --depth 1 https://gitlab.freedesktop.org/pulseaudio/webrtc-audio-processing.git "$SRC"
    cd "$SRC"
    uvx meson setup build -Ddefault_library=static -Dbuildtype=release --prefix="$OUT"
    ninja -C build
    uvx meson install -C build
fi

ABSL=$(ls -d "$SRC"/build/subprojects/abseil-cpp-*)
clang++ -std=c++17 -O2 -DWEBRTC_MAC -DWEBRTC_POSIX \
    -I"$OUT/include/webrtc-audio-processing-2" -I"$OUT/include" \
    "$HERE/audio_finish.cpp" \
    "$OUT/lib/libwebrtc-audio-processing-2.a" "$ABSL"/*.a \
    -framework AudioToolbox -framework CoreFoundation \
    -o "$HERE/audio_finish"
echo "built $HERE/audio_finish"
