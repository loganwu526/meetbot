"""Calendar auto-join.

Reads calendars through their ICS subscription links (Outlook and Google both offer one), lists the
upcoming meetings that carry a Teams / Meet / Zoom link, and sends a bot to the ones the user turned on.

The user decides per meeting (a switch in the web page). A source can also carry a default rule:
"manual" (nothing unless switched on), "all" (every meeting with a link) or "keyword" (title contains a word).
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import icalendar
import recurring_ical_events

from .config import Settings
from .manager import ACTIVE, BotManager
from .calendar_core import (CalendarError, Event, _ics_organizer, _local, fetch_ics, parse_ics, parse_outlook,  # noqa: F401
                            _first_url, _meeting_url, _unwrap_safelinks)
from .outlook_local import Appointment, OutlookError, read_appointments  # noqa: F401
from .platforms import detect_platform, normalize_url

log = logging.getLogger(__name__)

SYNC_INTERVAL = 300  # seconds between ICS downloads
OUTLOOK_INTERVAL = 60  # reading the local Outlook is cheap, so it is refreshed more often
SYNC_TICK = 20  # how often the loop checks which calendars are due
LAUNCH_INTERVAL = 20  # seconds between "is it time to join?" checks
LEAD = timedelta(minutes=1)  # join this long before the start time
HORIZON = timedelta(days=7)  # how far ahead meetings are listed
KEEP = timedelta(days=30)  # how long switch choices and launch records are remembered
MODES = ("manual", "all", "keyword")


# ---- service -----------------------------------------------------------------------------------

@dataclass
class Source:
    id: str
    name: str
    url: str
    mode: str = "manual"
    keyword: str = ""
    enabled: bool = True
    kind: str = "ics"  # "ics" (subscription link) or "outlook" (the desktop Outlook running on this PC)
    last_sync: datetime | None = field(default=None, repr=False)
    last_try: datetime | None = field(default=None, repr=False)
    error: str | None = None
    events: list[Event] = field(default_factory=list, repr=False)

    def persisted(self) -> dict:
        return {"id": self.id, "name": self.name, "url": self.url, "mode": self.mode,
                "keyword": self.keyword, "enabled": self.enabled, "kind": self.kind}

    def public(self) -> dict:
        # The ICS link is a secret (anyone holding it can read the calendar), so it is never sent back in full.
        if self.kind == "outlook":
            shown = "本機桌面版 Outlook（不需要連結）"
        else:
            parsed = urlparse(self.url)
            shown = f"{parsed.scheme}://{parsed.netloc}/…{self.url[-6:]}"
        return {"id": self.id, "name": self.name, "url": shown, "kind": self.kind,
                "mode": self.mode, "keyword": self.keyword, "enabled": self.enabled,
                "last_sync": self.last_sync.isoformat() if self.last_sync else None,
                "error": self.error, "event_count": len(self.events)}


@dataclass
class Meeting:
    """One real-world meeting; the same meeting listed by several calendars is merged into one."""
    key: str
    title: str
    start: datetime
    end: datetime
    meeting_url: str | None
    platform: str | None
    sources: list[str]
    record: bool
    override: bool | None
    reason: str
    session_id: str | None
    session_status: str | None
    desktop: bool = False  # recorded by the desktop recorder on the user's PC instead of by a bot
    organizer_name: str = ""
    organizer_email: str = ""  # the meeting's organizer ("" = unknown)
    mail_wanted: list[str] = field(default_factory=list)  # who the result should go to: the organizer unless the user chose others
    mail_to: list[str] = field(default_factory=list)  # ...of those, who may actually receive it (allowed domains)
    mail_blocked: list[str] = field(default_factory=list)  # ...and who is left out because of the domain limit
    mail_source: str = "none"  # custom (the user chose) | organizer | default | none

    def to_dict(self) -> dict:
        return {"key": self.key, "title": self.title, "start": self.start.isoformat(), "end": self.end.isoformat(),
                "meeting_url": self.meeting_url, "platform": self.platform, "sources": self.sources,
                "record": self.record, "override": self.override, "reason": self.reason,
                "session_id": self.session_id, "session_status": self.session_status, "desktop": self.desktop,
                "organizer_name": self.organizer_name, "organizer_email": self.organizer_email,
                "mail_wanted": self.mail_wanted, "mail_to": self.mail_to, "mail_blocked": self.mail_blocked,
                "mail_source": self.mail_source}


class CalendarService:
    def __init__(self, settings: Settings, manager: BotManager, persist: bool = True):
        self.manager = manager
        self.sources: dict[str, Source] = {}
        self.overrides: dict[str, dict] = {}  # event key -> {"record": bool, "at": iso}
        self.launched: dict[str, dict] = {}  # event key -> {"session_id": str, "at": iso}
        self.desktop: dict[str, dict] = {}  # event key -> {"record": bool, "at": iso}: meetings for the desktop recorder
        # event key -> {"to": [addresses], "at": iso}: recipients the user chose instead of the organizer ([] = nobody).
        # The manager reads the same dict when it is time to send the mail.
        self.mail_overrides: dict[str, dict] = manager.mail_overrides
        self._state_file = settings.recordings_dir / "calendars.json" if persist else None
        self._tasks: list[asyncio.Task] = []
        if self._state_file:
            self._load()

    # ---- persistence ----

    def _load(self) -> None:
        if not self._state_file.exists():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            for d in data.get("sources", []):
                self.sources[d["id"]] = Source(**d)
            self.overrides = data.get("overrides", {})
            self.launched = data.get("launched", {})
            self.desktop = data.get("desktop", {})
            self.mail_overrides.update(data.get("mail", {}))
        except (OSError, ValueError, TypeError, KeyError):
            log.exception("could not read %s", self._state_file)

    def _save(self) -> None:
        if not self._state_file:
            return
        cutoff = (datetime.now() - KEEP).isoformat()
        for table in (self.overrides, self.launched, self.desktop, self.mail_overrides):
            for key in [k for k, v in table.items() if v.get("at", "") < cutoff]:
                del table[key]
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "sources": [s.persisted() for s in self.sources.values()],
                "overrides": self.overrides, "launched": self.launched, "desktop": self.desktop,
                "mail": self.mail_overrides,
            }, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._state_file)
        except OSError:
            log.exception("could not save %s", self._state_file)

    # ---- lifecycle ----

    async def start(self) -> None:
        self._tasks = [asyncio.create_task(self._sync_loop()), asyncio.create_task(self._launch_loop())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # ---- sources ----

    @staticmethod
    def _check(name: str, mode: str, keyword: str) -> None:
        if not name.strip():
            raise CalendarError("請幫這個行事曆取個名字（例如「我的 Outlook」）")
        if mode not in MODES:
            raise CalendarError(f"不認得的模式：{mode}")
        if mode == "keyword" and not keyword.strip():
            raise CalendarError("選了「標題含關鍵字」就要填關鍵字")

    async def _sync(self, source: Source) -> None:
        now = datetime.now().astimezone()
        window_start, window_end = now - timedelta(days=1), now + HORIZON + timedelta(days=1)
        source.last_try = datetime.now()
        try:
            if source.kind == "outlook":
                appointments = await asyncio.to_thread(
                    read_appointments, window_start.replace(tzinfo=None), window_end.replace(tzinfo=None))
                source.events = parse_outlook(appointments, source.id, source.name)
            else:
                text = await fetch_ics(source.url)
                source.events = await asyncio.to_thread(parse_ics, text, source.id, source.name, window_start, window_end)
            source.error = None
            source.last_sync = datetime.now()
        except (CalendarError, OutlookError) as e:
            source.error = str(e)
        except Exception as e:
            log.exception("calendar %s: sync failed", source.name)
            source.error = f"更新失敗：{type(e).__name__}: {e}"

    async def add_source(self, name: str, url: str = "", mode: str = "manual", keyword: str = "",
                         kind: str = "ics") -> Source:
        self._check(name, mode, keyword)
        if kind == "outlook":
            if any(s.kind == "outlook" for s in self.sources.values()):
                raise CalendarError("已經連結過本機 Outlook 了")
            url = ""
        elif kind == "ics":
            url = re.sub(r"^webcal://", "https://", url.strip(), flags=re.I)
        else:
            raise CalendarError(f"不認得的行事曆類型：{kind}")
        source = Source(id=secrets.token_hex(4), name=name.strip(), url=url, mode=mode, keyword=keyword.strip(), kind=kind)
        await self._sync(source)
        if source.error:  # do not keep a link that does not work
            raise CalendarError(source.error)
        self.sources[source.id] = source
        self._save()
        return source

    def update_source(self, source_id: str, name: str | None = None, mode: str | None = None,
                      keyword: str | None = None, enabled: bool | None = None) -> Source:
        source = self.sources.get(source_id)
        if source is None:
            raise KeyError(source_id)
        new_name = source.name if name is None else name
        new_mode = source.mode if mode is None else mode
        new_keyword = source.keyword if keyword is None else keyword
        self._check(new_name, new_mode, new_keyword)
        source.name, source.mode, source.keyword = new_name.strip(), new_mode, new_keyword.strip()
        if enabled is not None:
            source.enabled = enabled
        self._save()
        return source

    def delete_source(self, source_id: str) -> None:
        if self.sources.pop(source_id, None) is None:
            raise KeyError(source_id)
        self._save()

    async def sync_now(self, only_due: bool = False) -> None:
        now = datetime.now()

        def due(s: Source) -> bool:
            interval = OUTLOOK_INTERVAL if s.kind == "outlook" else SYNC_INTERVAL
            return not only_due or s.last_try is None or (now - s.last_try).total_seconds() >= interval

        await asyncio.gather(*(self._sync(s) for s in self.sources.values() if s.enabled and due(s)))

    async def _sync_loop(self) -> None:
        while True:
            try:
                await self.sync_now(only_due=True)
            except Exception:
                log.exception("calendar sync round failed")
            await asyncio.sleep(SYNC_TICK)

    # ---- meetings ----

    @staticmethod
    def _rule(source: Source, event: Event) -> bool:
        if not event.meeting_url:
            return False
        if source.mode == "all":
            return True
        if source.mode == "keyword":
            return source.keyword.lower() in event.title.lower()
        return False

    def meetings(self, now: datetime | None = None) -> list[Meeting]:
        """Upcoming and in-progress meetings, the same meeting from several calendars merged."""
        now = now or datetime.now().astimezone()
        pairs = [(s, e) for s in self.sources.values() if s.enabled for e in s.events
                 if e.end > now and e.start < now + HORIZON]
        pairs.sort(key=lambda p: (p[1].start, p[0].name))
        groups: dict[tuple, list[tuple[Source, Event]]] = {}
        for source, event in pairs:
            same = (normalize_url(event.meeting_url), event.start.astimezone(timezone.utc)) \
                if event.meeting_url else (event.key,)
            groups.setdefault(same, []).append((source, event))

        meetings = []
        for group in groups.values():
            primary = group[0][1]
            # Derived from the meeting itself, not from whichever calendar happens to be listed first, so the
            # key (and the switch and "bot already sent" records hanging off it) survives renaming or
            # disabling a calendar.
            if primary.meeting_url:
                same = f"{normalize_url(primary.meeting_url)}|{primary.start.astimezone(timezone.utc).isoformat()}"
                key = hashlib.sha1(same.encode()).hexdigest()[:12]
            else:
                key = primary.key
            matched = next((s for s, e in group if self._rule(s, e)), None)
            override = self.overrides.get(key, {}).get("record")
            record = override if override is not None else matched is not None
            reason = "你手動指定" if override is not None else (f"符合「{matched.name}」的規則" if matched else "")
            desktop = bool(self.desktop.get(key, {}).get("record"))
            if desktop:  # one way of recording per meeting: the bot stays out
                record, reason = False, ""
            launched = self.launched.get(key)
            session = self.manager.sessions.get(launched["session_id"]) if launched else None
            platform = detect_platform(primary.meeting_url) if primary.meeting_url else None
            # The same meeting from several calendars: take the organizer from whichever one knows an address.
            organizer = next((e for _, e in group if e.organizer_email), primary)
            chosen = self.mail_overrides.get(key)
            if chosen is not None:
                wanted, mail_source = list(chosen.get("to", [])), "custom"
            elif organizer.organizer_email:
                wanted, mail_source = [organizer.organizer_email], "organizer"
            elif self.manager.settings.mail_default_to.strip():
                wanted, mail_source = [self.manager.settings.mail_default_to.strip()], "default"
            else:
                wanted, mail_source = [], "none"
            mail_to, mail_blocked = self.manager._split_by_domain(wanted)
            meetings.append(Meeting(
                key=key, title=primary.title, start=primary.start, end=primary.end,
                meeting_url=primary.meeting_url, platform=platform.name if platform else None,
                sources=[s.name for s, _ in group], record=record, override=override, reason=reason,
                session_id=session.id if session else None, session_status=session.status if session else None,
                desktop=desktop, organizer_name=organizer.organizer_name, organizer_email=organizer.organizer_email,
                mail_wanted=wanted, mail_to=mail_to, mail_blocked=mail_blocked, mail_source=mail_source,
            ))
        return meetings

    def set_override(self, key: str, record: bool | None) -> Meeting:
        """record True/False overrides the source rule for this meeting; None goes back to the rule."""
        meeting = next((m for m in self.meetings() if m.key == key), None)
        if meeting is None:
            raise KeyError(key)
        if record and not meeting.meeting_url:
            raise CalendarError("這場會議沒有 Teams / Meet / Zoom 連結，機器人進不去")
        if record is None:
            self.overrides.pop(key, None)
        else:
            self.overrides[key] = {"record": record, "at": datetime.now().isoformat()}
        if record:
            self.desktop.pop(key, None)  # the bot and the desktop recorder must not both record this meeting
        launched = self.launched.get(key)
        session = self.manager.sessions.get(launched["session_id"]) if launched else None
        if record is False and session and session.status in ACTIVE:
            self.manager.stop(session.id)  # switching a running meeting off makes the bot leave
        elif record and session and session.status not in ACTIVE:
            del self.launched[key]  # switched on again after an earlier run ended: allow another go
        self._save()
        return next(m for m in self.meetings() if m.key == key)

    def set_desktop(self, key: str, on: bool) -> Meeting:
        """Let the desktop recorder on the user's PC record this meeting (works without a meeting link)."""
        meeting = next((m for m in self.meetings() if m.key == key), None)
        if meeting is None:
            raise KeyError(key)
        if on:
            if meeting.record:
                self.set_override(key, False)  # also makes a bot that is already inside leave
            self.desktop[key] = {"record": True, "at": datetime.now().isoformat()}
        else:
            self.desktop.pop(key, None)
        self._save()
        return next(m for m in self.meetings() if m.key == key)

    def set_mail_to(self, key: str, to: list[str] | None) -> Meeting:
        """Choose who is mailed the result of this meeting. None = back to the organizer; [] = nobody."""
        if not any(m.key == key for m in self.meetings()):
            raise KeyError(key)
        if to is None:
            self.mail_overrides.pop(key, None)
        else:
            self.mail_overrides[key] = {"to": list(to), "at": datetime.now().isoformat()}
        self._save()
        return next(m for m in self.meetings() if m.key == key)

    # ---- joining ----

    async def _launch_loop(self) -> None:
        while True:
            try:
                self.launch_due()
            except Exception:
                log.exception("calendar launch check failed")
            await asyncio.sleep(LAUNCH_INTERVAL)

    def launch_due(self, now: datetime | None = None) -> list[str]:
        """Start a bot for every switched-on meeting that is about to start (or already running). Returns session ids."""
        now = now or datetime.now().astimezone()
        started = []
        for m in self.meetings(now):
            if not m.record or not m.meeting_url or m.key in self.launched or m.start - LEAD > now:
                continue
            url = normalize_url(m.meeting_url)
            # Only a bot that is still going counts: a finished or stopped one must not block a new run, and a
            # Zoom personal room reuses one link for every meeting of the day.
            twin = next((s for s in self.manager.sessions.values() if s.meeting_url == url and s.status in ACTIVE), None)
            if twin:  # the same link already has a bot (sent by hand, or by another calendar entry)
                log.info("calendar: %r already has bot session %s, skipping", m.title, twin.id)
                session_id = twin.id
            else:
                log.info("calendar: sending a bot to %r (%s)", m.title, m.start)
                session_id = self.manager.submit(
                    m.meeting_url, source=f"行事曆：{m.sources[0]}", title=m.title,
                    recipients=[m.organizer_email] if m.organizer_email else [], organizer_name=m.organizer_name,
                    meeting_key=m.key).id
                started.append(session_id)
            self.launched[m.key] = {"session_id": session_id, "at": datetime.now().isoformat()}
            self._save()
        return started
