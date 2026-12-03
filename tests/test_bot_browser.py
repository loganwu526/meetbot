"""Starting the bot's browser: Chrome if installed, otherwise Playwright's Chromium; headless on a screenless Linux."""

import asyncio
import types

import pytest

from meetbot import bot
from meetbot.config import Settings
from meetbot.platforms import JoinError


class FakeContext:
    def __init__(self):
        self.pages = []
        self.sent = []

    async def new_page(self):
        outer = self

        class Page:
            async def evaluate(self, js):
                return "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/126.0.0.0 Safari/537.36"
        page = Page()
        self.pages.append(page)
        return page

    async def new_cdp_session(self, page):
        outer = self

        class Session:
            async def send(self, method, params):
                outer.sent.append((method, params))
        return Session()


def fake_playwright(fail_with=None, fail_for_channel=None):
    calls = []

    async def launch(user_data_dir, channel=None, **kwargs):
        calls.append((channel, kwargs))
        if fail_with and (fail_for_channel is None or channel == fail_for_channel):
            raise RuntimeError(fail_with)
        return FakeContext()

    return types.SimpleNamespace(chromium=types.SimpleNamespace(launch_persistent_context=launch)), calls


def run(coro):
    return asyncio.run(coro)


def test_uses_chrome_when_it_is_installed(tmp_path):
    pw, calls = fake_playwright()
    run(bot.launch_browser(pw, tmp_path, Settings(browser_channel="chrome"), ["--x"]))
    assert calls[0][0] == "chrome" and calls[0][1]["args"] == ["--x"] and len(calls) == 1


def test_falls_back_to_playwrights_chromium(tmp_path):
    pw, calls = fake_playwright("BrowserType.launch_persistent_context: Chromium distribution 'chrome' is not found at /opt/google/chrome/chrome", "chrome")
    run(bot.launch_browser(pw, tmp_path, Settings(browser_channel="chrome"), []))
    assert [c[0] for c in calls] == ["chrome", None]


def test_clear_message_when_no_browser_exists_at_all(tmp_path):
    pw, _ = fake_playwright("Executable doesn't exist at /root/.cache/ms-playwright/chromium-1140/chrome-linux/chrome")
    with pytest.raises(JoinError) as e:
        run(bot.launch_browser(pw, tmp_path, Settings(browser_channel="chrome"), []))
    assert "playwright install chromium" in str(e.value)
    pw, _ = fake_playwright("Executable doesn't exist at /root/x")
    with pytest.raises(JoinError) as e:
        run(bot.launch_browser(pw, tmp_path, Settings(browser_channel=""), []))
    assert "playwright install chromium" in str(e.value)


def test_other_errors_are_not_swallowed(tmp_path):
    pw, _ = fake_playwright("Target page, context or browser has been closed")
    with pytest.raises(RuntimeError, match="closed"):
        run(bot.launch_browser(pw, tmp_path, Settings(), []))


def test_headless_decision(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(bot, "IS_LINUX", True)
    assert bot.effective_headless(Settings(headless=False)) is True, "a Linux machine without a screen must run headless"
    monkeypatch.setenv("DISPLAY", ":0")
    assert bot.effective_headless(Settings(headless=False)) is False
    assert bot.effective_headless(Settings(headless=True)) is True
    monkeypatch.delenv("DISPLAY")
    monkeypatch.setattr(bot, "IS_LINUX", False)
    assert bot.effective_headless(Settings(headless=False)) is False, "Windows and macOS always have a screen session"


def test_headless_browser_stops_calling_itself_headless(tmp_path):
    pw, calls = fake_playwright()
    ctx = run(bot.launch_browser(pw, tmp_path, Settings(headless=True), []))
    assert calls[0][1]["headless"] is True
    method, params = ctx.sent[0]
    assert method == "Network.setUserAgentOverride" and "HeadlessChrome" not in params["userAgent"] and "Chrome/126" in params["userAgent"]


def test_a_visible_browser_is_left_alone(tmp_path):
    pw, _ = fake_playwright()
    ctx = run(bot.launch_browser(pw, tmp_path, Settings(headless=False), []))
    assert ctx.sent == []
