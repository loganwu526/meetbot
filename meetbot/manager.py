import asyncio
import json
import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from .bot import BotSession, delivery_meta, parse_delays, run_session
from .config import Settings
from .mailer import MailError, Mailer
from .platforms import detect_platform, normalize_url
from .recorder import media_duration
from .uploaders import FolderUploader, deliver, get_uploader

log = logging.getLogger(__name__)

ACTIVE = {"scheduled", "starting", "joining", "waiting", "recording", "finalizing", "uploading"}


class BotManager:
    """Keeps track of bot sessions and runs them with a concurrency limit (calendars live in calendars.py).

    Sessions are saved to recordings/sessions.json so the history survives restarts; meetings that
    were only scheduled (not yet started) are picked up again.
    """

    def __init__(self, settings: Settings, persist: bool = True):
        self.settings = settings
        self.uploader = get_uploader(settings)
        self.mailer = Mailer(settings)
        self.mail_overrides: dict[str, dict] = {}  # calendar meeting key -> {"to": [...], "at": iso}; owned by CalendarService
        self.sessions: dict[str, BotSession] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._mail_tasks: dict[str, asyncio.Task] = {}
        self._slots = asyncio.Semaphore(settings.max_concurrent)
        self._state_file = settings.recordings_dir / "sessions.json" if persist else None
        if self._state_file:
            self._load()

    # ---- persistence ---------------------------------------------------------------------

    def _save(self) -> None:
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps([s.to_dict() for s in self.sessions.values()], ensure_ascii=False, indent=1),
                           encoding="utf-8")
            os.replace(tmp, self._state_file)
        except OSError:
            log.exception("could not save %s", self._state_file)

    def _load(self) -> None:
        if not self._state_file.exists():
            return
        try:
            items = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.exception("could not read %s", self._state_file)
            return
        for d in items:
            try:
                s = BotSession.from_dict(d)
            except (KeyError, ValueError):
                log.warning("skipping unreadable session entry: %r", d)
                continue
            s.on_change = self._save
            self.sessions[s.id] = s
            if s.mail and s.mail.get("status") == "sending":  # cut short by a restart: the user can re-send it
                s.mail.update(status="failed", error="服務重新啟動時寄信中斷，可以按「重寄」")
            if s.status not in ACTIVE:
                continue
            if s.status == "scheduled" and s.start_at and s.start_at > datetime.now(s.start_at.tzinfo):
                self._tasks[s.id] = asyncio.create_task(self._run(s))
            elif s.status == "uploading" and s.output_path and s.output_path.exists():
                # The recording is safe on disk; only the hand-over was cut short, so it can be re-sent.
                s.status, s.upload_failed, s.upload_note = "done", True, None
                s.error = "服務重新啟動時上傳中斷，錄音已存檔，可以按「重送」"
            else:
                was_scheduled = s.status == "scheduled"
                s.status = "failed"
                s.error = "服務重新啟動時已超過預約時間" if was_scheduled else "服務重新啟動，這場會議的錄音已中斷"
                s.ended_at = s.ended_at or datetime.now()
        self._save()

    # ---- sessions ------------------------------------------------------------------------

    def submit(self, meeting_url: str, bot_name: str | None = None, start_at: datetime | None = None,
               source: str = "manual", title: str = "", recipients: list[str] | None = None,
               organizer_name: str = "", meeting_key: str = "") -> BotSession:
        meeting_url = normalize_url(meeting_url)
        platform = detect_platform(meeting_url)
        session = BotSession(meeting_url=meeting_url, bot_name=bot_name or self.settings.bot_name,
                             start_at=start_at, source=source, platform=platform.name if platform else "",
                             title=title, recipients=list(recipients or []), organizer_name=organizer_name,
                             meeting_key=meeting_key)
        session.on_change = self._save
        self.sessions[session.id] = session
        self._save()
        self._tasks[session.id] = asyncio.create_task(self._run(session))
        return session

    async def add_local(self, path: Path, title: str, started_at: datetime | None, ended_at: datetime | None,
                        session_id: str, recipients: list[str] | None = None, organizer_name: str = "",
                        meeting_key: str = "") -> BotSession:
        """Register a recording that came from the desktop recorder instead of a bot. Raises ValueError if unreadable."""
        duration = await media_duration(path)
        if not duration:
            raise ValueError("無法讀取這個音訊檔")
        session = BotSession(
            meeting_url="", bot_name="", id=session_id, platform="local", source="desktop", status="done",
            title=title, joined_at=started_at, ended_at=ended_at, output_path=path.resolve(), duration=duration,
            recipients=list(recipients or []), organizer_name=organizer_name, meeting_key=meeting_key,
        )
        session.on_change = self._save
        self.sessions[session.id] = session
        if not isinstance(self.uploader, FolderUploader):
            session.set_status("uploading")
            self._tasks[session.id] = asyncio.create_task(self._forward(session))
        else:
            self._save()
        return session

    async def _forward(self, session: BotSession) -> None:
        """Send a saved recording to the configured destination (retrying); the recording stays either way."""
        await deliver(session, self.uploader, session.output_path, delivery_meta(session),
                      parse_delays(self.settings.upload_retry_delays))
        if not session.upload_failed:
            session.mail = None  # a new job at the receiver: its result is mailed when it is ready
        # (If shutdown cancels us mid-way the status stays "uploading" and _load turns it into a re-sendable one.)
        session.set_status("done")

    # ---- following the receiver's processing ----------------------------------------------

    TRACK_GIVE_UP = timedelta(hours=48)

    def start_tracking(self) -> None:
        self._track_task = asyncio.create_task(self._track_loop())

    async def _track_loop(self) -> None:
        while True:
            try:
                await self.track_once()
            except Exception:
                log.exception("following the transcription failed")
            await asyncio.sleep(self.settings.transcript_poll_seconds)

    async def track_once(self) -> None:
        """Ask the receiver about every recording it has not finished yet."""
        for s in list(self.sessions.values()):
            t = s.transcript
            if not s.remote_id or not t or t.get("status") in ("done", "failed", "gone"):
                continue
            now = datetime.now()
            if now - datetime.fromisoformat(t["started_at"]) > self.TRACK_GIVE_UP:
                t.update(status="failed", error="超過 48 小時還沒有結果，不再追蹤", done_at=now.isoformat(timespec="seconds"))
                self._save()
                continue
            try:
                info = await self.uploader.check(s.remote_id)
            except Exception as e:  # receiver unreachable for the moment: keep the last known state, try again
                note = f"暫時查不到轉錄進度（{type(e).__name__}），會再試"
                if t.get("note") != note:
                    t["note"] = note
                    self._save()
                continue
            if info is None:  # this destination cannot report back
                s.transcript = None
                self._save()
                continue
            new = {**info, "note": None}
            if info["status"] in ("done", "failed", "gone"):
                new["done_at"] = now.isoformat(timespec="seconds")
            if any(t.get(k) != v for k, v in new.items()):
                t.update(new)
                self._save()
                if new["status"] == "done" and s.mail is None:
                    self._start_mail(s)  # the result is ready: tell the organizer

    # ---- mailing the result ----------------------------------------------------------------

    EMPTY_SUMMARY_MARKERS = ("無法產出有效的會議摘要", "未包含任何實際")  # what the receiver writes about an empty transcript

    def _mail_choice(self, s: BotSession) -> tuple[list[str], str]:
        """(wanted recipients, where that came from): this recording's own list, else the meeting's, else the organizer."""
        if s.mail_to is not None:
            return list(s.mail_to), "recording"
        override = self.mail_overrides.get(s.meeting_key) if s.meeting_key else None
        if override is not None:
            return list(override.get("to", [])), "meeting"
        if s.recipients:
            return list(s.recipients), "organizer"
        default = self.settings.mail_default_to.strip()
        return ([default], "default") if default else ([], "none")

    def _mail_to(self, s: BotSession) -> list[str]:
        return self._mail_choice(s)[0]

    def mail_recipients(self, s: BotSession) -> dict:
        """Who this recording's result goes to: {"to": [...able to receive], "blocked": [...outside the allowed
        domains], "source": recording | meeting | organizer | default | none}."""
        wanted, source = self._mail_choice(s)
        allowed, blocked = self._split_by_domain(wanted)
        return {"to": allowed, "blocked": blocked, "source": source}

    def set_session_recipients(self, session_id: str, to: list[str] | None) -> BotSession:
        """Choose who gets this recording's result (None = back to the meeting's / organizer's). Raises KeyError."""
        s = self.sessions.get(session_id)
        if s is None:
            raise KeyError(session_id)
        s.mail_to = None if to is None else list(to)
        self._save()
        return s

    def _split_by_domain(self, addresses: list[str]) -> tuple[list[str], list[str]]:
        """(allowed, blocked) according to MEETBOT_MAIL_ALLOWED_DOMAINS. Exact domain match, case-insensitive."""
        domains = {d.strip().lower().lstrip("@") for d in self.settings.mail_allowed_domains.split(",") if d.strip()}
        if not domains:
            return list(addresses), []
        allowed = [a for a in addresses if a.rsplit("@", 1)[-1].strip().lower() in domains]
        return allowed, [a for a in addresses if a not in allowed]

    def _start_mail(self, s: BotSession) -> None:
        """Mail the finished transcript to the organizer (once; see resend_mail for another go)."""
        wanted = self._mail_to(s)
        if not wanted:
            return
        to, blocked = self._split_by_domain(wanted)
        if not to:
            domains = self.settings.mail_allowed_domains.strip()
            s.mail = {"status": "held", "to": blocked, "attempts": 0, "at": None,
                      "error": f"召集人的 email 不在允許寄送的網域（{domains}），所以沒有寄信"}
            self._save()
            return
        if not self.mailer.enabled:
            s.mail = {"status": "off", "to": to, "attempts": 0, "at": None, "error": f"{self.mailer.problem}，所以沒有寄信"}
            self._save()
            return
        s.mail = {"status": "sending", "to": to, "attempts": 0, "at": None, "error": None, "skipped": blocked}
        self._save()
        self._mail_tasks[s.id] = asyncio.create_task(self._send_mail(s))

    async def _fetch_result(self, s: BotSession) -> tuple[str, list[tuple[str, bytes, str]]]:
        """(summary text, attachments) from the receiver's result files."""
        files = (s.transcript or {}).get("files") or []
        if not files:
            raise RuntimeError("轉錄網站沒有提供結果檔")
        summary, attachments = "", []
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15)) as client:
            for f in files:
                resp = await client.get(f["url"])
                resp.raise_for_status()
                name = f["name"]
                if name.lower().endswith(".txt"):
                    summary = resp.content.decode("utf-8", errors="replace")
                    mime = "text/plain"
                else:
                    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document" \
                        if name.lower().endswith(".docx") else "application/octet-stream"
                attachments.append((name, resp.content, mime))
        return summary, attachments

    async def _send_mail(self, s: BotSession) -> None:
        delays = parse_delays(self.settings.upload_retry_delays)
        attempts = len(delays) + 1
        mail = s.mail
        for n in range(1, attempts + 1):
            mail["attempts"] = n
            try:
                summary, attachments = await self._fetch_result(s)
                if any(k in summary for k in self.EMPTY_SUMMARY_MARKERS):
                    mail.update(status="held", error="轉錄結果是空的（模型沒聽到有效內容），所以沒有寄出。可以按「重新轉錄」，成功後會再寄。")
                    self._save()
                    return
                title = s.title or "會議"
                body = (f"{s.organizer_name or '您'}好，\n\n以下是 MeetBot 自動錄音並轉錄「{title}」的會議摘要。"
                        "內容由 AI 產生，請確認、整理後再轉寄給與會者。完整檔案請見附件。\n\n"
                        f"{'-' * 40}\n{summary.strip()}\n{'-' * 40}\n\n（這封信由 MeetBot 自動寄出）")
                await self.mailer.send(mail["to"], f"{self.settings.mail_subject_prefix}{title}", body, attachments)
                mail.update(status="sent", error=None, at=datetime.now().isoformat(timespec="seconds"))
                self._save()
                return
            except MailError as e:
                reason, retry = str(e), not e.permanent
            except Exception as e:
                reason, retry = f"{type(e).__name__}: {e}", True
            log.warning("[%s] mail attempt %d/%d failed: %s", s.id, n, attempts, reason)
            if not retry or n == attempts:
                mail.update(status="failed", error=reason + ("" if n == 1 else f"（已嘗試 {n} 次）"))
                self._save()
                return
            mail["error"] = f"寄信失敗（{reason}），{delays[n - 1]:g} 秒後重試"
            self._save()
            await asyncio.sleep(delays[n - 1])

    def resend_mail(self, session_id: str) -> BotSession:
        """Send the result mail again (after it failed or was held, or because the organizer asked). Raises KeyError / RuntimeError."""
        s = self.sessions.get(session_id)
        if s is None:
            raise KeyError(session_id)
        if not self._mail_to(s):
            raise RuntimeError("這筆錄音沒有收件者（行事曆上找不到召集人的 email）")
        if not self._split_by_domain(self._mail_to(s))[0]:
            raise RuntimeError(f"召集人的 email 不在允許寄送的網域（{self.settings.mail_allowed_domains.strip()}）")
        if not s.transcript or s.transcript.get("status") != "done":
            raise RuntimeError("轉錄還沒完成，完成後才能寄")
        if s.mail and s.mail.get("status") == "sending":
            raise RuntimeError("正在寄信中")
        if not self.mailer.enabled:
            raise RuntimeError(f"{self.mailer.problem}")
        self._start_mail(s)
        return s

    def resend(self, session_id: str, force: bool = False) -> BotSession:
        """Deliver a recording again. Normally only after a failed upload; `force` also re-sends one that was
        delivered (e.g. to get a better transcript), which makes a second job at the receiver. Raises KeyError / RuntimeError."""
        session = self.sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session.status in ACTIVE:
            raise RuntimeError("這筆錄音正在處理中")
        if isinstance(self.uploader, FolderUploader):
            raise RuntimeError("目前沒有設定上傳目的地（MEETBOT_UPLOADER）")
        if not session.upload_failed and not force:
            raise RuntimeError("這筆錄音已經上傳成功，不需要重送")
        if not session.output_path or not session.output_path.exists():
            raise RuntimeError("找不到錄音檔")
        session.error = None
        session.set_status("uploading")
        self._tasks[session.id] = asyncio.create_task(self._forward(session))
        return session

    async def _run(self, session: BotSession) -> None:
        if session.start_at:
            delay = (session.start_at - datetime.now(session.start_at.tzinfo)).total_seconds()
            if delay > 0:
                try:
                    await asyncio.wait_for(session.stop_event.wait(), timeout=delay)
                    session.set_status("stopped")
                    return
                except asyncio.TimeoutError:
                    pass
        async with self._slots:
            if session.stop_event.is_set():
                session.set_status("stopped")
                return
            await run_session(session, self.settings, self.uploader)

    def stop(self, session_id: str) -> BotSession | None:
        session = self.sessions.get(session_id)
        if session:
            session.stop_event.set()
        return session

    def delete(self, session_id: str) -> None:
        """Remove a finished session and its recording. Raises KeyError / RuntimeError."""
        session = self.sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session.status in ACTIVE:
            raise RuntimeError("會議進行中，請先停止")
        if session.output_path:
            folder = session.output_path.parent.resolve()
            root = self.settings.recordings_dir.resolve()
            if folder != root and folder.is_relative_to(root):
                shutil.rmtree(folder, ignore_errors=True)
        for shot in (self.settings.recordings_dir / "debug").glob(f"{session_id}_*.png"):
            shot.unlink(missing_ok=True)
        mail_task = self._mail_tasks.pop(session_id, None)
        if mail_task:
            mail_task.cancel()
        del self.sessions[session_id]
        self._tasks.pop(session_id, None)
        self._save()

    def list_sessions(self) -> list[BotSession]:
        """Newest first."""
        return sorted(self.sessions.values(), key=lambda s: s.created_at, reverse=True)

    async def shutdown(self) -> None:
        if getattr(self, "_track_task", None):
            self._track_task.cancel()
        for task in self._mail_tasks.values():
            task.cancel()  # a mail cut short this way shows up as re-sendable after the next start
        for s in self.sessions.values():
            task = self._tasks.get(s.id)
            if s.status == "scheduled" and task:
                task.cancel()  # stays "scheduled" in the saved state and resumes on the next start
            elif s.status == "uploading" and task:
                task.cancel()  # recording is on disk; on the next start it shows up as re-sendable
            else:
                s.stop_event.set()
        if self._tasks:
            await asyncio.wait(self._tasks.values(), timeout=60)
