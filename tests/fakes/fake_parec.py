"""Stands in for `parec` / the macOS helper in tests: writes raw 16-bit audio to stdout, like the real programs.

    fake_parec.py <rate> <channels> <mode>
      mode "tone"    : a 440 Hz tone for the first 2 seconds, then silence (zeros) until killed
      mode "silence" : zeros only
      mode "late"    : zeros for 1 second, then the tone for 1.5 seconds, then zeros
      mode "exit3"   : prints a message to stderr and exits with code 3 at once (macOS: no permission)
"""

import math
import struct
import sys
import time

rate, channels, mode = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
if mode == "exit3":
    sys.stderr.write("permission denied\n")
    sys.exit(3)
chunk = rate // 10
t = 0.0
out = sys.stdout.buffer
started = time.monotonic()
while True:
    n = int((time.monotonic() - started) * rate) - int(t * rate)
    if n < chunk:
        time.sleep(0.02)
        continue
    frames = []
    for i in range(chunk):
        now = t + i / rate
        on = (mode == "tone" and now < 2.0) or (mode == "late" and 1.0 <= now < 2.5)
        v = int(0.5 * 32767 * math.sin(2 * math.pi * 440 * now)) if on else 0
        frames.append(struct.pack("<h", v) * channels)
    t += chunk / rate
    try:
        out.write(b"".join(frames))
        out.flush()
    except (BrokenPipeError, OSError):
        break
