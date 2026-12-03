"""Reads the meetings of the Mac's Calendar app (Exchange / Outlook accounts, Google, iCloud ...) through the helper
program meetbot-calendar (EventKit, see native/macos/calendar.swift). The same shape as outlook_local.py, so the
desktop recorder treats both the same way."""

import json
import subprocess
from datetime import datetime

from .outlook_local import Appointment, OutlookError

EXIT_NO_ACCESS = 3


def read_appointments(start: datetime, end: datetime) -> list[Appointment]:
    """Meetings overlapping [start, end] (naive local times), recurring ones expanded. Raises OutlookError with a
    message the user can act on. Runs a blocking call: call it from a worker thread."""
    from .desktop import audio_mac

    helper = audio_mac.helper_path("meetbot-calendar")
    if helper is None:
        raise OutlookError("找不到讀取 Mac 行事曆的程式（meetbot-calendar）。")
    try:
        out = subprocess.run([str(helper), "--start", str(int(start.timestamp())), "--end", str(int(end.timestamp()))],
                             capture_output=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise OutlookError("讀取 Mac 行事曆逾時。")
    if out.returncode == EXIT_NO_ACCESS:
        raise OutlookError("沒有讀取「行事曆」的權限。請到「系統設定 → 隱私權與安全性 → 行事曆」允許 MeetBot，然後重新開啟程式。")
    if out.returncode != 0:
        raise OutlookError(f"讀取 Mac 行事曆失敗（代碼 {out.returncode}）：{out.stderr.decode('utf-8', 'replace').strip()[-200:]}")
    return parse_events(out.stdout.decode("utf-8", "replace"))


def parse_events(text: str) -> list[Appointment]:
    try:
        items = json.loads(text or "[]")
    except ValueError:
        raise OutlookError("讀到的 Mac 行事曆資料格式不正確。")
    found = []
    for item in items:
        try:
            found.append(Appointment(
                uid=f"{item.get('uid') or item['title']}|{item['start']}",
                title=str(item.get("title") or ""),
                start=datetime.fromisoformat(item["start"]),
                end=datetime.fromisoformat(item["end"]),
                texts=[str(item.get("location") or ""), str(item.get("notes") or ""), str(item.get("url") or "")],
                organizer_name=str(item.get("organizer_name") or ""),
                organizer_email=str(item.get("organizer_email") or ""),
            ))
        except (KeyError, ValueError):
            continue  # one unreadable meeting must not hide the rest
    return found
