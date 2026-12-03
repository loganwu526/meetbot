import asyncio
import hmac
import logging
import mimetypes
import re
import secrets
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .calendars import CalendarError, CalendarService
from .config import settings
from .mailer import parse_addresses
from .platform_info import IS_WINDOWS
from .manager import BotManager
from .platforms import detect_platform, normalize_url

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
COOKIE = "meetbot_session"
PUBLIC_PATHS = {"/login", "/api/login"}
NO_STORE = {"Cache-Control": "no-store"}


class JoinRequest(BaseModel):
    meeting_url: str
    bot_name: str | None = None
    start_at: datetime | None = None  # omit to join now


class LoginRequest(BaseModel):
    password: str


class SourceCreate(BaseModel):
    name: str
    url: str = ""  # not needed for kind "outlook"
    kind: str = "ics"  # "ics" or "outlook"
    mode: str = "manual"
    keyword: str = ""


class SourceUpdate(BaseModel):
    name: str | None = None
    mode: str | None = None
    keyword: str | None = None
    enabled: bool | None = None


class OverrideRequest(BaseModel):
    record: bool | None  # null = follow the calendar's rule again


class DesktopRequest(BaseModel):
    on: bool


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.manager = BotManager(settings)
    app.state.calendar = CalendarService(settings, app.state.manager)
    app.state.tokens = set()
    if not settings.web_password and settings.host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("網頁介面對外開放（%s）但沒有設定 MEETBOT_WEB_PASSWORD，任何連得到的人都能操作機器人", settings.host)
    await app.state.calendar.start()
    app.state.manager.start_tracking()
    yield
    await app.state.calendar.stop()
    await app.state.manager.shutdown()


app = FastAPI(title="Meeting Recorder Bot", lifespan=lifespan)


def manager() -> BotManager:
    return app.state.manager


def calendar() -> CalendarService:
    return app.state.calendar


def is_authed(request: Request) -> bool:
    if not settings.web_password:
        return True
    token = request.cookies.get(COOKIE)
    return bool(token) and token in request.app.state.tokens


@app.middleware("http")
async def require_login(request: Request, call_next):
    if request.url.path in PUBLIC_PATHS or is_authed(request):
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "請先登入"}, status_code=401)
    return RedirectResponse("/login")


# ---- pages ---------------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html", headers=NO_STORE)


@app.get("/login")
async def login_page(request: Request):
    if is_authed(request):
        return RedirectResponse("/")
    return FileResponse(WEB_DIR / "login.html", headers=NO_STORE)


# ---- auth ----------------------------------------------------------------------------------

@app.post("/api/login")
async def login(req: LoginRequest):
    if not settings.web_password:
        return {"ok": True}
    if not hmac.compare_digest(req.password.encode(), settings.web_password.encode()):
        await asyncio.sleep(1)  # slows down password guessing
        raise HTTPException(401, "密碼不正確")
    token = secrets.token_urlsafe(32)
    app.state.tokens.add(token)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=30 * 24 * 3600)
    return resp


@app.post("/api/logout")
async def logout(request: Request):
    request.app.state.tokens.discard(request.cookies.get(COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE)
    return resp


@app.get("/api/config")
async def get_config():
    return {
        "auth": bool(settings.web_password),
        "bot_name": settings.bot_name,
        "uploader": settings.uploader,
        "mail_enabled": manager().mailer.enabled,
        "outlook_supported": IS_WINDOWS,
        "mail_allowed_domains": [d.strip().lower().lstrip("@") for d in settings.mail_allowed_domains.split(",") if d.strip()],
        "output_format": settings.output_format,
        "max_concurrent": settings.max_concurrent,
    }


# ---- bots ----------------------------------------------------------------------------------

@app.post("/api/bots")
async def create_bot(req: JoinRequest):
    if detect_platform(normalize_url(req.meeting_url)) is None:
        raise HTTPException(400, "不支援的會議連結（僅支援 Google Meet、Microsoft Teams、Zoom）")
    return manager().submit(req.meeting_url, req.bot_name or None, req.start_at).to_dict()


def _session_dict(s) -> dict:
    d = s.to_dict()
    d["mail_recipients"] = manager().mail_recipients(s)  # who the result goes to, and who is left out by the domain limit
    return d


@app.get("/api/bots")
async def list_bots():
    return [_session_dict(s) for s in manager().list_sessions()]


class MailToRequest(BaseModel):
    to: list[str] | str | None = None  # addresses (a list, or one text separated by commas / spaces); null = default


def _parse_recipients(req: MailToRequest) -> list[str] | None:
    if req.to is None:
        return None
    try:
        return parse_addresses(req.to)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.put("/api/bots/{session_id}/recipients")
async def set_bot_recipients(session_id: str, req: MailToRequest):
    """Who gets this recording's result by mail (null = the meeting's / organizer's again, [] = nobody)."""
    to = _parse_recipients(req)
    try:
        session = manager().set_session_recipients(session_id, to)
    except KeyError:
        raise HTTPException(404, "找不到這筆錄音")
    return _session_dict(session)


@app.post("/api/bots/{session_id}/stop")
async def stop_bot(session_id: str):
    session = manager().stop(session_id)
    if not session:
        raise HTTPException(404, "找不到這場會議")
    return session.to_dict()


@app.post("/api/bots/{session_id}/resend")
async def resend_bot(session_id: str, force: bool = False):
    """Try again to hand a saved recording to the transcription site (after a failed upload; `force` = even if it
    went through, e.g. to transcribe it again)."""
    try:
        session = manager().resend(session_id, force)
    except KeyError:
        raise HTTPException(404, "找不到這筆錄音")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return session.to_dict()


@app.post("/api/bots/{session_id}/mail")
async def resend_mail(session_id: str):
    """Mail the transcription result to the meeting's organizer (again)."""
    try:
        session = manager().resend_mail(session_id)
    except KeyError:
        raise HTTPException(404, "找不到這筆錄音")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return session.to_dict()


@app.delete("/api/bots/{session_id}")
async def delete_bot(session_id: str):
    try:
        manager().delete(session_id)
    except KeyError:
        raise HTTPException(404, "找不到這場會議")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


# ---- calendars -----------------------------------------------------------------------------

@app.get("/api/calendars")
async def list_calendars():
    return {"sources": [s.public() for s in calendar().sources.values()]}


@app.post("/api/calendars")
async def add_calendar(req: SourceCreate):
    try:
        source = await calendar().add_source(req.name, req.url, req.mode, req.keyword, req.kind)
    except CalendarError as e:
        raise HTTPException(400, str(e))
    return source.public()


@app.post("/api/calendars/sync")
async def sync_calendars():
    await calendar().sync_now()
    return {"sources": [s.public() for s in calendar().sources.values()]}


@app.patch("/api/calendars/{source_id}")
async def update_calendar(source_id: str, req: SourceUpdate):
    try:
        return calendar().update_source(source_id, req.name, req.mode, req.keyword, req.enabled).public()
    except KeyError:
        raise HTTPException(404, "找不到這個行事曆")
    except CalendarError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/calendars/{source_id}")
async def delete_calendar(source_id: str):
    try:
        calendar().delete_source(source_id)
    except KeyError:
        raise HTTPException(404, "找不到這個行事曆")
    return {"ok": True}


@app.get("/api/calendar/events")
async def calendar_events():
    return [m.to_dict() for m in calendar().meetings()]


@app.put("/api/calendar/events/{key}")
async def set_event_override(key: str, req: OverrideRequest):
    try:
        return calendar().set_override(key, req.record).to_dict()
    except KeyError:
        raise HTTPException(404, "找不到這場會議（可能已經結束，或行事曆剛更新）")
    except CalendarError as e:
        raise HTTPException(400, str(e))


@app.put("/api/calendar/events/{key}/mail")
async def set_event_mail(key: str, req: MailToRequest):
    """Who is mailed this meeting's transcription (null = the organizer again, [] = nobody)."""
    to = _parse_recipients(req)
    try:
        return calendar().set_mail_to(key, to).to_dict()
    except KeyError:
        raise HTTPException(404, "找不到這場會議（可能已經結束，或行事曆剛更新）")


@app.put("/api/calendar/events/{key}/desktop")
async def set_event_desktop(key: str, req: DesktopRequest):
    try:
        return calendar().set_desktop(key, req.on).to_dict()
    except KeyError:
        raise HTTPException(404, "找不到這場會議（可能已經結束，或行事曆剛更新）")


# ---- uploads -------------------------------------------------------------------------------

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".webm", ".ogg", ".opus", ".aac", ".flac", ".mp4"}


def _save_upload(src, dest: Path) -> None:
    with dest.open("wb") as out:
        shutil.copyfileobj(src, out, 1024 * 1024)


@app.post("/api/uploads")
async def upload_recording(file: UploadFile = File(...), title: str = Form(""),
                           started_at: str = Form(""), ended_at: str = Form(""),
                           organizer_email: str = Form(""), organizer_name: str = Form(""),
                           meeting_key: str = Form("")):
    """A recording made elsewhere (the desktop recorder); it shows up in the history like a bot's.

    organizer_email (optional) is who gets the transcription result by mail."""
    organizer_email = organizer_email.strip()
    if organizer_email and not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", organizer_email):
        raise HTTPException(400, f"收件者 email 格式不正確：{organizer_email}")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_EXTENSIONS:
        raise HTTPException(400, f"不支援的檔案格式：{ext or '（沒有副檔名）'}")
    try:
        started = datetime.fromisoformat(started_at) if started_at else None
        ended = datetime.fromisoformat(ended_at) if ended_at else None
    except ValueError:
        raise HTTPException(400, "時間格式錯誤，請用 ISO 格式")

    session_id = uuid.uuid4().hex[:8]
    now = datetime.now()
    folder = settings.recordings_dir / f"{now:%Y%m%d_%H%M%S}_local_{session_id}"
    dest = folder / f"{now:%Y%m%d_%H%M}_local{ext}"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        await run_in_threadpool(_save_upload, file.file, dest)
        session = await manager().add_local(dest, title.strip()[:100], started, ended, session_id,
                                            [organizer_email] if organizer_email else [], organizer_name.strip()[:80],
                                            meeting_key.strip()[:32])
    except ValueError as e:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(400, str(e))
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return session.to_dict()


@app.get("/api/bots/{session_id}/recording")
async def download_recording(session_id: str, download: bool = False):
    session = manager().sessions.get(session_id)
    if not session or not session.output_path or not session.output_path.exists():
        raise HTTPException(404, "沒有錄音檔")
    path = session.output_path
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        filename=path.name,
        content_disposition_type="attachment" if download else "inline",
    )
