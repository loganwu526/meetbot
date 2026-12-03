from urllib.parse import parse_qs, urlparse

from .base import JoinError, Platform


class Teams(Platform):
    name = "teams"

    in_meeting_selectors = [
        "#hangup-button",
        'button[data-tid="hangup-main-btn"]',
        'button[aria-label="Leave"]',
    ]
    denied_texts = [
        "Sorry, but you were denied access to the meeting",
        "You've been removed from this meeting",
        "Your request to join was declined",
    ]
    ended_texts = [
        "The meeting has ended",
        "You left the meeting",
        "Rejoin",
    ]
    waiting_texts = [
        "Someone in the meeting should let you in soon",
        "When the meeting starts, we'll let people know you're waiting",
        "We've let people in the meeting know you're waiting",
    ]
    leave_selectors = in_meeting_selectors
    login_urls = ["login.microsoftonline.com", "login.live.com"]

    @staticmethod
    def matches(url: str) -> bool:
        return "teams.microsoft.com" in url or "teams.live.com" in url

    async def join(self, lobby_timeout: float) -> None:
        await self.page.goto(self.url, wait_until="domcontentloaded")

        # Meeting links redirect to a launcher page ("Continue on this browser / Join on the Teams app").
        # Its button does nothing in an automated browser, so open its web-join target directly.
        try:
            await self.page.wait_for_url("**/launcher.html**", timeout=15000)
        except Exception:
            pass  # already a direct web link
        target = parse_qs(urlparse(self.page.url).query).get("url", [None])[0]
        if target:
            parsed = urlparse(self.page.url)
            await self.page.goto(f"{parsed.scheme}://{parsed.netloc}{target}", wait_until="domcontentloaded")

        name_input = ['input[data-tid="prejoin-display-name-input"]', 'input[placeholder="Type your name"]']
        join_button = ['button[data-tid="prejoin-join-button"]', 'button:has-text("Join now")']
        # The web client takes a while to boot for anonymous guests.
        await self.wait_prejoin([*name_input, *join_button], timeout=120,
                                extra_failures=["This meeting link is invalid", "We couldn't find this meeting"])

        name = await self.first_visible(name_input, timeout=0)
        if name is not None:
            await name.fill(self.bot_name)

        # Turn camera and mic off. Teams renders these as switches with aria-checked.
        for label in ("Camera", "Microphone"):
            await self.click_first(
                [f'[role="switch"][aria-checked="true"][title*="{label}" i]',
                 f'[role="switch"][aria-checked="true"][aria-label*="{label}" i]',
                 f'[data-tid="toggle-{"video" if label == "Camera" else "mute"}"][aria-checked="true"]'],
                timeout=0,
            )

        if not await self.click_first(join_button, timeout=10):
            raise JoinError("找不到 Teams 的「Join now」按鈕")
        await self.wait_admitted(lobby_timeout)

    async def leave(self) -> None:
        if await self.click_first(self.leave_selectors, timeout=3):
            # Organizers get a "Leave / End meeting" menu; never end the meeting for everyone.
            await self.click_first(['button:has-text("Leave")', '[role="menuitem"]:has-text("Leave")'], timeout=2)
