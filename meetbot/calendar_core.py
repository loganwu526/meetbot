"""Reading calendars: turn Outlook appointments or an ICS file into a list of meetings.

No server, browser or settings are needed here, so the desktop recorder can use it on its own."""

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import icalendar
import recurring_ical_events

from .meeting_links import extract_meeting_url
from .outlook_local import Appointment


class CalendarError(Exception):
    """Something the user can fix (bad link, unreachable calendar, unknown setting)."""


# ---- reading ICS -------------------------------------------------------------------------------

@dataclass
class Event:
    key: str
    source_id: str
    source_name: str
    title: str
    start: datetime  # timezone-aware, server local time zone
    end: datetime
    meeting_url: str | None
    organizer_name: str = ""
    organizer_email: str = ""


SAFELINK_RE = re.compile(r"https://[\w.-]*safelinks\.protection\.outlook\.com/\?[^\s<>\"']+", re.I)


def _unwrap_safelinks(text: str) -> str:
    """Outlook rewrites links in invitations to https://...safelinks.protection.outlook.com/?url=<real link>."""
    def real(m: re.Match) -> str:
        target = parse_qs(urlparse(m.group(0)).query).get("url", [None])[0]
        return target or m.group(0)
    return SAFELINK_RE.sub(real, text)


def _first_url(values) -> str | None:
    for value in values:
        if value is None:
            continue
        url = extract_meeting_url(_unwrap_safelinks(str(value)))
        if url:
            return url.rstrip(".,;)]}")
    return None


def _meeting_url(comp) -> str | None:
    # The dedicated properties first (Google and Teams both set one), then free text.
    return _first_url(comp.get(p) for p in
                      ("X-GOOGLE-CONFERENCE", "X-MICROSOFT-SKYPETEAMSMEETINGURL", "LOCATION", "DESCRIPTION", "URL"))


def parse_outlook(appointments: list[Appointment], source_id: str, source_name: str) -> list[Event]:
    events = []
    for a in appointments:
        s, e = _local(a.start), _local(a.end)  # naive local time -> aware
        raw_key = f"{source_id}|{a.uid}|{s.astimezone(timezone.utc).isoformat()}"
        events.append(Event(
            key=hashlib.sha1(raw_key.encode()).hexdigest()[:12], source_id=source_id, source_name=source_name,
            title=a.title.strip() or "（沒有標題）", start=s, end=e, meeting_url=_first_url(a.texts),
            organizer_name=a.organizer_name, organizer_email=a.organizer_email,
        ))
    return events


def _ics_organizer(comp) -> tuple[str, str]:
    """(name, email) from an ICS ORGANIZER property such as 'ORGANIZER;CN=Amy:mailto:amy@example.com'."""
    org = comp.get("ORGANIZER")
    if not org:
        return "", ""
    value = str(org)
    email = value[7:] if value.lower().startswith("mailto:") else ""
    name = str(getattr(org, "params", {}).get("CN", "") or "")
    return name, email.strip() if "@" in email else ""


def _local(dt: datetime) -> datetime:
    """Aware datetime in the local time zone; a 'floating' time (no zone) is taken as local time."""
    return dt.astimezone()


def parse_ics(text: str, source_id: str, source_name: str, start: datetime, end: datetime) -> list[Event]:
    """Meetings between start and end (recurring ones expanded). All-day and cancelled events are skipped."""
    try:
        cal = icalendar.Calendar.from_ical(text)
    except ValueError as e:
        raise CalendarError(f"無法解析行事曆內容：{e}")
    events = []
    for comp in recurring_ical_events.of(cal).between(start, end):
        if str(comp.get("STATUS", "")).upper() == "CANCELLED":
            continue
        try:
            dtstart = comp.decoded("DTSTART")
        except KeyError:
            continue
        if not isinstance(dtstart, datetime):
            continue  # an all-day event is a date, not a meeting
        dtend = comp.decoded("DTEND") if "DTEND" in comp else None
        if dtend is None and "DURATION" in comp:
            dtend = dtstart + comp.decoded("DURATION")
        if not isinstance(dtend, datetime):
            dtend = dtstart + timedelta(hours=1)
        s, e = _local(dtstart), _local(dtend)
        uid = str(comp.get("UID", ""))
        raw_key = f"{source_id}|{uid}|{s.astimezone(timezone.utc).isoformat()}"
        org_name, org_email = _ics_organizer(comp)
        events.append(Event(
            key=hashlib.sha1(raw_key.encode()).hexdigest()[:12], source_id=source_id, source_name=source_name,
            title=str(comp.get("SUMMARY", "")).strip() or "（沒有標題）", start=s, end=e,
            meeting_url=_meeting_url(comp), organizer_name=org_name, organizer_email=org_email,
        ))
    return events


async def fetch_ics(url: str) -> str:
    if not url.lower().startswith(("http://", "https://")):
        raise CalendarError("網址要以 https:// 或 webcal:// 開頭")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            resp = await client.get(url, headers={"User-Agent": "meetbot-calendar/1.0"})
    except httpx.HTTPError as e:
        raise CalendarError(f"連不上行事曆網址：{e}")
    if resp.status_code != 200:
        raise CalendarError(f"行事曆網址回應 {resp.status_code}，請確認連結正確、沒有過期")
    if "BEGIN:VCALENDAR" not in resp.text[:2000]:
        raise CalendarError("這個網址傳回的不是 ICS 行事曆檔案（請確認複製的是 ICS 連結，不是行事曆網頁）")
    return resp.text


def fetch_ics_sync(url: str) -> str:
    """Same as fetch_ics, for programs without an event loop (the desktop recorder's worker thread)."""
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    if not url.lower().startswith(("http://", "https://")):
        raise CalendarError("網址要以 https:// 或 webcal:// 開頭")
    try:
        resp = httpx.get(url, follow_redirects=True, timeout=30, headers={"User-Agent": "meetbot-calendar/1.0"})
    except httpx.HTTPError as e:
        raise CalendarError(f"連不上行事曆網址：{e}")
    if resp.status_code != 200:
        raise CalendarError(f"行事曆網址回應 {resp.status_code}，請確認連結正確、沒有過期")
    if "BEGIN:VCALENDAR" not in resp.text[:2000]:
        raise CalendarError("這個網址傳回的不是 ICS 行事曆檔案（請確認複製的是 ICS 連結，不是行事曆網頁）")
    return resp.text
