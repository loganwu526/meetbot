"""Talks to the web server: uploads finished recordings and reads the calendar's meeting list."""

from datetime import datetime
from pathlib import Path

import httpx


def _base(server_url: str) -> str:
    base = server_url.strip().rstrip("/")
    return base if base.startswith(("http://", "https://")) else "http://" + base


def _login(client: httpx.Client, password: str) -> None:
    if not password:
        return
    resp = client.post("/api/login", json={"password": password})
    if resp.status_code == 401:
        raise RuntimeError("伺服器密碼不正確")
    resp.raise_for_status()


def upload(server_url: str, password: str, path: Path, title: str,
           started_at: datetime | None, ended_at: datetime | None,
           organizer_email: str = "", organizer_name: str = "", meeting_key: str = "") -> str:
    """Upload one file; returns the new session id. Raises RuntimeError with a readable message.

    organizer_email / organizer_name (from the calendar) tell the server who gets the transcription by mail."""
    base = _base(server_url)
    try:
        with httpx.Client(base_url=base, timeout=httpx.Timeout(600, connect=15)) as client:
            _login(client, password)
            with path.open("rb") as f:
                resp = client.post(
                    "/api/uploads",
                    data={"title": title,
                          "started_at": started_at.isoformat() if started_at else "",
                          "ended_at": ended_at.isoformat() if ended_at else "",
                          "organizer_email": organizer_email, "organizer_name": organizer_name,
                          "meeting_key": meeting_key},
                    files={"file": (path.name, f, "audio/mpeg")},
                )
            if resp.status_code == 401:
                raise RuntimeError("伺服器需要密碼，請在視窗裡填入")
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text
                raise RuntimeError(f"伺服器拒絕上傳（{resp.status_code}）：{detail}")
            return resp.json()["id"]
    except httpx.ConnectError:
        raise RuntimeError(f"連不上伺服器 {base}，請確認網址和網路")
    except httpx.TimeoutException:
        raise RuntimeError("上傳逾時，檔案已存在本機，可以稍後再試")


def set_mail_to(server_url: str, password: str, key: str, to: str | None) -> dict:
    """Choose who is mailed a meeting's transcription: text of addresses, "" for nobody, None for the organizer
    again. Returns the meeting as the server now sees it. Raises RuntimeError with a readable message."""
    base = _base(server_url)
    try:
        with httpx.Client(base_url=base, timeout=httpx.Timeout(20, connect=10)) as client:
            _login(client, password)
            resp = client.put(f"/api/calendar/events/{key}/mail", json={"to": to})
            if resp.status_code == 401:
                raise RuntimeError("伺服器需要密碼，請在「錄音」分頁填入")
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text
                raise RuntimeError(str(detail))
            return resp.json()
    except httpx.ConnectError:
        raise RuntimeError(f"連不上伺服器 {base}")
    except httpx.TimeoutException:
        raise RuntimeError("伺服器沒有回應")


def fetch_bots(server_url: str, password: str) -> list[dict]:
    """The server's recordings (with where the transcription stands). Raises RuntimeError."""
    base = _base(server_url)
    try:
        with httpx.Client(base_url=base, timeout=httpx.Timeout(20, connect=10)) as client:
            _login(client, password)
            resp = client.get("/api/bots")
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as e:
        raise RuntimeError(f"讀取錄音紀錄失敗：{e}")


def set_meeting(server_url: str, password: str, key: str, kind: str, on: bool) -> None:
    """Switch one meeting's recording on or off. kind: "desktop" (this PC records it) or "bot" (a bot joins it).

    Switching one on turns the other off on the server. Raises RuntimeError with a readable message."""
    base = _base(server_url)
    path = f"/api/calendar/events/{key}" + ("/desktop" if kind == "desktop" else "")
    body = {"on": on} if kind == "desktop" else {"record": on}
    try:
        with httpx.Client(base_url=base, timeout=httpx.Timeout(20, connect=10)) as client:
            _login(client, password)
            resp = client.put(path, json=body)
            if resp.status_code == 401:
                raise RuntimeError("伺服器需要密碼，請在「錄音」分頁填入")
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text
                raise RuntimeError(str(detail))
    except httpx.ConnectError:
        raise RuntimeError(f"連不上伺服器 {base}")
    except httpx.TimeoutException:
        raise RuntimeError("伺服器沒有回應")


def fetch_meetings(server_url: str, password: str) -> list[dict]:
    """The server's list of upcoming meetings (with the per-meeting switches). Raises RuntimeError."""
    base = _base(server_url)
    try:
        with httpx.Client(base_url=base, timeout=httpx.Timeout(20, connect=10)) as client:
            _login(client, password)
            resp = client.get("/api/calendar/events")
            if resp.status_code == 401:
                raise RuntimeError("伺服器需要密碼，請在視窗裡填入")
            resp.raise_for_status()
            return resp.json()
    except httpx.ConnectError:
        raise RuntimeError(f"連不上伺服器 {base}")
    except httpx.TimeoutException:
        raise RuntimeError("伺服器沒有回應")
    except httpx.HTTPError as e:
        raise RuntimeError(f"讀取行事曆失敗：{e}")
