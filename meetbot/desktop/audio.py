"""Audio capture for the desktop recorder: the other side's sound (what the computer plays) and the microphone.

How a source is opened depends on the operating system (WASAPI loopback on Windows, PulseAudio / PipeWire monitors
on Linux, ScreenCaptureKit or a virtual device on macOS): see audio_win.py, audio_linux.py and audio_mac.py. This
file is the part that is the same everywhere.

Each source is written to a mono 16-bit raw file while recording, so a crash or a long meeting never
fills memory, and the files are mixed into one mp3 afterwards.
"""

import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import imageio_ffmpeg
import numpy as np

from ..platform_info import IS_LINUX, IS_MAC, IS_WINDOWS, no_window_flags
from ..recorder import CODEC_ARGS
from .audio_types import Device

if IS_WINDOWS:
    from . import audio_win as backend
elif IS_MAC:
    from . import audio_mac as backend
elif IS_LINUX:
    from . import audio_linux as backend
else:  # pragma: no cover
    raise ImportError("這個作業系統不支援桌面錄音")

OUT_RATE = 48000
# Silence gaps bigger than this are filled in; smaller ones are timer jitter.
GAP_TOLERANCE_S = 0.05

__all__ = ["Device", "LocalRecorder", "list_devices", "auto_loopbacks"]


def list_devices() -> tuple[list[Device], list[Device], Device | None, Device | None]:
    """(loopbacks, microphones, default loopback, default microphone). Loopbacks are the things that carry what the
    computer plays: playback devices on Windows and Linux, the system audio (or a virtual device) on macOS."""
    return backend.list_devices()


def auto_loopbacks(loopbacks: list[Device]) -> list[Device]:
    """The loopbacks to record when the user chose "automatic" (every playback device where that makes sense)."""
    return backend.auto_loopbacks(loopbacks)


class _Track:
    """One audio source being written to a mono raw file."""

    def __init__(self, device: Device, path: Path, clock_start: float, pad_if_empty: bool = True, lazy: bool = False):
        self.device = device
        self.path = path
        self.start = clock_start
        self.frames = 0
        self.level = 0.0  # peak of the latest buffer, 0..1
        self.peak = 0.0  # the loudest buffer so far: 0 means this source never made a sound
        # An extra playback device that never plays anything stays an empty file instead of a pile of zeros.
        self.pad_if_empty = pad_if_empty
        # Some systems deliver a steady stream of zeros while nothing plays (Windows delivers nothing). A lazy track
        # does not write that leading silence; it is filled in from the wall clock when the first real sound arrives.
        self.lazy = lazy
        self._heard = False
        self.stream = None
        self._file = path.open("wb")
        self._lock = threading.Lock()

    def callback(self, data, frame_count, time_info, status):
        now = time.monotonic()
        samples = np.frombuffer(data, dtype=np.int16)
        if self.device.channels > 1:
            usable = len(samples) // self.device.channels * self.device.channels
            samples = samples[:usable].reshape(-1, self.device.channels).mean(axis=1).astype(np.int16)
        with self._lock:
            if self._file is None:
                return (None, 1)  # paComplete
            if self.lazy and not self._heard:
                if not samples.any():
                    return (None, 0)  # still silence: nothing to write yet
                self._heard = True
            # A loopback stream may deliver nothing while the output is silent, so wall-clock time is the
            # reference: whatever is missing before this buffer was silence.
            missing = int((now - self.start) * self.device.rate) - frame_count - self.frames
            if missing > self.device.rate * GAP_TOLERANCE_S:
                self._write_silence(missing)
            self._file.write(samples.tobytes())
            self.frames += len(samples)
            self.level = float(np.abs(samples.astype(np.int32)).max()) / 32768 if len(samples) else 0.0
            self.peak = max(self.peak, self.level)
        return (None, 0)  # paContinue

    def _write_silence(self, frames: int) -> None:
        chunk = self.device.rate  # one second at a time keeps memory small after long silences
        while frames > 0:
            n = min(frames, chunk)
            self._file.write(bytes(n * 2))
            self.frames += n
            frames -= n

    def close(self, elapsed: float) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        with self._lock:
            if self._file is not None:
                short = int(elapsed * self.device.rate) - self.frames
                if short > 0 and (self.frames > 0 or self.pad_if_empty):
                    self._write_silence(short)
                self._file.close()
                self._file = None
        self.level = 0.0


class LocalRecorder:
    def __init__(self, workdir: Path, loopback: "Device | list[Device] | None", mic: Device | None):
        """loopback: the playback device to listen to, or a list of them (all are recorded at the same time and mixed;
        a Bluetooth headset, for one, plays call audio on a different device than music)."""
        loopbacks = [] if loopback is None else (list(loopback) if isinstance(loopback, (list, tuple)) else [loopback])
        if not loopbacks and mic is None:
            raise ValueError("至少要選一個錄音來源")
        self.workdir = workdir
        self.loopbacks = loopbacks
        self.loopback = loopbacks[0] if loopbacks else None
        self.mic = mic
        self.tracks: dict[str, _Track] = {}
        self.started_at: datetime | None = None
        self.ended_at: datetime | None = None
        self._t0 = 0.0
        self._elapsed = 0.0
        self._session = None
        self.recording = False

    def start(self) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._session = backend.Session()
        self._t0 = time.monotonic()
        try:
            # Open every device first (this takes a few hundred ms), then start the clock and the streams
            # together, so the recording length counts only time that was really being captured.
            sources = [("sys" if i == 0 else f"sys{i + 1}", dev) for i, dev in enumerate(self.loopbacks)] + [("mic", self.mic)]
            for key, dev in sources:
                if dev is None:
                    continue
                track = _Track(dev, self.workdir / f"{key}.raw", self._t0, pad_if_empty=key in ("sys", "mic"), lazy=key != "mic")
                self.tracks[key] = track
                track.stream = self._session.open(dev, track)
            self._t0 = time.monotonic()
            self.started_at = datetime.now()
            for track in self.tracks.values():
                track.start = self._t0
                track.stream.start()
            for track in self.tracks.values():  # a source that fails right after starting says why (macOS permission ...)
                check = getattr(track.stream, "check", None)
                if check:
                    check()
        except Exception:
            self._shutdown()
            raise
        self.recording = True

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._t0 if self.recording else self._elapsed

    @property
    def levels(self) -> dict[str, float]:
        """Current level of the other side ("sys": the loudest of all playback devices) and of the microphone."""
        out: dict[str, float] = {}
        for key, t in self.tracks.items():
            group = "mic" if key == "mic" else "sys"
            out[group] = max(out.get(group, 0.0), t.level)
        return out

    def heard(self, dead: float = 0.0002) -> dict[str, "bool | None"]:
        """Which sources have made any sound so far: "sys" (the other side, any playback device) and "mic".
        True / False; None when that source is not being recorded. A source that is dead the whole time points at a
        missing permission or a wrong device (see permissions.py)."""
        out: dict[str, "bool | None"] = {"sys": None, "mic": None}
        for key, track in self.tracks.items():
            group = "mic" if key == "mic" else "sys"
            out[group] = bool(out[group]) or track.peak > dead
        return out

    def stop(self) -> None:
        if not self.recording:
            return
        self._elapsed = time.monotonic() - self._t0
        self.recording = False
        self.ended_at = datetime.now()
        self._shutdown()

    def _shutdown(self) -> None:
        elapsed = time.monotonic() - self._t0
        # A playback device that never played anything stays an empty file. Only when NOTHING was played anywhere,
        # the first one is padded with silence, so the recording still has the length of the meeting.
        any_sound = any(t.frames > 0 for k, t in self.tracks.items() if k != "mic")
        for key, track in self.tracks.items():
            track.pad_if_empty = key == "mic" or (key == "sys" and not any_sound)
            track.close(elapsed)
        if self._session is not None:
            self._session.close()
            self._session = None

    def mix(self, out: Path, fmt: str = "mp3", split_channels: bool = False) -> Path:
        """Mix the recorded tracks into one file and delete the raw files.

        split_channels puts the microphone on the left and the other participants on the right.
        """
        if self.recording:
            raise RuntimeError("還在錄音中")
        keys = [k for k, t in self.tracks.items() if t.path.exists() and t.path.stat().st_size > 0]
        sys_keys = [k for k in keys if k != "mic"]
        loud = [k for k in sys_keys if self.tracks[k].peak > 0.001]  # -60 dB: anything above is a real sound
        if sys_keys and not loud:
            loud = sys_keys[:1]  # nothing played at all: keep one so the silence still has its full length
        keys = loud + (["mic"] if "mic" in keys else [])
        if not keys:
            raise RuntimeError("沒有錄到任何聲音")

        cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-nostdin"]
        filters = []
        for n, key in enumerate(keys):
            t = self.tracks[key]
            cmd += ["-f", "s16le", "-ar", str(t.device.rate), "-ac", "1", "-i", str(t.path)]
            filters.append(f"[{n}:a]aresample={OUT_RATE}[a{n}]")
        label = {key: f"[a{n}]" for n, key in enumerate(keys)}
        if len(loud) > 1:  # the other side was heard on several devices: add them into one input
            filters.append("".join(label[k] for k in loud) + f"amix=inputs={len(loud)}:duration=longest:normalize=0[sysall]")
            label["sys"] = "[sysall]"
        elif loud:
            label["sys"] = label[loud[0]]

        codec = CODEC_ARGS.get(fmt, [])
        if len(keys) == 1 or (len(loud) == len(keys) and not any(k == "mic" for k in keys)):
            filters.append(f"{label['sys'] if loud else label[keys[0]]}aformat=sample_fmts=s16:channel_layouts=mono[out]")
        elif split_channels:
            filters.append(f"{label['mic']}{label['sys']}join=inputs=2:channel_layout=stereo:map=0.0-FL|1.0-FR,"
                           "aformat=sample_fmts=s16[out]")
            if fmt == "mp3":
                codec = ["-c:a", "libmp3lame", "-b:a", "96k"]
        else:
            # Plain addition (normalize=0) keeps both voices at their real level; the limiter catches clipping.
            filters.append(f"{label['sys']}{label['mic']}amix=inputs=2:duration=longest:normalize=0,"
                           "alimiter=limit=0.97,aformat=sample_fmts=s16:channel_layouts=mono[out]")
        cmd += ["-filter_complex", ";".join(filters), "-map", "[out]", *codec, str(out)]

        out.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(cmd, capture_output=True, creationflags=no_window_flags())
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 轉檔失敗：{proc.stderr.decode(errors='replace').strip()}")
        for t in self.tracks.values():
            t.path.unlink(missing_ok=True)
        return out
