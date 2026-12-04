"""The hints for a silent recording (macOS permissions) and the recorder's memory of which source made a sound."""
import pytest

from meetbot import platform_info
from meetbot.desktop import permissions
from meetbot.desktop.audio import LocalRecorder, _Track
from meetbot.desktop.audio_types import Device


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.setattr(platform_info, "IS_MAC", True)
    monkeypatch.setattr(platform_info, "IS_WINDOWS", False)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(platform_info, "IS_MAC", False)
    monkeypatch.setattr(platform_info, "IS_WINDOWS", True)


def test_everything_heard_is_fine(mac):
    assert permissions.notes({"sys": True, "mic": True}, final=True) is None
    assert permissions.notes({"sys": None, "mic": True}, final=True) is None


def test_nothing_heard_on_a_mac_points_at_both_permissions_and_opens_screen_recording(mac):
    text, pane = permissions.notes({"sys": False, "mic": False}, final=True)
    assert "整段錄音都沒有收到任何聲音" in text
    assert "螢幕與系統音訊錄製" in text and "麥克風" in text
    assert pane == permissions.SCREEN_PANE


def test_a_dead_microphone_alone_opens_the_microphone_page(mac):
    text, pane = permissions.notes({"sys": True, "mic": False}, final=True)
    assert "麥克風" in text and "整段錄音" not in text
    assert pane == permissions.MIC_PANE


def test_a_quiet_other_side_is_reported_only_at_the_end(mac):
    assert permissions.notes({"sys": False, "mic": True}, final=False) is None  # the meeting may not have started yet
    text, pane = permissions.notes({"sys": False, "mic": True}, final=True)
    assert "對方的聲音" in text and pane == permissions.SCREEN_PANE


def test_while_recording_only_a_dead_microphone_is_reported(mac):
    assert permissions.notes({"sys": False, "mic": False}, final=False)[1] == permissions.MIC_PANE
    assert "對方的聲音" not in permissions.notes({"sys": False, "mic": False}, final=False)[0]


def test_other_systems_get_text_but_no_settings_page(windows):
    text, pane = permissions.notes({"sys": False, "mic": False}, final=True)
    assert pane is None and "設定 → 隱私權 → 麥克風" in text


def test_no_screen_access_answer_off_a_mac(windows):
    assert permissions.screen_access() is None


def test_open_settings_does_nothing_off_a_mac(windows, monkeypatch):
    opened = []
    monkeypatch.setattr(permissions.subprocess, "Popen", lambda *a, **k: opened.append(a))
    permissions.open_settings(permissions.SCREEN_PANE)
    assert opened == []


def test_open_settings_asks_macos_for_the_right_page(mac, monkeypatch):
    opened = []
    monkeypatch.setattr(permissions.subprocess, "Popen", lambda cmd, **k: opened.append(cmd))
    permissions.open_settings(permissions.MIC_PANE)
    assert opened == [["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"]]


def test_the_recorder_knows_which_sources_made_a_sound(tmp_path):
    rec = LocalRecorder(tmp_path, None, Device(0, "mic", 16000, 1))
    dev = Device(0, "x", 16000, 1)
    sys_track, mic_track = _Track(dev, tmp_path / "sys.raw", 0.0), _Track(dev, tmp_path / "mic.raw", 0.0)
    rec.tracks = {"sys": sys_track, "mic": mic_track}
    assert rec.heard() == {"sys": False, "mic": False}
    sys_track.peak = 0.3
    assert rec.heard() == {"sys": True, "mic": False}
    mic_track.peak = 0.00001  # below the floor of a real microphone: still dead
    assert rec.heard()["mic"] is False
    mic_track.peak = 0.01
    assert rec.heard() == {"sys": True, "mic": True}
    for t in (sys_track, mic_track):
        t.close(0.0)


def test_a_source_that_is_not_recorded_is_none(tmp_path):
    rec = LocalRecorder(tmp_path, None, Device(0, "mic", 16000, 1))
    dev = Device(0, "x", 16000, 1)
    t = _Track(dev, tmp_path / "mic.raw", 0.0)
    rec.tracks = {"mic": t}
    assert rec.heard() == {"sys": None, "mic": False}
    t.close(0.0)
