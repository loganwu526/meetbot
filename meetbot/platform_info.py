"""Where we are running (Windows, macOS or Linux) and the few things that differ: folders, fonts, opening a folder,
desktop notifications. Everything else asks this module instead of looking at sys.platform itself."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
APP_NAME = "MeetBot"


def app_dir() -> Path:
    """Per-user folder for settings and logs. MEETBOT_APP_DIR overrides it (tests, portable installs)."""
    override = os.environ.get("MEETBOT_APP_DIR")
    if override:
        return Path(override)
    if IS_WINDOWS:
        return Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP_NAME


def default_recordings_dir() -> Path:
    """Where the desktop recorder keeps its mp3 files by default."""
    docs = Path.home() / "Documents"
    return (docs if docs.exists() or IS_WINDOWS else Path.home()) / "MeetBot錄音"


def ui_font() -> str:
    """A font that has Chinese glyphs. Tk falls back on its own when the name is unknown."""
    if IS_WINDOWS:
        return "Microsoft JhengHei UI"
    if IS_MAC:
        return "PingFang TC"
    return "Noto Sans CJK TC"


def mono_font() -> str:
    return "Consolas" if IS_WINDOWS else ("Menlo" if IS_MAC else "DejaVu Sans Mono")


def open_folder(path: Path) -> None:
    """Show a folder in the system's file manager."""
    path.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        os.startfile(path)  # noqa: S606
    elif IS_MAC:
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def notify(title: str, message: str) -> bool:
    """A desktop notification without a tray icon (macOS and Linux). False when nothing could be shown."""
    try:
        if IS_MAC:
            script = f'display notification {_applescript(message)} with title {_applescript(title)}'
            subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if IS_LINUX and shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", APP_NAME, title, message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except OSError:
        pass
    return False


def _applescript(text: str) -> str:
    """A string literal for AppleScript: backslashes and double quotes escaped."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def no_window_flags() -> int:
    """subprocess creationflags that keep a console window from flashing up (Windows only; 0 elsewhere)."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0


def project_dir() -> Path:
    return Path(__file__).resolve().parent.parent
