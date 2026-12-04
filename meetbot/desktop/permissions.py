"""Tells the person why a recording is silent, and where to fix it (macOS: Screen & System Audio Recording, Microphone).

A Mac that has not been given a permission does not fail loudly: the microphone just delivers zeros, and the system
audio can come back empty. So the recorder remembers which sources ever made a sound (`LocalRecorder.heard()`), and these
functions turn that into a message: while recording (a source that is dead after a while) and after it (nothing heard)."""

from __future__ import annotations

import subprocess

from .. import platform_info

DEAD = 0.0002  # peak (0..1) below which a source counts as having made no sound at all (about -74 dB)
LIVE_AFTER = 20.0  # seconds of recording before a dead microphone is reported while it is still running

SCREEN_PANE = "Privacy_ScreenCapture"
MIC_PANE = "Privacy_Microphone"
_SCREEN_PATH = "「系統設定 → 隱私權與安全性 → 螢幕與系統音訊錄製」"
_MIC_PATH = "「系統設定 → 隱私權與安全性 → 麥克風」"
_COREGRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"


def _core_graphics(name: str):
    """A bool function of CoreGraphics, or None when this is not a Mac (or the function is missing)."""
    if not platform_info.IS_MAC:
        return None
    try:
        import ctypes

        fn = getattr(ctypes.cdll.LoadLibrary(_COREGRAPHICS), name)
        fn.restype = ctypes.c_bool
        return fn
    except (OSError, AttributeError):
        return None


def screen_access() -> bool | None:
    """Whether this program may record the screen and system audio. None: cannot tell (not a Mac, or macOS too old)."""
    fn = _core_graphics("CGPreflightScreenCaptureAccess")
    return None if fn is None else bool(fn())


def request_screen_access() -> None:
    """Make macOS show its permission dialog (it only does so the first time; afterwards the setting must be changed by hand)."""
    fn = _core_graphics("CGRequestScreenCaptureAccess")
    if fn is not None:
        fn()


def open_settings(pane: str) -> None:
    """Open System Settings on the page for one permission (macOS only)."""
    if platform_info.IS_MAC:
        subprocess.Popen(["open", f"x-apple.systempreferences:com.apple.preference.security?{pane}"])


def screen_denied_text() -> str:
    return ("沒有「螢幕與系統音訊錄製」權限，所以錄不到對方的聲音（只會錄到你的麥克風）。\n"
            f"請到{_SCREEN_PATH}打開 MeetBotDesktop，然後重新開啟程式。")


def _sys_text() -> str:
    if platform_info.IS_MAC:
        return f"沒有收到對方的聲音。如果對方有說話，請到{_SCREEN_PATH}確認 MeetBotDesktop 已打開，改完要重新開啟程式；也可能是「對方的聲音」選錯裝置。"
    return "沒有收到對方的聲音。如果對方有說話，請確認「對方的聲音」選的是你實際播放聲音的裝置（或選「自動」）。"


def _mic_text() -> str:
    if platform_info.IS_MAC:
        return f"麥克風沒有收到任何聲音。請到{_MIC_PATH}確認 MeetBotDesktop 已打開，改完要重新開啟程式；也可能是選到沒在用的麥克風。"
    if platform_info.IS_WINDOWS:
        return "麥克風沒有收到任何聲音。請到「設定 → 隱私權 → 麥克風」確認允許桌面應用程式使用麥克風，或換選另一支麥克風。"
    return "麥克風沒有收到任何聲音。請確認系統的輸入裝置沒有被靜音，或換選另一支麥克風。"


def notes(heard: dict[str, bool | None], final: bool) -> tuple[str, str | None] | None:
    """(message, settings pane to open or None) for a recording whose sources were heard / not heard, or None when fine.

    `heard` maps "sys" and "mic" to True (made a sound), False (silent the whole time) or None (not recorded).
    While recording (final=False) a quiet other side is normal (the meeting has not started), so only a dead microphone is
    reported; after it (final=True) a silent other side is reported too."""
    sys_dead, mic_dead = heard.get("sys") is False, heard.get("mic") is False
    if not sys_dead and not mic_dead:
        return None
    if not final and not mic_dead:
        return None
    parts = []
    if sys_dead and final:
        parts.append(_sys_text())
    if mic_dead:
        parts.append(_mic_text())
    nothing = not any(v for v in heard.values())
    head = "整段錄音都沒有收到任何聲音。\n" if nothing and final else ""
    pane = None
    if platform_info.IS_MAC:
        pane = SCREEN_PANE if sys_dead and final else MIC_PANE
    return head + "\n".join(parts), pane
