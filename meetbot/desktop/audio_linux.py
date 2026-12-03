"""Linux audio backend: PulseAudio / PipeWire (through pipewire-pulse) using the command line tools `pactl` and `parec`.

Every playback device ("sink") has a "monitor" source that carries what is being played to it: recording that
source is the equivalent of Windows' loopback. No Python audio library is needed; the system needs the
`pulseaudio-utils` package (Ubuntu / Debian: sudo apt install pulseaudio-utils).
"""

import os
import re
import shutil
import subprocess
import threading

from .audio_types import Device

NAME = "linux"
RATE = 48000
CHUNK_S = 0.1  # seconds of audio read at a time
OWN_PIDS: set[int] = set()  # the parec processes we started (so "who uses the microphone" can leave us out)
_ENV = dict(os.environ, LC_ALL="C", LANG="C")  # pactl prints in the user's language otherwise; the parsing needs English


class AudioToolsMissing(RuntimeError):
    pass


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise AudioToolsMissing(f"找不到 {name}。請安裝 pulseaudio-utils（Ubuntu / Debian：sudo apt install pulseaudio-utils）。")
    return path


def _run(*args: str) -> str:
    out = subprocess.run([_tool(args[0]), *args[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", env=_ENV, timeout=15)
    if out.returncode != 0:
        raise RuntimeError(f"{args[0]} 失敗：{(out.stderr or out.stdout).strip()[:200]}（音訊服務有沒有在執行？）")
    return out.stdout


def _blocks(text: str, header: str) -> list[dict]:
    """`pactl list sinks|sources` as a list of {field: value} (only the fields we need)."""
    blocks, current = [], None
    for line in text.splitlines():
        if line.startswith(header + " #"):
            current = {"index": int(re.search(r"#(\d+)", line).group(1))}
            blocks.append(current)
        elif current is not None:
            m = re.match(r"\s+(Name|Description|Sample Specification|Monitor of Sink|State):\s*(.*)$", line)
            if m:
                current[m.group(1)] = m.group(2).strip()
    return blocks


def _device(block: dict) -> Device:
    channels = 2
    m = re.search(r"(\d+)ch", block.get("Sample Specification", ""))
    if m:
        channels = max(1, min(2, int(m.group(1))))
    return Device(block["index"], block.get("Description") or block["Name"], RATE, channels, id=block["Name"])


def parse_devices(sources_text: str, info_text: str) -> tuple[list[Device], list[Device], Device | None, Device | None]:
    """(loopbacks, microphones, default loopback, default microphone) from the text of `pactl list sources` and
    `pactl info`. Monitors are the sources named "<sink>.monitor"."""
    loops, mics = [], []
    for b in _blocks(sources_text, "Source"):
        if "Name" not in b:
            continue
        is_monitor = b["Name"].endswith(".monitor") or b.get("Monitor of Sink", "n/a") != "n/a"
        (loops if is_monitor else mics).append(_device(b))
    default_sink = (re.search(r"Default Sink:\s*(\S+)", info_text) or [None, None])[1]
    default_source = (re.search(r"Default Source:\s*(\S+)", info_text) or [None, None])[1]
    default_loop = next((d for d in loops if d.id == f"{default_sink}.monitor"), loops[0] if loops else None)
    default_mic = next((d for d in mics if d.id == default_source), mics[0] if mics else None)
    return loops, mics, default_loop, default_mic


def list_devices():
    return parse_devices(_run("pactl", "list", "sources"), _run("pactl", "info"))


def auto_loopbacks(loopbacks: list[Device]) -> list[Device]:
    return list(loopbacks)


class Session:
    def open(self, dev: Device, track):
        return _ParecStream(dev, track)

    def close(self) -> None:
        pass


class _ParecStream:
    """One `parec` process whose raw output is handed to the track by a reader thread."""

    def __init__(self, dev: Device, track):
        self.dev, self.track = dev, track
        self.proc = None
        self.thread = None

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [_tool("parec"), f"--device={self.dev.id}", "--format=s16le", f"--rate={self.dev.rate}", f"--channels={self.dev.channels}",
             "--raw", "--latency-msec=50", "--client-name=meetbot-recorder", "--stream-name=recording"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_ENV)
        OWN_PIDS.add(self.proc.pid)
        self.thread = threading.Thread(target=self._pump, name=f"parec-{self.dev.id}", daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        size = int(self.dev.rate * CHUNK_S) * self.dev.channels * 2
        out = self.proc.stdout
        while True:
            data = out.read(size)
            if not data:
                break
            self.track.callback(data, len(data) // (2 * self.dev.channels), None, None)

    def close(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            OWN_PIDS.discard(self.proc.pid)
        if self.thread is not None:
            self.thread.join(5)


def programs_recording() -> list[str]:
    """Names of programs other than this recorder that are recording from a microphone right now (`pactl list
    source-outputs`). Used to notice that a meeting program has let go of the microphone."""
    text = _run("pactl", "list", "source-outputs")
    names = []
    for block in re.split(r"(?m)^Source Output #", text)[1:]:
        pid = re.search(r'application\.process\.id\s*=\s*"(\d+)"', block)
        binary = re.search(r'application\.process\.binary\s*=\s*"([^"]*)"', block)
        app = re.search(r'application\.name\s*=\s*"([^"]*)"', block)
        if pid and int(pid.group(1)) in OWN_PIDS:
            continue
        if binary and binary.group(1) in ("parec", "pw-record", "pw-cat"):
            continue
        names.append((app.group(1) if app else None) or (binary.group(1) if binary else "unknown"))
    return names
