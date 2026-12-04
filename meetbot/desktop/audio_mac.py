"""macOS audio backend.

* Microphone (and any input device): PortAudio through `sounddevice` (CoreAudio).
* What the other side says (system audio): macOS has no loopback device. Two ways are supported:
  1. ScreenCaptureKit (macOS 13 and later, no extra software): a small helper program, `meetbot-sysaudio`
     (written in Swift, see native/macos/), captures the system audio and writes raw 16-bit stereo to its stdout.
     The first time, macOS asks for the "Screen & System Audio Recording" permission.
  2. A virtual audio device such as BlackHole (the user installs it and routes the output through it); it shows
     up as an input device and is recorded like a microphone.
"""

import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .audio_types import Device

log = logging.getLogger(__name__)
NAME = "macos"
RATE = 48000
SCK_ID = "sck"
HELPER_NAME = "meetbot-sysaudio"
# Input devices whose job is to carry system audio: recorded as "the other side", not offered as a microphone.
VIRTUAL_NAMES = ("blackhole", "loopback audio", "soundflower", "aggregate", "multi-output", "vb-cable")
EXIT_NO_PERMISSION, EXIT_TOO_OLD = 3, 4


def macos_version() -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in platform.mac_ver()[0].split(".")[:2])
    except ValueError:
        return (0, 0)


def helper_path(name: str = HELPER_NAME) -> Path | None:
    """One of the helper programs (meetbot-sysaudio, meetbot-micusers, meetbot-calendar): an environment variable
    (MEETBOT_SYSAUDIO_HELPER ...), next to the program, inside the .app, or built in native/macos/build."""
    env_name = "MEETBOT_" + name.removeprefix("meetbot-").upper() + "_HELPER"
    candidates = [os.environ.get(env_name)]
    exe = Path(sys.executable).resolve()
    candidates += [exe.parent / name, exe.parent.parent / "Resources" / name, exe.parent.parent / "Frameworks" / name]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / name)
    candidates.append(Path(__file__).resolve().parents[2] / "native" / "macos" / "build" / name)
    candidates.append(shutil.which(name))
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return Path(c)
    return None


def sck_available() -> bool:
    return macos_version() >= (13, 0) and helper_path() is not None


def _is_virtual(name: str) -> bool:
    low = name.lower()
    return any(v in low for v in VIRTUAL_NAMES)


def list_devices():
    import sounddevice as sd

    loops, mics = [], []
    if sck_available():
        loops.append(Device(-1, "系統聲音（ScreenCaptureKit）", RATE, 2, id=SCK_ID))
    default_in = sd.default.device[0] if sd.default.device else -1
    default_mic = None
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] < 1:
            continue
        dev = Device(i, d["name"], int(d["default_samplerate"]), min(int(d["max_input_channels"]), 2))
        if _is_virtual(d["name"]):
            loops.append(dev)
        else:
            mics.append(dev)
            if i == default_in:
                default_mic = dev
    return loops, mics, (loops[0] if loops else None), default_mic or (mics[0] if mics else None)


def auto_loopbacks(loopbacks: list[Device]) -> list[Device]:
    """With ScreenCaptureKit the system audio is complete on its own: adding a virtual device would double it."""
    sck = [d for d in loopbacks if d.id == SCK_ID]
    return sck or list(loopbacks)


class Session:
    def open(self, dev: Device, track):
        return _SckStream(dev, track) if dev.id == SCK_ID else _InputStream(dev, track)

    def close(self) -> None:
        pass


class _InputStream:
    def __init__(self, dev: Device, track):
        import sounddevice as sd

        def callback(indata, frames, time_info, status):
            track.callback(bytes(indata), frames, None, None)

        self._stream = sd.RawInputStream(samplerate=dev.rate, device=dev.index, channels=dev.channels, dtype="int16",
                                         blocksize=dev.rate // 10, callback=callback)

    def start(self) -> None:
        self._stream.start()

    def close(self) -> None:
        self._stream.stop()
        self._stream.close()


class _SckStream:
    """The Swift helper process; its stdout is read by a thread and handed to the track."""

    def __init__(self, dev: Device, track):
        self.dev, self.track = dev, track
        self.proc = None
        self.thread = None
        self.stderr_tail = ""

    def start(self) -> None:
        helper = helper_path()
        if helper is None:
            raise RuntimeError("找不到系統聲音擷取程式（meetbot-sysaudio）。")
        self.proc = subprocess.Popen([str(helper), "--rate", str(self.dev.rate), "--channels", str(self.dev.channels)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        log.info("system audio helper started: %s (pid %s)", helper, self.proc.pid)
        self.thread = threading.Thread(target=self._pump, name="sysaudio", daemon=True)
        self.thread.start()
        threading.Thread(target=self._read_errors, name="sysaudio-err", daemon=True).start()

    def check(self) -> None:
        """Called once after every source has started: a helper that dies at once says why (no permission ...)."""
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            code = self.proc.poll()
            if code is not None:
                time.sleep(0.1)  # let the error reader finish
                log.error("system audio helper exited with code %s: %s", code, self.stderr_tail.strip()[-300:])
                if code == EXIT_NO_PERMISSION:
                    raise RuntimeError("沒有「螢幕與系統音訊錄製」權限，所以錄不到對方的聲音。\n請到「系統設定 → 隱私權與安全性 → 螢幕與系統音訊錄製」"
                                       "允許 MeetBot，然後重新開啟程式。")
                if code == EXIT_TOO_OLD:
                    raise RuntimeError("這個 macOS 版本太舊，內建的系統聲音擷取需要 macOS 13 以上。可以改用 BlackHole 這類虛擬音訊裝置。")
                time.sleep(0.1)  # let the error reader finish
                raise RuntimeError(f"系統聲音擷取程式結束了（代碼 {code}）：{self.stderr_tail.strip()[-200:]}")
            time.sleep(0.05)

    def _pump(self) -> None:
        size = int(self.dev.rate * 0.1) * self.dev.channels * 2
        out = self.proc.stdout
        while True:
            data = out.read(size)
            if not data:
                break
            self.track.callback(data, len(data) // (2 * self.dev.channels), None, None)

    def _read_errors(self) -> None:
        for line in iter(self.proc.stderr.readline, b""):
            self.stderr_tail = (self.stderr_tail + line.decode("utf-8", "replace"))[-2000:]
            log.info("system audio helper says: %s", line.decode("utf-8", "replace").strip())

    def close(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.thread is not None:
            self.thread.join(5)


def programs_using_input() -> list[str] | None:
    """Names (bundle ids) of the programs other than this recorder that are recording from a microphone right now, or
    None when this Mac cannot tell (macOS older than 14.2, or the helper is missing). Used to notice that a meeting
    program has let go of the microphone."""
    helper = helper_path("meetbot-micusers")
    if helper is None:
        return None
    try:
        out = subprocess.run([str(helper), "--ignore", str(os.getpid())], capture_output=True, text=True, timeout=10,
                             encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None  # 4: macOS older than 14.2
    names = []
    for line in out.stdout.splitlines():
        pid, _, bundle = line.partition("	")
        if bundle:
            names.append(bundle)
    return names
