#!/bin/sh
# Builds the macOS helper programs (run this on a Mac, or let the GitHub Actions workflow do it):
#   meetbot-sysaudio  records the system audio (ScreenCaptureKit, macOS 13+)
#   meetbot-micusers  tells which programs use the microphone (CoreAudio process objects, macOS 14.2+)
#   meetbot-calendar  reads the Calendar app (EventKit)
# Output: native/macos/build/<name>, for this Mac's processor.
set -eu
cd "$(dirname "$0")"
mkdir -p build
ARCH="$(uname -m)"                      # arm64 or x86_64
for NAME in sysaudio micusers calendar; do
    swiftc -O -target "${ARCH}-apple-macos13.0" "${NAME}.swift" -o "build/meetbot-${NAME}"
    chmod +x "build/meetbot-${NAME}"
    echo "built build/meetbot-${NAME} for ${ARCH}"
done

# Smoke tests. A build machine has no permissions and no sound card, so only "it starts and says something sensible" is checked.
echo "--- meetbot-micusers (exit 4 = macOS older than 14.2, which is fine) ---"
build/meetbot-micusers --ignore 1 || echo "exit code: $?"
echo "--- meetbot-calendar (exit 3 = calendar access not allowed, which is expected here) ---"
build/meetbot-calendar --start 0 --end 1 </dev/null || echo "exit code: $?"
echo "--- meetbot-sysaudio (exit 3 = permission not granted, which is expected here) ---"
build/meetbot-sysaudio --rate 48000 --channels 2 </dev/null >/dev/null 2>&1 &
PID=$!
sleep 2
if kill -0 "$PID" 2>/dev/null; then kill "$PID"; echo "the helper started and was running"; else wait "$PID" || echo "exit code: $?"; fi
