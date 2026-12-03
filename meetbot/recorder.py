import asyncio
import base64
import re
import shutil
import wave
from pathlib import Path

import imageio_ffmpeg


class Recorder:
    """Receives MediaRecorder chunks from the page and writes them to segment files.

    A new segment starts whenever the page restarts its MediaRecorder (e.g. after a reload),
    because two WebM streams cannot simply be appended. Segments are joined in finalize().
    """

    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.segments: list[Path] = []
        self._segment_id: int | None = None
        self._fh = None
        self.bytes_written = 0

    def on_chunk(self, _source, segment: int, b64: str) -> None:
        if segment != self._segment_id:
            self._close_segment()
            self._segment_id = segment
            path = self.workdir / f"part{len(self.segments):03d}.webm"
            self.segments.append(path)
            self._fh = path.open("wb")
        data = base64.b64decode(b64)
        self._fh.write(data)
        self._fh.flush()
        self.bytes_written += len(data)

    def _close_segment(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None

    async def finalize(self, out_base: Path, fmt: str) -> Path | None:
        """Join all segments into out_base.<fmt>. Returns None if nothing was recorded."""
        self._close_segment()
        segments = [p for p in self.segments if p.exists() and p.stat().st_size > 0]
        if not segments:
            return None
        out = out_base.with_suffix(f".{fmt}")
        if fmt == "webm" and len(segments) == 1:
            shutil.move(segments[0], out)
            return out

        cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error"]
        for p in segments:
            cmd += ["-i", str(p)]
        inputs = "".join(f"[{i}:a]" for i in range(len(segments)))
        # Convert to 16-bit mono before encoding: meeting audio is mostly near-silence, and the tiny
        # (denormal) float samples make encoders like libmp3lame run ~100x slower.
        graph = f"{inputs}concat=n={len(segments)}:v=0:a=1,aformat=sample_fmts=s16:channel_layouts=mono[a]"
        cmd += ["-nostdin", "-filter_complex", graph, "-map", "[a]"]
        cmd += CODEC_ARGS.get(fmt, [])
        cmd.append(str(out))
        proc = await asyncio.create_subprocess_exec(*cmd, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {err.decode(errors='replace').strip()}")
        for p in segments:
            p.unlink()
        return out


CODEC_ARGS = {
    "mp3": ["-c:a", "libmp3lame", "-b:a", "64k"],
    "m4a": ["-c:a", "aac", "-b:a", "64k"],
    "wav": ["-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1"],
    "webm": ["-c:a", "libopus", "-b:a", "64k"],
}


async def media_duration(path: Path) -> float:
    """Duration in seconds. Reads the file header; falls back to decoding when there is none (raw webm)."""

    async def ffmpeg_stderr(*extra: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-i", str(path), *extra,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        return err.decode(errors="replace")

    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", await ffmpeg_stderr())
    if m is None:
        # Progress lines look like "... time=00:01:02.34 ..."; the last one is the total.
        times = re.findall(r"time=(\d+):(\d+):([\d.]+)", await ffmpeg_stderr("-f", "null", "-"))
        if not times:
            return 0.0
        m = times[-1]
    h, mi, s = (m.groups() if hasattr(m, "groups") else m)
    return int(h) * 3600 + int(mi) * 60 + float(s)


def write_fake_devices(directory: Path) -> tuple[Path, Path]:
    """Silent microphone and black camera files for Chrome's fake capture devices.

    The bot never speaks or shows video; these keep platforms that insist on a device happy
    without the default fake beep tone or test pattern leaking into the meeting.
    """
    directory.mkdir(parents=True, exist_ok=True)
    wav_path = directory / "silence.wav"
    if not wav_path.exists():
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)

    y4m_path = directory / "black.y4m"
    if not y4m_path.exists():
        width, height = 320, 180
        frame = b"FRAME\n" + bytes([16]) * (width * height) + bytes([128]) * (width * height // 2)
        with y4m_path.open("wb") as f:
            f.write(f"YUV4MPEG2 W{width} H{height} F15:1 Ip A1:1 C420jpeg\n".encode())
            f.write(frame)
    return wav_path, y4m_path
