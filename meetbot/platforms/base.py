import asyncio
import logging
import time
from typing import Callable

from playwright.async_api import Frame, Page

log = logging.getLogger(__name__)


class JoinError(Exception):
    """The bot could not get into the meeting (denied, wrong link, lobby timeout, ...)."""


class Platform:
    """One meeting platform's web UI: how to join, how to tell we're in, how to leave.

    Selectors target the English UI; the browser is launched with locale en-US so the text is
    predictable. When a platform changes its UI, these lists are what needs updating.
    """

    name = "base"
    # Whether capture.js should also tap AudioContext output (see capture.js).
    tap_audiocontext = False

    # Selectors that are visible only while we're inside the meeting.
    in_meeting_selectors: list[str] = []
    # Texts that mean we were refused or the meeting is over.
    denied_texts: list[str] = []
    ended_texts: list[str] = []
    # Texts that mean we're still waiting to be let in.
    waiting_texts: list[str] = []
    leave_selectors: list[str] = []
    # Being redirected here means the meeting does not allow anonymous guests.
    login_urls: list[str] = []

    def __init__(self, page: Page, url: str, bot_name: str, on_status: Callable[[str], None]):
        self.page = page
        self.url = url
        self.bot_name = bot_name
        self.on_status = on_status

    @staticmethod
    def matches(url: str) -> bool:
        raise NotImplementedError

    async def join(self, lobby_timeout: float) -> None:
        """Navigate, fill the pre-join screen and wait until admitted. Raises JoinError."""
        raise NotImplementedError

    async def after_join(self) -> None:
        """Hook for anything needed once inside (e.g. Zoom's 'Join Audio' button)."""

    async def in_meeting(self) -> bool:
        return await self.any_visible(self.in_meeting_selectors)

    async def ended_reason(self) -> str | None:
        return await self.find_text(self.ended_texts + self.denied_texts)

    async def leave(self) -> None:
        await self.click_first(self.leave_selectors, timeout=3)

    # ---- helpers -------------------------------------------------------------------------

    def frames(self) -> list[Frame]:
        return self.page.frames

    async def any_visible(self, selectors: list[str]) -> bool:
        return await self.first_visible(selectors, timeout=0) is not None

    async def first_visible(self, selectors: list[str], timeout: float):
        """First visible locator among selectors, searched in every frame. Polls until timeout."""
        deadline = time.monotonic() + timeout
        while True:
            for frame in self.frames():
                for sel in selectors:
                    try:
                        loc = frame.locator(sel).first
                        if await loc.is_visible():
                            return loc
                    except Exception:
                        pass  # frame detached mid-check, invalid selector for this frame, ...
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.5)

    async def wait_prejoin(self, selectors: list[str], timeout: float, extra_failures: list[str] = ()):
        """Wait for the pre-join screen; fail fast if the platform shows an error instead."""
        deadline = time.monotonic() + timeout
        while True:
            loc = await self.first_visible(selectors, timeout=0)
            if loc is not None:
                return loc
            failure = await self.find_text([*self.denied_texts, *extra_failures])
            if failure:
                raise JoinError(f"無法加入會議：{failure}")
            if any(u in self.page.url for u in self.login_urls):
                raise JoinError("此會議要求登入，不允許匿名訪客。請用 `python -m meetbot login` 設定機器人帳號")
            if time.monotonic() >= deadline:
                raise JoinError(f"{timeout:.0f} 秒內沒有出現 {self.name} 的加入畫面")
            await asyncio.sleep(1)

    async def click_first(self, selectors: list[str], timeout: float) -> bool:
        loc = await self.first_visible(selectors, timeout)
        if loc is None:
            return False
        try:
            await loc.click(timeout=3000)
            return True
        except Exception as e:
            log.debug("click failed on %s: %s", loc, e)
            return False

    async def find_text(self, texts: list[str]) -> str | None:
        for frame in self.frames():
            for text in texts:
                try:
                    if await frame.get_by_text(text, exact=False).first.is_visible():
                        return text
                except Exception:
                    pass
        return None

    async def wait_admitted(self, lobby_timeout: float) -> None:
        """Wait in the lobby until in the meeting, refused, or timed out."""
        deadline = time.monotonic() + lobby_timeout
        reported_waiting = False
        while time.monotonic() < deadline:
            if await self.in_meeting():
                return
            denied = await self.find_text(self.denied_texts)
            if denied:
                raise JoinError(f"無法加入會議：{denied}")
            if not reported_waiting and await self.find_text(self.waiting_texts):
                self.on_status("waiting")
                reported_waiting = True
            await asyncio.sleep(1)
        raise JoinError(f"等待主持人允許加入逾時（{int(lobby_timeout)} 秒）")
