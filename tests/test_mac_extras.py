"""macOS: who is using the microphone (meetbot-micusers) and the Calendar app (meetbot-calendar), with stand-ins for the
two helper programs. What these tests cannot say: whether the real Swift programs work on a real Mac."""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from meetbot import calendar_mac
from meetbot.desktop import audio_mac, localcal, micuse
from meetbot.outlook_local import OutlookError


def run_returning(monkeypatch, returncode=0, stdout=b"", stderr=b"", text=False, record=None):
    """Every subprocess.run call answers with this result (and is written down in `record`)."""
    def fake(argv, **kw):
        if record is not None:
            record.append(list(argv))
        if text or kw.get("text"):
            return subprocess.CompletedProcess(argv, returncode, stdout.decode() if isinstance(stdout, bytes) else stdout,
                                               stderr.decode() if isinstance(stderr, bytes) else stderr)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)
    monkeypatch.setattr(subprocess, "run", fake)


@pytest.fixture
def helpers(monkeypatch):
    monkeypatch.setattr(audio_mac, "helper_path", lambda name=audio_mac.HELPER_NAME: Path("/fake/" + name))


# ---- who uses the microphone ------------------------------------------------------------------------------

def test_programs_using_input_are_listed_and_we_are_ignored(helpers, monkeypatch):
    calls = []
    run_returning(monkeypatch, 0, "4711\tus.zoom.xos\n4712\tcom.microsoft.teams2\n", text=True, record=calls)
    assert audio_mac.programs_using_input() == ["us.zoom.xos", "com.microsoft.teams2"]
    assert calls[0][1:] == ["--ignore", str(os.getpid())], "our own process id is handed over so we are left out"


def test_nobody_using_the_microphone(helpers, monkeypatch):
    run_returning(monkeypatch, 0, "", text=True)
    assert audio_mac.programs_using_input() == []


def test_old_macos_cannot_tell(helpers, monkeypatch):
    run_returning(monkeypatch, 4, "", "macOS 14.2 or later is required", text=True)
    assert audio_mac.programs_using_input() is None


def test_missing_helper_cannot_tell(monkeypatch):
    monkeypatch.setattr(audio_mac, "helper_path", lambda name=audio_mac.HELPER_NAME: None)
    assert audio_mac.programs_using_input() is None


def test_a_stuck_helper_cannot_tell(helpers, monkeypatch):
    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 10)
    monkeypatch.setattr(subprocess, "run", hang)
    assert audio_mac.programs_using_input() is None


def test_the_recorder_asks_this_through_micuse_on_a_mac(helpers, monkeypatch):
    monkeypatch.setattr(micuse, "IS_MAC", True)
    monkeypatch.setattr(micuse, "IS_LINUX", False)
    monkeypatch.setattr(micuse, "IS_WINDOWS", False)
    run_returning(monkeypatch, 0, "9\tcom.google.Chrome\n", text=True)
    assert micuse.other_programs_using_mic() == ["com.google.Chrome"]


# ---- the Calendar app --------------------------------------------------------------------------------------

EVENTS = [
    {"uid": "AAA", "title": "每週例會", "start": "2026-12-03T15:00:00", "end": "2026-12-03T16:00:00",
     "location": "https://teams.microsoft.com/meet/431877307142980?p=abc", "notes": "", "url": "",
     "organizer_name": "Amy Lin", "organizer_email": "amy@example.com", "calendar": "Exchange"},
    {"uid": "BBB", "title": "三樓實體會議", "start": "2026-12-04T10:00:00", "end": "2026-12-04T11:00:00",
     "location": "三樓", "notes": "", "url": "", "organizer_name": "", "organizer_email": "", "calendar": "iCloud"},
    {"title": "壞掉的一筆", "start": "not a date", "end": "x"},
]


def test_events_become_appointments_in_local_wall_clock_time():
    found = calendar_mac.parse_events(json.dumps(EVENTS))
    assert [a.title for a in found] == ["每週例會", "三樓實體會議"], "one unreadable entry must not hide the others"
    assert found[0].start == datetime(2026, 12, 3, 15, 0) and found[0].start.tzinfo is None
    assert found[0].organizer_email == "amy@example.com" and found[0].organizer_name == "Amy Lin"
    assert found[0].uid != found[1].uid


def test_bad_json_is_reported():
    with pytest.raises(OutlookError):
        calendar_mac.parse_events("<html>")
    assert calendar_mac.parse_events("") == []


def test_reading_passes_the_time_window_as_seconds(helpers, monkeypatch):
    calls = []
    run_returning(monkeypatch, 0, json.dumps(EVENTS).encode(), record=calls)
    calendar_mac.read_appointments(datetime(2026, 12, 3, 9, 0), datetime(2026, 12, 10, 9, 0))
    argv = calls[0]
    assert argv[1] == "--start" and argv[3] == "--end"
    assert int(argv[4]) - int(argv[2]) == 7 * 24 * 3600


def test_no_permission_tells_where_to_allow_it(helpers, monkeypatch):
    run_returning(monkeypatch, 3, b"", b"access to calendars is not allowed")
    with pytest.raises(OutlookError) as e:
        calendar_mac.read_appointments(datetime(2026, 12, 3), datetime(2026, 12, 4))
    assert "隱私權與安全性" in str(e.value) and "行事曆" in str(e.value)


def test_other_failures_show_the_helpers_message(helpers, monkeypatch):
    run_returning(monkeypatch, 1, b"", b"something broke")
    with pytest.raises(OutlookError, match="something broke"):
        calendar_mac.read_appointments(datetime(2026, 12, 3), datetime(2026, 12, 4))


def test_missing_calendar_helper(monkeypatch):
    monkeypatch.setattr(audio_mac, "helper_path", lambda name=audio_mac.HELPER_NAME: None)
    with pytest.raises(OutlookError, match="meetbot-calendar"):
        calendar_mac.read_appointments(datetime(2026, 12, 3), datetime(2026, 12, 4))


def test_the_recorders_own_calendar_can_use_the_mac_source(monkeypatch):
    found = calendar_mac.parse_events(json.dumps(EVENTS))
    monkeypatch.setattr(calendar_mac, "read_appointments", lambda start, end: found)
    source = localcal.new_source("mac")
    assert source["name"] == "Mac 行事曆" and source["kind"] == "mac"
    now = datetime(2026, 12, 3, 8, 0).astimezone()
    events = localcal.read_source(source, now)
    assert [e.title for e in events] == ["每週例會", "三樓實體會議"]
    assert events[0].organizer_email == "amy@example.com" and events[0].meeting_url.startswith("https://teams.microsoft.com/meet/")
    meetings = localcal.meeting_dicts({source["id"]: events}, {}, now)
    assert [m["title"] for m in meetings] == ["每週例會", "三樓實體會議"]


def test_the_button_for_the_mac_calendar_is_shown_only_on_a_mac(monkeypatch, tmp_path):
    tk = pytest.importorskip("tkinter")
    import meetbot.desktop.app as appmod
    monkeypatch.setenv("MEETBOT_APP_DIR", str(tmp_path))
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no screen available")
    root.withdraw()
    try:
        monkeypatch.setattr(appmod, "list_devices", lambda: ([], [], None, None))
        app = appmod.App(root, settings_path=tmp_path / "d.json")

        def buttons():
            app._src_sig = None
            app._render_sources(True)
            out = []
            def walk(w):
                for c in w.winfo_children():
                    if c.winfo_class() == "TButton":
                        out.append(str(c.cget("text")))
                    walk(c)
            walk(app.meet_sources)
            return out

        monkeypatch.setattr(appmod, "IS_WINDOWS", False)
        monkeypatch.setattr(appmod, "IS_MAC", True)
        assert buttons() == ["連結 Mac 行事曆（含 Outlook）", "貼上 ICS 連結…"]
        monkeypatch.setattr(appmod, "IS_MAC", False)
        assert buttons() == ["貼上 ICS 連結…"], "Linux: only the ICS link"
        monkeypatch.setattr(appmod, "IS_WINDOWS", True)
        assert buttons() == ["連結本機 Outlook", "貼上 ICS 連結…"]
    finally:
        root.destroy()
