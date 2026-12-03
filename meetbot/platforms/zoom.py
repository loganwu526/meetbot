import re
from urllib.parse import parse_qs, urlparse

from .base import JoinError, Platform


class Zoom(Platform):
    name = "zoom"
    # Zoom's web client decodes audio itself and plays it through Web Audio.
    tap_audiocontext = True

    in_meeting_selectors = [
        'button[aria-label="Leave"]',
        "button.footer__leave-btn",
    ]
    denied_texts = [
        "You have been removed from this meeting",
        "The host has removed you",
        "This meeting link is invalid",
        "Invalid meeting ID",
    ]
    ended_texts = [
        "This meeting has been ended by host",
        "The meeting has been ended",
        "This meeting has ended",
    ]
    waiting_texts = [
        "Please wait, the meeting host will let you in soon",
        "Waiting for the host to start this meeting",
        "Host has joined. We've let them know you're here",
    ]
    leave_selectors = in_meeting_selectors
    login_urls = ["zoom.us/signin", "zoom.com/signin"]

    @staticmethod
    def matches(url: str) -> bool:
        return "zoom.us" in url or "zoom.com" in url

    @staticmethod
    def normalize(url: str) -> str:
        """Rewrite any Zoom meeting link to the web client: https://<host>/wc/join/<id>?pwd=..."""
        parsed = urlparse(url)
        m = re.search(r"/(?:j|w|wc/join|wc)/(\d{9,12})", parsed.path)
        if not m:
            return url
        pwd = parse_qs(parsed.query).get("pwd", [None])[0]
        host = parsed.netloc or "app.zoom.us"
        return f"https://{host}/wc/join/{m.group(1)}" + (f"?pwd={pwd}" if pwd else "")

    async def join(self, lobby_timeout: float) -> None:
        await self.page.goto(self.url, wait_until="domcontentloaded")

        # Cookie banner: decline non-essential cookies.
        await self.click_first(["#onetrust-reject-all-handler"], timeout=5)

        name_input = "#input-for-name"
        await self.wait_prejoin([name_input, "#input-for-pwd"], timeout=60,
                                extra_failures=["Sign in to join", "captcha"])

        pwd = await self.first_visible(["#input-for-pwd"], timeout=0)
        if pwd is not None and not await pwd.input_value():
            raise JoinError("此 Zoom 會議需要密碼，請貼上含 pwd= 參數的完整邀請連結")

        await (await self.first_visible([name_input], timeout=5)).fill(self.bot_name)

        await self.click_first(['#preview-audio-control-button[aria-label="Mute"]'], timeout=0)
        await self.click_first(['#preview-video-control-button[aria-label="Stop Video"]'], timeout=0)

        if not await self.click_first(["button.preview-join-button", 'button:has-text("Join")'], timeout=10):
            raise JoinError("找不到 Zoom 的「Join」按鈕")

        if await self.find_text(["captcha", "I'm not a robot"]):
            raise JoinError("Zoom 要求驗證碼（CAPTCHA），機器人無法自動處理")
        await self.wait_admitted(lobby_timeout)

    async def after_join(self) -> None:
        # Without "Join Audio" the web client receives no audio at all.
        await self.click_first(['button:has-text("Join Audio by Computer")', 'button:has-text("Join with Computer Audio")'],
                               timeout=20)

    async def leave(self) -> None:
        if await self.click_first(self.leave_selectors, timeout=3):
            # Hosts see "End Meeting for All" too; only ever pick "Leave Meeting".
            await self.click_first(['button:has-text("Leave Meeting")'], timeout=2)
