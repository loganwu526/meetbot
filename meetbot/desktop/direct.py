"""Direct mode of the desktop recorder: no MeetBot server in between.

A finished recording is sent straight to the transcription site, the program asks that site how far it is, and when the
result is ready it downloads it and mails it (SMTP settings come from `meetbot-defaults.json`, supplied by whoever
hands out the program). Everything here works on a plain list of job dicts (kept in the program's settings file), so
a restart or a network outage loses nothing: unsent recordings are retried, unfinished jobs are followed again.

The list is touched by two threads (the window adds jobs, a worker calls `step`): jobs are replaced, never edited in
place, and adding and pruning happen under LOCK.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx

from ..addresses import parse_addresses
from ..mailer import MailError, Mailer
from ..platform_info import app_dir
from ..uploaders import HttpUploader, UploadRejected

log = logging.getLogger(__name__)

DEFAULTS_NAME = "meetbot-defaults.json"
ACCEPT = {".m4a", ".wav", ".webm", ".mp4"}
UPLOAD_DELAYS = [30, 120, 600, 1800, 3600]  # seconds to wait before the 2nd, 3rd... attempt; then it gives up
MAIL_DELAYS = [30, 120, 600]
GIVE_UP_AFTER = timedelta(days=7)  # a job the site never finishes
KEEP_FINISHED = timedelta(days=3)
EMPTY_SUMMARY_MARKERS = ("無法產出有效的會議摘要", "未包含任何實際")  # what the site writes about an empty transcript
LOCK = threading.Lock()


# ---- settings supplied by whoever hands out the program ------------------------------------------------------

def defaults_paths() -> list[Path]:
    """Where meetbot-defaults.json is looked for: next to the program, then in the settings folder."""
    here = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]
    paths = [here / DEFAULTS_NAME]
    if getattr(sys, "frozen", False) and sys.platform == "darwin":  # MeetBotDesktop.app/Contents/MacOS/ -> Resources/
        paths += [here.parent / "Resources" / DEFAULTS_NAME, here.parents[2] / DEFAULTS_NAME]
    return paths + [app_dir() / DEFAULTS_NAME]


def load_defaults() -> dict:
    """The first readable meetbot-defaults.json, or {} (a damaged file is ignored, not fatal)."""
    for p in defaults_paths():
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return {}


def make_mailer(defaults: dict) -> Mailer:
    return Mailer(SimpleNamespace(
        smtp_host=str(defaults.get("smtp_host", "")), smtp_port=int(defaults.get("smtp_port", 25) or 25),
        smtp_security=str(defaults.get("smtp_security", "none")), smtp_user=str(defaults.get("smtp_user", "")),
        smtp_password=str(defaults.get("smtp_password", "")), mail_from=str(defaults.get("mail_from", "")),
        mail_from_name=str(defaults.get("mail_from_name", "MeetBot 會議摘要"))))


def allowed_domains(defaults: dict) -> set[str]:
    return {d.strip().lower().lstrip("@") for d in str(defaults.get("mail_allowed_domains", "")).split(",") if d.strip()}


def normalize_base(url: str) -> str:
    """'host:port', 'http://host:port/' and 'http://host:port/api/jobs' all become 'http://host:port'."""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    if u.endswith("/api/jobs"):
        u = u[: -len("/api/jobs")]
    return u.rstrip("/")


def choose_recipients(my_email: str, organizer_email: str, include_organizer: bool, defaults: dict) -> tuple[list[str], list[str]]:
    """(addresses that will get the mail, addresses left out because their domain is not allowed).

    Raises ValueError for an address that is not an address."""
    wanted = parse_addresses(my_email or "")
    if include_organizer and organizer_email:
        wanted = parse_addresses(wanted + [organizer_email])
    domains = allowed_domains(defaults)
    if not domains:
        return wanted, []
    ok = [a for a in wanted if a.rsplit("@", 1)[-1].lower() in domains]
    return ok, [a for a in wanted if a not in ok]


# ---- the job list --------------------------------------------------------------------------------------------

def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def add_job(jobs: list, path: Path, title: str, started: datetime | None, ended: datetime | None, base: str,
            to: list[str], now: datetime | None = None, organizer_name: str = "") -> dict:
    now = now or datetime.now()
    job = {"id": secrets.token_hex(4), "path": str(path), "title": title or path.stem, "name": path.stem, "base": base,
           "started": started.isoformat() if started else "", "ended": ended.isoformat() if ended else "",
           "added": _iso(now), "status": "pending", "attempts": 0, "next_try": _iso(now), "remote_id": None,
           "pct": None, "stage": None, "error": None, "done_at": None, "files": [], "to": list(to),
           "mail": {"status": "pending" if to else "none", "attempts": 0, "next_try": _iso(now), "error": None, "at": None}}
    with LOCK:
        jobs.append(job)
    return job


def active(jobs: list) -> bool:
    """Is there anything the worker still has to do?"""
    return any(j["status"] in ("pending", "sent") or (j["status"] == "done" and j["mail"]["status"] == "pending") for j in list(jobs))


def _due(stamp: str, now: datetime) -> bool:
    try:
        return datetime.fromisoformat(stamp) <= now
    except ValueError:
        return True


def _replace(jobs: list, old: dict, new: dict) -> None:
    with LOCK:
        for i, j in enumerate(jobs):
            if j is old:
                jobs[i] = new
                return


def step(jobs: list, now: datetime | None = None) -> list[tuple[str, str]]:
    """Do whatever is due for every job. Returns messages for the user as (level, text): level "info" (shown quietly),
    "good" or "bad" (also announced as a notification). Never raises."""
    now = now or datetime.now()
    out: list[tuple[str, str]] = []
    for old in list(jobs):
        job = dict(old, mail=dict(old["mail"]))
        try:
            _advance(job, now, out)
        except Exception as e:  # one broken job must not stop the others
            log.exception("job %s", job.get("id"))
            job.update(status="failed", error=f"內部錯誤：{type(e).__name__}: {e}")
            out.append(("bad", f"處理「{job['title']}」時發生錯誤：{e}"))
        if job != old:
            _replace(jobs, old, job)
    cutoff = now - KEEP_FINISHED
    with LOCK:
        jobs[:] = [j for j in jobs if not (j["status"] in ("failed",) or (j["status"] == "done" and j["mail"]["status"] != "pending"))
                   or datetime.fromisoformat(j["done_at"] or j["added"]) > cutoff]
    return out


def _advance(job: dict, now: datetime, out: list) -> None:
    title = job["title"]
    if job["status"] == "pending" and _due(job["next_try"], now):
        if not Path(job["path"]).exists():
            job.update(status="failed", error="錄音檔已不在原處", done_at=_iso(now))
            out.append(("bad", f"找不到「{title}」的錄音檔，無法上傳"))
            return
        try:
            result = asyncio.run(_uploader(job["base"]).upload(Path(job["path"]), _meta(job)))
        except UploadRejected as e:
            job.update(status="failed", error=str(e), done_at=_iso(now))
            out.append(("bad", f"轉錄網站拒絕了「{title}」：{e}"))
            return
        except FileNotFoundError:
            job.update(status="failed", error="錄音檔已不在原處", done_at=_iso(now))
            out.append(("bad", f"找不到「{title}」的錄音檔，無法上傳"))
            return
        except Exception as e:
            job["attempts"] += 1
            reason = str(e) or type(e).__name__
            if job["attempts"] > len(UPLOAD_DELAYS):
                job.update(status="failed", error=reason, done_at=_iso(now))
                out.append(("bad", f"「{title}」上傳失敗，已放棄：{reason}。錄音檔仍在：{job['path']}"))
            else:
                wait = UPLOAD_DELAYS[job["attempts"] - 1]
                job.update(error=reason, next_try=_iso(now + timedelta(seconds=wait)))
                out.append(("info", f"上傳失敗（{reason}），{wait} 秒後自動重試"))
            return
        job["error"] = None
        if getattr(result, "remote_id", None):
            job.update(status="sent", remote_id=str(result.remote_id))
            out.append(("info", f"已上傳「{title}」，轉錄中…"))
        else:  # the site took it but gave no job id: nothing to follow
            job.update(status="done", done_at=_iso(now), error="轉錄網站沒有回傳工作編號，無法追蹤進度")
            job["mail"]["status"] = "none"
            out.append(("good", f"已上傳「{title}」（無法追蹤轉錄進度，請到轉錄網站查看）"))
        return

    if job["status"] == "sent":
        try:
            info = asyncio.run(_uploader(job["base"]).check(job["remote_id"]))
        except Exception:
            if now - datetime.fromisoformat(job["added"]) > GIVE_UP_AFTER:
                job.update(status="failed", error="超過 7 天沒有結果", done_at=_iso(now))
                out.append(("bad", f"「{title}」超過 7 天沒有轉錄結果"))
            return  # network trouble: ask again next time
        st = (info or {}).get("status")
        if st in ("queued", "processing"):
            if (info.get("pct"), info.get("stage")) != (job["pct"], job["stage"]):
                job.update(pct=info.get("pct"), stage=info.get("stage"))
                pct = f" {info['pct']:.0f}%" if isinstance(info.get("pct"), (int, float)) else ""
                out.append(("info", f"轉錄中：{title}{pct}"))
        elif st == "done":
            job.update(status="done", files=info.get("files") or [], done_at=_iso(now), error=None, pct=None)
            if not job["to"]:
                job["mail"]["status"] = "none"
            out.append(("good", f"轉錄完成：{title}"))
        else:
            job.update(status="failed", error=(info or {}).get("error") or "轉錄失敗", done_at=_iso(now))
            out.append(("bad", f"轉錄失敗：{title}（{job['error']}）"))
        return

    if job["status"] == "done" and job["mail"]["status"] == "pending" and _due(job["mail"]["next_try"], now):
        _mail(job, now, out)


def _mail(job: dict, now: datetime, out: list) -> None:
    mail, title = job["mail"], job["title"]
    mailer = make_mailer(load_defaults())
    if not mailer.enabled:
        mail.update(status="off", error=f"{mailer.problem}，所以沒有寄信")
        out.append(("bad", f"「{title}」沒有寄信：尚未設定郵件伺服器（請向提供程式的管理者詢問）"))
        return
    try:
        summary, attachments = asyncio.run(_fetch_result(job))
        if any(k in summary for k in EMPTY_SUMMARY_MARKERS):
            mail.update(status="held", error="轉錄結果是空的（沒聽到有效內容），所以沒有寄出")
            out.append(("bad", f"「{title}」的轉錄結果是空的，沒有寄信"))
            return
        body = (f"您好，\n\n以下是 MeetBot 桌面錄音並轉錄「{title}」的會議摘要。內容由 AI 產生，請確認、整理後再轉寄給與會者。"
                f"完整檔案請見附件。\n\n{'-' * 40}\n{summary.strip()}\n{'-' * 40}\n\n（這封信由 MeetBot 自動寄出）")
        prefix = str(load_defaults().get("mail_subject_prefix", "[會議摘要] "))
        asyncio.run(mailer.send(job["to"], f"{prefix}{title}", body, attachments))
        mail.update(status="sent", error=None, at=_iso(now))
        out.append(("good", f"已把「{title}」的會議摘要寄到 {'、'.join(job['to'])}"))
        return
    except MailError as e:
        reason, retry = str(e), not e.permanent
    except Exception as e:
        reason, retry = f"{type(e).__name__}: {e}", True
    mail["attempts"] += 1
    if not retry or mail["attempts"] > len(MAIL_DELAYS):
        mail.update(status="failed", error=reason)
        out.append(("bad", f"「{title}」的摘要寄信失敗：{reason}（可以到轉錄網站下載結果）"))
    else:
        wait = MAIL_DELAYS[mail["attempts"] - 1]
        mail.update(error=reason, next_try=_iso(now + timedelta(seconds=wait)))
        out.append(("info", f"寄信失敗（{reason}），{wait} 秒後重試"))


async def _fetch_result(job: dict) -> tuple[str, list[tuple[str, bytes, str]]]:
    files = job.get("files") or []
    if not files:
        raise RuntimeError("轉錄網站沒有提供結果檔")
    summary, attachments = "", []
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15)) as client:
        for f in files:
            resp = await client.get(f["url"])
            resp.raise_for_status()
            name = f["name"]
            if name.lower().endswith(".txt"):
                summary, mime = resp.content.decode("utf-8", errors="replace"), "text/plain"
            else:
                mime = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                        if name.lower().endswith(".docx") else "application/octet-stream")
            attachments.append((name, resp.content, mime))
    return summary, attachments


def _uploader(base: str) -> HttpUploader:
    return HttpUploader(base + "/api/jobs", "file", {}, ACCEPT, True)


def _meta(job: dict) -> dict:
    meta = {"filename": job["name"], "platform": "local", "started_at": job["started"] or None, "ended_at": job["ended"] or None}
    return meta
