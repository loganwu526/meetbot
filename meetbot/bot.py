import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from playwright.async_api import async_playwright

from .config import Settings
from .platform_info import IS_LINUX
from .platforms import JoinError, Platform, detect_platform, normalize_url
from .recorder import Recorder, media_duration, write_fake_devices
from .uploaders import Uploader, deliver

log = logging.getLogger(__name__)

CAPTURE_JS = (Path(__file__).parent / "capture.js").read_text(encoding="utf-8")

PROFILE_SETTING = {"google_meet": "google_profile_dir", "teams": "teams_profile_dir", "zoom": "zoom_profile_dir"}


@dataclass
class BotSession:
    meeting_url: str
    bot_name: str
    start_at: datetime | None = None
    source: str = "manual"  # "manual" or a calendar source name
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    platform: str = ""
    status: str = "scheduled"  # scheduled, starting, joining, waiting, recording, finalizing, uploading, done, failed, stopped
    error: str | None = None
    joined_at: datetime | None = None
    ended_at: datetime | None = None
    end_reason: str | None = None
    output_path: Path | None = None
    upload_result: str | None = None
    upload_failed: bool = False  # the recording is saved but could not be delivered; it can be re-sent
    upload_note: str | None = None  # progress while waiting for an automatic retry
    recipients: list[str] = field(default_factory=list)  # who is mailed the transcription result (the organizer)
    organizer_name: str = ""
    meeting_key: str = ""  # the calendar meeting this recording belongs to (its mail recipients can be edited there)
    mail_to: list[str] | None = None  # recipients chosen for this recording itself; None = follow the meeting / organizer
    mail: dict | None = None  # the result mail: status sent / sending / failed / held / off, to, at, error, attempts
    remote_id: str | None = None  # the receiver's job id for this recording (lets us follow its processing)
    transcript: dict | None = None  # receiver-side progress: status queued/processing/done/failed/gone, files, ...
    created_at: datetime = field(default_factory=datetime.now)
    duration: float | None = None  # seconds of audio in the finished recording
    title: str = ""  # for recordings uploaded from the desktop recorder, which have no meeting link
    stop_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    on_change: Callable[[], None] | None = field(default=None, repr=False)

    @classmethod
    def from_dict(cls, d: dict) -> "BotSession":
        def dt(v):
            return datetime.fromisoformat(v) if v else None

        return cls(
            meeting_url=d["meeting_url"], bot_name=d["bot_name"], start_at=dt(d.get("start_at")),
            source=d.get("source", "manual"), id=d["id"], platform=d.get("platform", ""),
            status=d["status"], error=d.get("error"), joined_at=dt(d.get("joined_at")),
            ended_at=dt(d.get("ended_at")), end_reason=d.get("end_reason"),
            output_path=Path(d["output_path"]) if d.get("output_path") else None,
            upload_result=d.get("upload_result"), created_at=dt(d.get("created_at")) or datetime.now(),
            duration=d.get("duration"), title=d.get("title", ""), upload_failed=bool(d.get("upload_failed")),
            remote_id=d.get("remote_id"), transcript=d.get("transcript"),
            recipients=list(d.get("recipients") or []), organizer_name=d.get("organizer_name", ""), mail=d.get("mail"),
            meeting_key=d.get("meeting_key", ""), mail_to=d.get("mail_to"),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat(),
            "duration": self.duration,
            "title": self.title,
            "meeting_url": self.meeting_url,
            "bot_name": self.bot_name,
            "platform": self.platform,
            "source": self.source,
            "status": self.status,
            "error": self.error,
            "start_at": self.start_at.isoformat() if self.start_at else None,
            "joined_at": self.joined_at.isoformat() if self.joined_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "end_reason": self.end_reason,
            "output_path": str(self.output_path) if self.output_path else None,
            "upload_result": self.upload_result,
            "upload_failed": self.upload_failed,
            "upload_note": self.upload_note,
            "remote_id": self.remote_id,
            "transcript": self.transcript,
            "recipients": self.recipients,
            "organizer_name": self.organizer_name,
            "meeting_key": self.meeting_key,
            "mail_to": self.mail_to,
            "mail": self.mail,
        }

    def set_status(self, status: str) -> None:
        log.info("[%s] %s", self.id, status)
        self.status = status
        if self.on_change:
            self.on_change()


def parse_delays(text: str) -> list[float]:
    """"30,120,600" -> [30.0, 120.0, 600.0]; unreadable parts are skipped."""
    out = []
    for part in text.split(","):
        try:
            out.append(max(0.0, float(part)))
        except ValueError:
            continue
    return out


def delivery_meta(session: BotSession) -> dict:
    """What goes along with a recording when it is handed to the uploader."""
    meta = {
        "meeting_url": session.meeting_url,
        "platform": session.platform,
        "started_at": session.joined_at.isoformat() if session.joined_at else None,
        "ended_at": session.ended_at.isoformat() if session.ended_at else None,
    }
    if session.title or session.platform == "local":  # name the file after the meeting so it is recognisable
        stamp = (session.joined_at or session.created_at).strftime("%Y%m%d_%H%M")
        label = re.sub(r'[\\/:*?"<>|\s]+', "_", session.title).strip("_")[:60] or "桌面錄音"
        meta["filename"] = f"{stamp}_{label}"
    return meta


async def run_session(session: BotSession, settings: Settings, uploader: Uploader) -> None:
    """Join, record until the meeting ends, then finalize and upload. Never raises."""
    session.meeting_url = normalize_url(session.meeting_url)
    platform_cls = detect_platform(session.meeting_url)
    if platform_cls is None:
        session.error = "不支援的會議連結（僅支援 Google Meet、Microsoft Teams、Zoom）"
        session.set_status("failed")
        return
    session.platform = platform_cls.name

    started = datetime.now()
    workdir = settings.recordings_dir / f"{started:%Y%m%d_%H%M%S}_{session.platform}_{session.id}"
    workdir.mkdir(parents=True, exist_ok=True)
    recorder = Recorder(workdir)

    session.set_status("starting")
    try:
        await _record(session, settings, platform_cls, recorder)
    except JoinError as e:
        session.error = str(e)
    except Exception as e:
        log.exception("[%s] bot crashed", session.id)
        session.error = f"{type(e).__name__}: {e}"
    session.ended_at = datetime.now()

    try:
        session.set_status("finalizing")
        out = await recorder.finalize(workdir / f"{started:%Y%m%d_%H%M}_{session.platform}", settings.output_format)
        if out is None:
            shutil.rmtree(workdir, ignore_errors=True)
            if session.stop_event.is_set() and not session.error:
                session.set_status("stopped")
            else:
                session.error = session.error or "沒有錄到任何音訊"
                session.set_status("failed")
            return
        session.output_path = out.resolve()
        session.duration = await media_duration(out)

        session.set_status("uploading")
        await deliver(session, uploader, out, delivery_meta(session), parse_delays(settings.upload_retry_delays))
        session.set_status("stopped" if session.stop_event.is_set() else "done")
    except Exception as e:
        log.exception("[%s] finalize/upload failed", session.id)
        session.error = f"{type(e).__name__}: {e}"
        session.set_status("failed")


def effective_headless(settings: Settings) -> bool:
    """Headless when asked to, or when this Linux machine has no screen (a server): a visible browser cannot start."""
    if settings.headless:
        return True
    return IS_LINUX and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_NOT_INSTALLED = ("is not found", "Executable doesn't exist", "executable doesn't exist")


async def launch_browser(pw, user_data_dir: Path, settings: Settings, args: list[str]):
    """Start the browser the bot uses. Google Chrome if it is installed (MEETBOT_BROWSER_CHANNEL), otherwise
    Playwright's own Chromium; a screenless Linux machine runs it headless."""
    headless = effective_headless(settings)
    kwargs = dict(headless=headless, locale="en-US", viewport={"width": 1280, "height": 800}, args=args)
    channel = settings.browser_channel or None
    try:
        context = await pw.chromium.launch_persistent_context(str(user_data_dir), channel=channel, **kwargs)
    except Exception as e:
        if not any(s in str(e) for s in _NOT_INSTALLED):
            raise
        if channel:
            log.warning("browser channel %r is not installed; using Playwright's own Chromium instead", channel)
            try:
                context = await pw.chromium.launch_persistent_context(str(user_data_dir), channel=None, **kwargs)
            except Exception as e2:
                raise JoinError("找不到瀏覽器。請安裝 Google Chrome，或執行：python -m playwright install chromium") from e2
        else:
            raise JoinError("找不到瀏覽器。請執行：python -m playwright install chromium（Linux 另需 --with-deps）") from e
    if headless:
        await _hide_headless_marker(context)
    return context


async def _hide_headless_marker(context) -> None:
    """A headless browser introduces itself as "HeadlessChrome", which meeting sites may turn away: say "Chrome"."""
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        ua = await page.evaluate("navigator.userAgent")
        if "HeadlessChrome" in ua:
            session = await context.new_cdp_session(page)
            await session.send("Network.setUserAgentOverride", {"userAgent": ua.replace("HeadlessChrome", "Chrome")})
    except Exception:
        log.warning("could not adjust the headless user agent", exc_info=True)


async def _record(session: BotSession, settings: Settings, platform_cls: type[Platform], recorder: Recorder) -> None:
    fake_mic, fake_cam = write_fake_devices(settings.recordings_dir / ".devices")
    profile_src = getattr(settings, PROFILE_SETTING[platform_cls.name])
    user_data_dir = Path(tempfile.mkdtemp(prefix="meetbot_"))
    if profile_src:
        # Copy so several meetings can use the same signed-in bot account at once.
        shutil.copytree(profile_src, user_data_dir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("Singleton*", "lockfile", "*.lock"))

    try:
        async with async_playwright() as pw:
            context = await launch_browser(pw, user_data_dir, settings, [
                "--lang=en-US",
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={fake_mic.resolve()}",
                f"--use-file-for-fake-video-capture={fake_cam.resolve()}",
                "--autoplay-policy=no-user-gesture-required",
                # The bot shares the PC with whoever started it: don't play the meeting out of
                # the speakers (it would echo against that person's own meeting app).
                "--mute-audio",
            ])
            try:
                await context.expose_binding("__meetbotChunk", recorder.on_chunk)
                flags = f"window.__MEETBOT_TAP_AUDIOCONTEXT = {str(platform_cls.tap_audiocontext).lower()};\n"
                await context.add_init_script(flags + CAPTURE_JS)
                page = context.pages[0] if context.pages else await context.new_page()

                platform = platform_cls(page, session.meeting_url, session.bot_name, session.set_status)
                session.set_status("joining")
                join = asyncio.create_task(platform.join(settings.lobby_timeout))
                stop = asyncio.create_task(session.stop_event.wait())
                await asyncio.wait({join, stop}, return_when=asyncio.FIRST_COMPLETED)
                if not join.done():
                    join.cancel()
                    session.end_reason = "已手動停止（尚未進入會議）"
                    return
                stop.cancel()
                if join.exception():
                    # Keep a screenshot of where joining got stuck, for updating selectors.
                    shot = settings.recordings_dir / "debug" / f"{session.id}_{platform_cls.name}.png"
                    shot.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        await page.screenshot(path=str(shot))
                        log.info("[%s] join failed, screenshot: %s", session.id, shot)
                    except Exception:
                        pass
                join.result()  # re-raise JoinError

                session.joined_at = datetime.now()
                await platform.after_join()
                await page.evaluate("window.__meetbot.start(5000)")
                session.set_status("recording")

                session.end_reason = await _monitor(session, settings, platform, page)
                log.info("[%s] leaving: %s", session.id, session.end_reason)

                try:
                    await asyncio.wait_for(page.evaluate("window.__meetbot.stop()"), timeout=15)
                except Exception as e:
                    log.warning("[%s] could not flush recorder: %s", session.id, e)
                try:
                    await asyncio.wait_for(platform.leave(), timeout=10)
                except Exception:
                    pass
            finally:
                await context.close()
    finally:
        shutil.rmtree(user_data_dir, ignore_errors=True)


async def _monitor(session: BotSession, settings: Settings, platform: Platform, page) -> str:
    """Poll until the meeting is over; return why we're leaving."""
    joined = time.monotonic()
    last_sound = joined
    not_in_meeting_since = None

    while True:
        try:
            await asyncio.wait_for(session.stop_event.wait(), timeout=2)
            return "手動停止"
        except asyncio.TimeoutError:
            pass

        now = time.monotonic()
        if page.is_closed():
            return "瀏覽器頁面已關閉"
        if now - joined > settings.max_duration:
            return f"已達錄音時間上限（{settings.max_duration // 60} 分鐘）"

        ended = await platform.ended_reason()
        if ended:
            return f"會議已結束：{ended}"

        if await platform.in_meeting():
            not_in_meeting_since = None
        elif not_in_meeting_since is None:
            not_in_meeting_since = now
        elif now - not_in_meeting_since > 15:
            return "已不在會議中"

        try:
            info = await page.evaluate("window.__meetbot.info()")
        except Exception:
            continue  # page navigating; try again next round
        if not info["recording"]:
            log.warning("[%s] recorder not running (page reloaded?), restarting", session.id)
            await page.evaluate("window.__meetbot.start(5000)")
        if info["level"] > settings.silence_level:
            last_sound = now
        elif now - last_sound > settings.silence_timeout:
            return f"已連續 {settings.silence_timeout // 60} 分鐘沒有聲音"
