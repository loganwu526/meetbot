"""Parts that are the same on every system: reading calendars, mail addresses, the stop rules of automatic recording."""

from datetime import datetime, timedelta, timezone

import pytest

from meetbot.addresses import parse_addresses
from meetbot.calendar_core import CalendarError, fetch_ics_sync, parse_ics
from meetbot.desktop.schedule import MicWatch, due_meeting, stop_reason

ICS = "\n".join([
    "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//t//EN",
    "BEGIN:VEVENT", "UID:a", "SUMMARY:每週例會", "DTSTART:20260105T020000Z", "DTEND:20260105T030000Z", "RRULE:FREQ=WEEKLY",
    "LOCATION:https://meet.google.com/abc-defg-hij", "ORGANIZER;CN=Amy:mailto:amy@example.com", "END:VEVENT",
    "BEGIN:VEVENT", "UID:b", "SUMMARY:取消的會", "STATUS:CANCELLED", "DTSTART:20260106T020000Z", "DTEND:20260106T030000Z", "END:VEVENT",
    "END:VCALENDAR", ""])


def test_ics_recurring_link_organizer_and_cancelled():
    events = parse_ics(ICS, "s", "t", datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 25, tzinfo=timezone.utc))
    assert [e.title for e in events] == ["每週例會"] * 3
    assert events[0].meeting_url == "https://meet.google.com/abc-defg-hij"
    assert events[0].organizer_email == "amy@example.com" and events[0].organizer_name == "Amy"
    assert len({e.key for e in events}) == 3


def test_calendar_link_must_be_web_address():
    with pytest.raises(CalendarError):
        fetch_ics_sync("ftp://example.com/x.ics")


def test_addresses():
    assert parse_addresses("a@x.com; Amy Lin <b@y.org>, A@X.com") == ["a@x.com", "b@y.org"]
    with pytest.raises(ValueError):
        parse_addresses("nope")


NOW = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
MEETING = {"key": "k", "title": "t", "start": NOW, "end": NOW + timedelta(hours=1), "desktop": True}


def test_meeting_is_due_half_a_minute_before_it_starts():
    assert due_meeting([MEETING], NOW - timedelta(seconds=31), {}) is None
    assert due_meeting([MEETING], NOW - timedelta(seconds=29), {}) is MEETING
    assert due_meeting([MEETING], NOW - timedelta(seconds=29), {"k": "x"}) is None


def test_recording_stops_when_the_meeting_program_lets_go_of_the_microphone():
    mid = NOW + timedelta(minutes=20)
    assert stop_reason(MEETING, MEETING, mid, 0, 60, MicWatch(True, 10)) is None
    assert "會議視窗已關閉" in stop_reason(MEETING, MEETING, mid, 0, 60, MicWatch(True, 31))
    assert stop_reason(MEETING, MEETING, mid, 900, 60, MicWatch(False, 0)) is None  # nothing known: wait for the scheduled end
    assert stop_reason(MEETING, MEETING, NOW + timedelta(hours=1, seconds=5), 61, 60, MicWatch(False, 0)) is not None
