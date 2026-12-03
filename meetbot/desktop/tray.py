"""System-tray icon for the resident desktop recorder. Clicks are reported through a callback (any thread)."""

from typing import Callable

from ..platform_info import IS_MAC

try:
    if IS_MAC:  # pystray wants the main thread on macOS, which Tk already uses: no tray there (Dock icon + notifications)
        raise ImportError("no tray on macOS")
    import pystray
    from PIL import Image, ImageDraw
except Exception:  # not installed, or no tray backend on this Linux desktop: the window just stays where it is
    pystray = None
    try:
        from PIL import Image, ImageDraw
    except Exception:  # pragma: no cover
        Image = ImageDraw = None


def _icon_image(recording: bool):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(220, 38, 38, 255) if recording else (37, 99, 235, 255))
    if recording:
        d.ellipse((22, 22, 42, 42), fill=(255, 255, 255, 255))
    else:  # a small microphone shape
        d.rounded_rectangle((26, 14, 38, 36), radius=6, fill=(255, 255, 255, 255))
        d.arc((20, 24, 44, 46), 0, 180, fill=(255, 255, 255, 255), width=3)
        d.line((32, 46, 32, 52), fill=(255, 255, 255, 255), width=3)
    return img


class Tray:
    """Menu: show window / status line / quit. `on_action` gets "show" or "quit"."""

    available = pystray is not None

    def __init__(self, on_action: Callable[[str], None]):
        self._on_action = on_action
        self._status = "MeetBot 桌面錄音"
        self._recording = False
        self._icon = None

    def start(self) -> bool:
        if pystray is None:
            return False
        menu = pystray.Menu(
            pystray.MenuItem("開啟視窗", lambda *_: self._on_action("show"), default=True),
            pystray.MenuItem(lambda _: self._status, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("結束 MeetBot 桌面錄音", lambda *_: self._on_action("quit")),
        )
        try:
            self._icon = pystray.Icon("meetbot", _icon_image(False), self._title(), menu)
            self._icon.run_detached()
        except Exception:  # e.g. a Linux desktop without a status-icon area: carry on without a tray
            self._icon = None
            return False
        return True

    def _title(self) -> str:
        return self._status[:120]  # Windows cuts tooltips at 127 characters

    def update(self, status: str, recording: bool) -> None:
        if self._icon is None:
            return
        changed_icon = recording != self._recording
        if status == self._status and not changed_icon:
            return
        self._status, self._recording = status, recording
        try:
            if changed_icon:
                self._icon.icon = _icon_image(recording)
            self._icon.title = self._title()
            self._icon.update_menu()
        except Exception:
            pass

    def notify(self, message: str, title: str = "MeetBot") -> None:
        if self._icon is not None:
            try:
                self._icon.notify(message, title)
            except Exception:
                pass

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
