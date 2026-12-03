"""Offline check of the audio capture path, no real meeting needed.

Serves a fake "meeting" page that plays two tones the way meeting apps do:
  - 440 Hz sent through a WebRTC loopback into an <audio> element (like Google Meet / Teams)
  - 660 Hz played straight to an AudioContext destination (like Zoom's web client)
Then records it with capture.js and checks the result.
"""

import asyncio
import sys
import re
import tempfile
from pathlib import Path

import imageio_ffmpeg
from playwright.async_api import async_playwright

from .bot import CAPTURE_JS
from .config import Settings
from .recorder import Recorder, media_duration

TEST_URL = "https://meetbot.selftest/"
TEST_PAGE = """<!doctype html><html><body><audio id="a" autoplay></audio><script>
(async () => {
  const ctx = new AudioContext(); ctx.resume();
  const osc = ctx.createOscillator(); osc.frequency.value = 440;
  const out = ctx.createMediaStreamDestination(); osc.connect(out); osc.start();
  const pc1 = new RTCPeerConnection(), pc2 = new RTCPeerConnection();
  pc1.onicecandidate = e => e.candidate && pc2.addIceCandidate(e.candidate);
  pc2.onicecandidate = e => e.candidate && pc1.addIceCandidate(e.candidate);
  pc2.ontrack = e => { document.getElementById("a").srcObject = e.streams[0]; };
  out.stream.getTracks().forEach(t => pc1.addTrack(t, out.stream));
  const offer = await pc1.createOffer(); await pc1.setLocalDescription(offer); await pc2.setRemoteDescription(offer);
  const answer = await pc2.createAnswer(); await pc2.setLocalDescription(answer); await pc1.setRemoteDescription(answer);

  const ctx2 = new AudioContext(); ctx2.resume();
  const osc2 = ctx2.createOscillator(); osc2.frequency.value = 660;
  const gain = ctx2.createGain(); gain.gain.value = 0.5;
  osc2.connect(gain); gain.connect(ctx2.destination); osc2.start();
})();
</script></body></html>"""


async def _band_volume(path: Path, freq: int) -> float:
    """Mean volume (dB) of the file after a narrow band-pass around freq Hz."""
    band = ",".join([f"bandpass=f={freq}:width_type=q:w=20"] * 4)
    proc = await asyncio.create_subprocess_exec(
        imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(path),
        "-af", f"{band},volumedetect", "-f", "null", "-",
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    m = re.search(r"mean_volume: (-?[\d.]+) dB", err.decode(errors="replace"))
    return float(m.group(1)) if m else -999.0


async def run_selftest(settings: Settings, tap_audiocontext: bool, seconds: int = 8) -> bool:
    workdir = Path(tempfile.mkdtemp(prefix="meetbot_selftest_"))
    recorder = Recorder(workdir)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            channel=settings.browser_channel or None,
            headless=settings.headless,
            args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"]
            # A Mac build machine has no sound card: without this the audio clock never runs and the test hears silence.
            + (["--disable-audio-output"] if sys.platform == "darwin" else []),
        )
        context = await browser.new_context()
        await context.expose_binding("__meetbotChunk", recorder.on_chunk)
        flags = f"window.__MEETBOT_TAP_AUDIOCONTEXT = {str(tap_audiocontext).lower()};\n"
        await context.add_init_script(flags + CAPTURE_JS)
        page = await context.new_page()
        await page.route(TEST_URL, lambda route: route.fulfill(content_type="text/html", body=TEST_PAGE))
        await page.goto(TEST_URL)
        await asyncio.sleep(2)  # let the WebRTC loopback connect
        await page.evaluate("window.__meetbot.start(1000)")
        levels = []
        for _ in range(seconds):
            await asyncio.sleep(1)
            levels.append(await page.evaluate("window.__meetbot.info()"))
        await page.evaluate("window.__meetbot.stop()")
        await browser.close()

    out = await recorder.finalize(workdir / "selftest", settings.output_format)
    if out is None:
        print("FAIL: nothing recorded")
        return False
    duration = await media_duration(out)
    tone_440 = await _band_volume(out, 440)
    tone_660 = await _band_volume(out, 660)
    print(f"file: {out}")
    print(f"tracks captured: {levels[-1]['tracks']}, peak RMS levels: {[round(l['level'], 3) for l in levels]}")
    print(f"duration: {duration:.1f}s, 440 Hz (WebRTC element) {tone_440} dB, 660 Hz (AudioContext) {tone_660} dB")

    ok = duration >= seconds - 2 and tone_440 > -30
    # The AudioContext tone must be captured in Zoom mode and absent otherwise.
    ok = ok and (tone_660 > -30 if tap_audiocontext else tone_660 < -45)
    print("PASS" if ok else "FAIL")
    return ok
