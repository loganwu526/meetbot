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
# A helper that waits for a permission dialog nobody can answer is stopped after 10 seconds.
run_limited() {
    "$@" &
    CHILD=$!
    ( sleep 10; kill "$CHILD" 2>/dev/null ) &
    TIMER=$!
    wait "$CHILD" || echo "exit code: $? (143 = still waiting after 10 s, so it started)"
    kill "$TIMER" 2>/dev/null || true
}
echo "--- meetbot-micusers (exit 4 = macOS older than 14.2, which is fine) ---"
run_limited build/meetbot-micusers --ignore 1
echo "--- meetbot-calendar (exit 3 = calendar access not allowed, which is expected here) ---"
run_limited build/meetbot-calendar --start 0 --end 1 </dev/null
echo "--- meetbot-sysaudio (exit 3 = permission not granted, which is expected here) ---"
run_limited build/meetbot-sysaudio --rate 48000 --channels 2 </dev/null >/dev/null 2>&1
echo "smoke tests done"
