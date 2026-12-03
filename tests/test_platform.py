"""Folders, notifications and the start-at-login entries for each operating system.
The three systems are imitated by switching the flags of platform_info / startup, so this runs anywhere."""

import plistlib
import sys
from pathlib import Path

import pytest

from meetbot import platform_info as pi
from meetbot import startup


@pytest.fixture
def as_os(monkeypatch):
    def switch(name: str):
        for mod in (pi, startup):
            monkeypatch.setattr(mod, "IS_WINDOWS", name == "windows", raising=False)
            monkeypatch.setattr(mod, "IS_MAC", name == "mac", raising=False)
            monkeypatch.setattr(mod, "IS_LINUX", name == "linux", raising=False)
    return switch


def test_app_dir_per_system(monkeypatch, tmp_path, as_os):
    monkeypatch.delenv("MEETBOT_APP_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    as_os("windows")
    assert pi.app_dir() == tmp_path / "roaming" / "MeetBot"
    as_os("mac")
    assert pi.app_dir() == tmp_path / "home" / "Library" / "Application Support" / "MeetBot"
    as_os("linux")
    assert pi.app_dir() == tmp_path / "xdg" / "MeetBot"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert pi.app_dir() == tmp_path / "home" / ".config" / "MeetBot"


def test_app_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("MEETBOT_APP_DIR", str(tmp_path / "x"))
    assert pi.app_dir() == tmp_path / "x"


def test_fonts_have_a_value_everywhere(as_os):
    for name in ("windows", "mac", "linux"):
        as_os(name)
        assert pi.ui_font() and pi.mono_font()


def test_applescript_string_is_escaped():
    text = pi._applescript('他說 "好" \\ 然後\n換行')
    assert text.startswith('"') and text.endswith('"')
    assert '\\"好\\"' in text and "\\\\" in text and "\n" not in text


def test_notify_does_not_crash_without_tools(monkeypatch, as_os):
    as_os("linux")
    monkeypatch.setattr(pi.shutil, "which", lambda name: None)
    assert pi.notify("a", "b") is False
    as_os("windows")
    assert pi.notify("a", "b") is False


def test_notify_calls_the_right_tool(monkeypatch, as_os):
    calls = []
    monkeypatch.setattr(pi.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
    monkeypatch.setattr(pi.shutil, "which", lambda name: "/usr/bin/" + name)
    as_os("mac")
    assert pi.notify("標題", "內容") is True and calls[-1][0] == "osascript"
    as_os("linux")
    assert pi.notify("標題", "內容") is True and calls[-1][0] == "notify-send" and calls[-1][-2:] == ["標題", "內容"]


COMMAND = ["/opt/My Apps/python3", "-m", "meetbot", "desktop", "--background"]
WORKDIR = "/home/小明/My Apps/Seameet"


def test_linux_autostart_file(tmp_path, as_os, monkeypatch):
    as_os("linux")
    path = tmp_path / "meetbot-desktop.desktop"
    startup._write_linux(path, "desktop", COMMAND, WORKDIR)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("[Desktop Entry]") and "Type=Application" in text and "Terminal=false" in text
    assert f"Path={WORKDIR}" in text
    exec_line = next(l for l in text.splitlines() if l.startswith("Exec="))
    assert startup.parse_exec(exec_line[5:]) == COMMAND  # a path with a space survives the quoting
    monkeypatch.setenv("MEETBOT_STARTUP_DIR", str(tmp_path))
    program, args = startup.describe("desktop")
    assert program == COMMAND[0] and args == "-m meetbot desktop --background"


def test_exec_line_quotes_awkward_characters(tmp_path, monkeypatch):
    awkward = ["/bin/x", 'a "quoted" $HOME `cmd` back\\slash', "plain-arg_1.0", "", "中文 路徑/檔案"]
    path = tmp_path / "x.desktop"
    startup._write_linux(path, "desktop", awkward, "/tmp")
    exec_line = next(l for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("Exec="))
    assert startup.parse_exec(exec_line[5:]) == awkward


def test_mac_launch_agent(tmp_path, as_os, monkeypatch):
    as_os("mac")
    monkeypatch.setenv("MEETBOT_APP_DIR", str(tmp_path / "app"))
    (tmp_path / "app").mkdir()
    path = tmp_path / "com.meetbot.desktop.plist"
    startup._write_mac(path, "desktop", COMMAND, WORKDIR)
    plist = plistlib.loads(path.read_bytes())
    assert plist["Label"] == "com.meetbot.desktop" and plist["ProgramArguments"] == COMMAND
    assert plist["RunAtLoad"] is True and plist["WorkingDirectory"] == WORKDIR and plist["KeepAlive"] is False
    monkeypatch.setenv("MEETBOT_STARTUP_DIR", str(tmp_path))
    program, args = startup.describe("desktop")
    assert program == COMMAND[0] and args.endswith("--background")


def test_enable_disable_roundtrip_on_this_system(tmp_path, monkeypatch):
    """The real thing on whatever system runs the tests (a throw-away startup folder)."""
    monkeypatch.setenv("MEETBOT_STARTUP_DIR", str(tmp_path))
    monkeypatch.setenv("MEETBOT_APP_DIR", str(tmp_path / "app"))
    assert not startup.is_enabled("desktop")
    path = startup.enable("desktop")
    assert path.exists() and startup.is_enabled("desktop")
    program, args = startup.describe("desktop")
    assert Path(program).exists() and "--background" in args
    assert startup.disable("desktop") is True and not startup.is_enabled("desktop")
    assert startup.disable("desktop") is False


def test_file_names_differ_per_system(as_os):
    names = {}
    for name in ("windows", "mac", "linux"):
        as_os(name)
        names[name] = startup._file_name("desktop")
    assert names["windows"].endswith(".lnk") and names["mac"].endswith(".plist") and names["linux"].endswith(".desktop")
