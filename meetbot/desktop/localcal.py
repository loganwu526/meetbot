"""The desktop recorder's own calendar: the user's Outlook on this PC and/or an ICS link, no server needed.

Pure logic (no window): the app asks it for the meeting list and for the result of connecting a source.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from ..calendar_core import CalendarError, Event, fetch_ics_sync, parse_ics, parse_outlook
from ..outlook_local import OutlookError, read_appointments

HORIZON = timedelta(days=7)  # how far ahead meetings are listed
OUTLOOK_EVERY = 60  # seconds between reads of the local Outlook / Mac calendar (cheap)
ICS_EVERY = 300  # seconds between downloads of an ICS link


def new_source(kind: str, name: str = "", url: str = "") -> dict:
    """A calendar the user connected: {"id", "kind": "outlook" | "mac" | "ics", "name", "url"}."""
    default = {"outlook": "本機 Outlook", "mac": "Mac 行事曆"}.get(kind, "ICS 行事曆")
    return {"id": secrets.token_hex(4), "kind": kind, "name": name or default, "url": url}


def read_source(source: dict, now: datetime | None = None) -> list[Event]:
    """Meetings of one source for the next week. Raises CalendarError / OutlookError with a message for the user."""
    now = now or datetime.now().astimezone()
    if source["kind"] in ("outlook", "mac"):
        naive = now.replace(tzinfo=None)
        if source["kind"] == "mac":  # the Calendar app of this Mac (Exchange / Outlook, Google, iCloud ...)
            from ..calendar_mac import read_appointments as read_mac
            found = read_mac(naive - timedelta(hours=1), naive + HORIZON)
        else:
            found = read_appointments(naive - timedelta(hours=1), naive + HORIZON)
        return parse_outlook(found, source["id"], source["name"])
    return parse_ics(fetch_ics_sync(source["url"]), source["id"], source["name"], now - timedelta(hours=1), now + HORIZON)


def meeting_dicts(events_by_source: dict[str, list[Event]], selected: dict, now: datetime | None = None) -> list[dict]:
    """The upcoming meetings in the shape the desktop recorder's list and scheduler use (like the server's list).

    The same meeting seen by several sources (same link and start) is shown once. `selected` holds the keys the
    user ticked for desktop recording.
    """
    now = now or datetime.now().astimezone()
    groups: dict[tuple, list[Event]] = {}
    for events in events_by_source.values():
        for e in events:
            if e.end <= now or e.start >= now + HORIZON:
                continue
            same = (e.meeting_url, e.start.astimezone(timezone.utc)) if e.meeting_url else (e.key,)
            groups.setdefault(same, []).append(e)
    out = []
    for group in groups.values():
        primary = group[0]
        if primary.meeting_url:  # a key that does not depend on which calendar listed it first
            key = hashlib.sha1(f"{primary.meeting_url}|{primary.start.astimezone(timezone.utc).isoformat()}".encode()).hexdigest()[:12]
        else:
            key = primary.key
        out.append({
            "key": key, "title": primary.title, "start": primary.start.isoformat(), "end": primary.end.isoformat(),
            "meeting_url": primary.meeting_url, "desktop": key in selected, "record": False,
            "organizer_name": primary.organizer_name, "organizer_email": primary.organizer_email,
            "sources": sorted({e.source_name for e in group}),
        })
    out.sort(key=lambda m: m["start"])
    return out


__all__ = ["CalendarError", "OutlookError", "new_source", "read_source", "meeting_dicts"]
