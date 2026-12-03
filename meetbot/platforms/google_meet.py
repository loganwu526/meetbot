import re

from .base import JoinError, Platform


class GoogleMeet(Platform):
    name = "google_meet"

    in_meeting_selectors = ['button[aria-label="Leave call"]']
    denied_texts = [
        "You can't join this video call",
        "Someone in the call denied your request",
        "No one responded to your request",
        "You've been removed from the meeting",
        "Check your meeting code",
        "Invalid video call name",
    ]
    ended_texts = [
        "The call has ended",
        "You left the meeting",
        "Return to home screen",
    ]
    waiting_texts = ["Asking to be let in", "Please wait until a meeting host brings you into the call"]
    leave_selectors = ['button[aria-label="Leave call"]']
    login_urls = ["accounts.google.com"]

    @staticmethod
    def matches(url: str) -> bool:
        return "meet.google.com" in url

    @staticmethod
    def normalize(url: str) -> str:
        # Accept a bare meeting code like "abc-defg-hij" as well as a full link.
        if re.fullmatch(r"[a-z]{3}-[a-z]{4}-[a-z]{3}", url.strip()):
            return f"https://meet.google.com/{url.strip()}"
        return url

    async def join(self, lobby_timeout: float) -> None:
        await self.page.goto(self.url, wait_until="domcontentloaded")

        name_input = 'input[aria-label="Your name"]'
        join_buttons = ['button:has-text("Ask to join")', 'button:has-text("Join now")', 'button:has-text("Join anyway")']
        await self.wait_prejoin([name_input, *join_buttons], timeout=60)

        await self.click_first(['button:has-text("Got it")', 'button:has-text("Dismiss")'], timeout=0)

        name = await self.first_visible([name_input], timeout=0)
        if name is not None:
            await name.fill(self.bot_name)

        # Mic and camera off before joining (the fake devices are silent/black anyway).
        await self.click_first(['div[role="button"][aria-label^="Turn off microphone"]',
                                'button[aria-label^="Turn off microphone"]'], timeout=0)
        await self.click_first(['div[role="button"][aria-label^="Turn off camera"]',
                                'button[aria-label^="Turn off camera"]'], timeout=0)

        if not await self.click_first(join_buttons, timeout=10):
            raise JoinError("找不到 Google Meet 的「Ask to join / Join now」按鈕")
        await self.wait_admitted(lobby_timeout)
