"""Where a finished recording goes. Pick one with MEETBOT_UPLOADER."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx
import imageio_ffmpeg

if TYPE_CHECKING:  # the desktop program has no pydantic: do not import the server settings at run time
    from .config import Settings

log = logging.getLogger(__name__)


class UploadResult(str):
    """The human-readable result text; `remote_id` is the receiver's job id when it gave one."""

    remote_id: str | None = None


class Uploader:
    name = "base"

    async def upload(self, path: Path, meta: dict) -> str:
        """Deliver the file; return a short human-readable result (an UploadResult if there is a job id)."""
        raise NotImplementedError

    async def check(self, remote_id: str) -> dict | None:
        """Where the receiver is with a job we sent it, or None if this destination cannot say.

        Returns {"status": queued|processing|done|failed|gone, "stage", "pct", "error", "files": [{"name", "url"}]}.
        Raises on network trouble (the caller just tries again later).
        """
        return None


class FolderUploader(Uploader):
    """Leave the file in the recordings folder (another tool picks it up from there)."""

    name = "folder"

    async def upload(self, path: Path, meta: dict) -> str:
        return f"已存檔：{path}"


class HttpUploader(Uploader):
    """multipart/form-data POST to an upload endpoint, with meeting metadata as extra form fields."""

    name = "http"

    def __init__(self, url: str, field: str, headers: dict[str, str], accept: set[str] | None = None,
                 clean_audio: bool = False):
        if not url:
            raise ValueError("MEETBOT_UPLOAD_URL is required for the http uploader")
        self.url, self.field, self.headers = url, field, headers
        self.accept = accept or set()  # file extensions the endpoint takes; empty = send as is
        self.clean_audio = clean_audio  # send a copy without long silences, evened out in loudness

    async def upload(self, path: Path, meta: dict) -> str:
        """meta["filename"] (optional) is the name the receiving site will show, without extension."""
        send, converted = path, None
        if self.clean_audio or (self.accept and path.suffix.lower() not in self.accept):
            converted = send = await _prepare_for_upload(path, self.clean_audio)
        name = (str(meta.get("filename") or "").strip() or path.stem) + send.suffix
        extra = {k: str(v) for k, v in meta.items() if v is not None and k != "filename"}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30)) as client:
                with send.open("rb") as f:
                    resp = await client.post(self.url, headers=self.headers, data=extra, files={self.field: (name, f)})
        finally:
            if converted:
                converted.unlink(missing_ok=True)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            msg = f"對方拒絕（{resp.status_code}）：{str(detail)[:200]}"
            # 4xx means this file will not be accepted however often it is sent (408/429 pass: try again later)
            raise UploadRejected(msg) if resp.status_code < 500 and resp.status_code not in (408, 429) else RuntimeError(msg)
        result = UploadResult(f"已上傳（HTTP {resp.status_code}）：{resp.text[:200]}")
        try:
            job_id = resp.json().get("job_id") or resp.json().get("id")
            result.remote_id = str(job_id) if job_id else None
        except (ValueError, AttributeError):
            pass
        return result

    async def check(self, remote_id: str) -> dict | None:
        """Ask the receiving site (…/api/jobs/{id}) how far along its processing is."""
        base = self.url.rstrip("/")
        async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10)) as client:
            resp = await client.get(f"{base}/{remote_id}", headers=self.headers)
        if resp.status_code == 404:
            return {"status": "gone", "stage": None, "pct": None, "error": "對方網站上找不到這筆工作（可能被刪除了）", "files": []}
        resp.raise_for_status()
        job = resp.json()
        raw = str(job.get("status") or "")
        status = {"pending": "queued", "processing": "processing", "done": "done"}.get(raw, "failed")
        files = []
        for key, label in (("result_docx", "Word"), ("result_txt", "文字檔")):
            if job.get(key):
                files.append({"name": job[key], "label": label, "url": f"{base}/{remote_id}/download/{quote(job[key])}"})
        error = job.get("error_message")
        if status == "failed" and not error:
            error = "已取消" if raw == "cancelled" else f"對方回報狀態：{raw or '未知'}"
        return {"status": status, "stage": job.get("stage"), "pct": job.get("progress_pct"),
                "error": error if status == "failed" else None, "files": files if status == "done" else []}


class UploadRejected(RuntimeError):
    """The receiver refused the file for good; retrying would not help."""


async def deliver(session, uploader: "Uploader", path: Path, meta: dict, delays: list[float]) -> None:
    """Upload with automatic retries and record the outcome on the session.

    Success: upload_result set, upload_failed False, error cleared. Failure: upload_failed True and
    error says why; the recording itself is untouched. Never raises. While waiting for a retry,
    session.upload_note says when the next attempt is.
    """
    attempts = len(delays) + 1
    for n in range(1, attempts + 1):
        try:
            session.upload_result = await uploader.upload(path, meta)
            session.upload_failed, session.upload_note, session.error = False, None, None
            session.remote_id = getattr(session.upload_result, "remote_id", None)
            # A job id means the receiver can tell us later how it is going: the manager keeps asking.
            session.transcript = {"status": "queued", "stage": None, "pct": None, "error": None, "files": [],
                                  "started_at": datetime.now().isoformat(timespec="seconds"), "done_at": None} if session.remote_id else None
            return
        except UploadRejected as e:
            reason, retry = str(e), False
        except Exception as e:
            log.warning("[%s] upload attempt %d/%d failed: %s", session.id, n, attempts, e)
            reason, retry = (str(e) or type(e).__name__), n < attempts
        if not retry:
            session.upload_failed, session.upload_note = True, None
            session.error = f"錄音已存檔，但上傳失敗：{reason}" + ("" if n == 1 else f"（已嘗試 {n} 次）")
            return
        wait = delays[n - 1]
        session.upload_note = f"上傳失敗（{reason}），{wait:g} 秒後自動重試（第 {n + 1}/{attempts} 次）"
        if session.on_change:
            session.on_change()
        await asyncio.sleep(wait)


# Speech recognisers misbehave on long stretches of digital silence (a recording is padded with them whenever
# nobody makes a sound): they invent text such as "please subscribe to my channel", fall into repeating it and
# never recover, so a whole meeting comes back as nonsense. Cut every pause longer than 1.5 s (keeping 0.4 s of it)
# and even out the loudness for the copy that is sent; the file on disk keeps its true length.
CLEAN_FILTER = ("silenceremove=start_periods=1:start_threshold=-50dB:start_duration=0.3:"
                "stop_periods=-1:stop_threshold=-50dB:stop_duration=1.5:stop_silence=0.4,"
                "loudnorm=I=-18:TP=-2:LRA=11")
MIN_USEFUL_BYTES = 4096  # a cleaned file smaller than this means there was nothing to keep


async def _ffmpeg_m4a(path: Path, out: Path, audio_filter: str | None) -> None:
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-nostdin", "-i", str(path), "-vn"]
    if audio_filter:
        cmd += ["-af", audio_filter]
    proc = await asyncio.create_subprocess_exec(*cmd, "-c:a", "aac", "-b:a", "64k", str(out), stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"轉成 m4a 失敗：{err.decode(errors='replace').strip()[:200]}")


async def _prepare_for_upload(path: Path, clean: bool) -> Path:
    """An m4a copy next to the original, in the shape the receiver wants (keeps its channels)."""
    out = path.with_name(path.stem + ".upload.m4a")
    if clean:
        await _ffmpeg_m4a(path, out, CLEAN_FILTER)
        if out.stat().st_size >= MIN_USEFUL_BYTES:
            return out
        log.warning("%s: nothing left after removing silence; sending it unprocessed", path.name)
    await _ffmpeg_m4a(path, out, None)
    return out


def get_uploader(settings: Settings) -> Uploader:
    if settings.uploader == "folder":
        return FolderUploader()
    if settings.uploader == "http":
        accept = {e.strip().lower() for e in settings.upload_accept.split(",") if e.strip()}
        return HttpUploader(settings.upload_url, settings.upload_field, json.loads(settings.upload_headers), accept,
                            settings.upload_clean_audio)
    raise ValueError(f"unknown uploader: {settings.uploader}")
