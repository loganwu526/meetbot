import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .config import settings

# platform -> (sign-in page, settings field holding the profile directory)
LOGIN_PAGES = {
    "google": ("https://accounts.google.com/", "google_profile_dir"),
    "teams": ("https://teams.microsoft.com/", "teams_profile_dir"),
    "zoom": ("https://zoom.us/signin", "zoom_profile_dir"),
}


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m meetbot", description="會議錄音機器人")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="啟動網頁介面與 API")
    join = sub.add_parser("join", help="立即加入一場會議並錄音（測試用）")
    join.add_argument("url")
    join.add_argument("--name", help="機器人顯示名稱")
    desktop = sub.add_parser("desktop", help="開啟桌面錄音視窗（錄這台電腦的對方聲音和麥克風，不需要機器人）")
    desktop.add_argument("--selftest", metavar="FILE", help="檢查桌面錄音需要的元件是否正常（錄 2 秒、轉成 mp3），結果寫成 JSON 檔")
    desktop.add_argument("--diagnose", nargs="?", const="", metavar="FILE", help="產生一份給支援人員的診斷報告（裝置、設定、日誌、自我檢查）")
    desktop.add_argument("--background", action="store_true", help="開機自動啟動用：設定好行事曆錄音的話就直接縮到系統匣")
    startup = sub.add_parser("startup", help="設定登入 Windows 時自動啟動（常駐）")
    startup.add_argument("action", choices=["on", "off", "status"])
    startup.add_argument("--only", choices=["server", "desktop"], help="只處理其中一個（預設兩個都處理）")
    login = sub.add_parser("login", help="開啟瀏覽器，手動登入機器人專用帳號並保存登入狀態")
    login.add_argument("platform", choices=list(LOGIN_PAGES))
    selftest = sub.add_parser("selftest", help="不需真實會議，檢查錄音功能")
    selftest.add_argument("--zoom-mode", action="store_true", help="同時測試 AudioContext 擷取（Zoom 用）")
    args = parser.parse_args()

    _ensure_stdio(args.cmd)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if sys.platform == "win32":
        # Show Chinese status text correctly in the Windows console.
        sys.stdout.reconfigure(encoding="utf-8")

    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("meetbot.api:app", host=settings.host, port=settings.port)
    elif args.cmd == "join":
        asyncio.run(_join(args.url, args.name))
    elif args.cmd == "desktop":
        if args.diagnose is not None:
            from pathlib import Path

            from .desktop.selftest import diagnose

            target = args.diagnose or str(Path.home() / "MeetBot-診斷報告.txt")
            diagnose(target)
            print(f"診斷報告已寫入 {target}")
            sys.exit(0)
        if args.selftest:
            from .desktop.selftest import run as desktop_selftest

            sys.exit(desktop_selftest(args.selftest))
        from .desktop.app import main as desktop_main

        logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per server check would drown the log
        desktop_main(background=args.background)
    elif args.cmd == "startup":
        sys.exit(_startup(args.action, args.only))
    elif args.cmd == "login":
        asyncio.run(_login(args.platform))
    elif args.cmd == "selftest":
        from .selftest import run_selftest

        sys.exit(0 if asyncio.run(run_selftest(settings, tap_audiocontext=args.zoom_mode)) else 1)


def _ensure_stdio(name: str) -> None:
    """Without a console (pythonw, a launchd or systemd service) there is no stdout/stderr: write them to <app folder>/<name>.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    import os

    from .platform_info import app_dir

    logdir = app_dir()
    logdir.mkdir(parents=True, exist_ok=True)
    logfile = logdir / f"{name}.log"
    if logfile.exists() and logfile.stat().st_size > 5_000_000:  # keep it from growing forever
        logfile.replace(logfile.with_suffix(".old.log"))
    stream = open(logfile, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or stream
    sys.stderr = sys.stderr or stream


def _startup(action: str, only: str | None) -> int:
    from . import startup

    kinds = [only] if only else list(startup.ENTRIES)
    for kind in kinds:
        what = startup.ENTRIES[kind][2]
        if action == "on":
            print(f"已設定登入時自動啟動：{what}\n  {startup.enable(kind)}")
        elif action == "off":
            print(f"已取消：{what}" if startup.disable(kind) else f"本來就沒有設定：{what}")
        else:
            print(f"{'已設定' if startup.is_enabled(kind) else '未設定'}：{what}")
    return 0


async def _login(platform: str) -> None:
    """Open a visible browser on the bot's profile so a person can sign in to the bot account."""
    from playwright.async_api import async_playwright

    url, field = LOGIN_PAGES[platform]
    profile = getattr(settings, field) or Path("profiles") / platform
    profile = Path(profile).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    print(f"請在開啟的瀏覽器中登入機器人帳號，完成後直接關閉瀏覽器。登入狀態會存到：{profile}")
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(profile), channel=settings.browser_channel or None, headless=False, locale="en-US")
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url)
        closed = asyncio.Event()
        context.on("close", lambda _: closed.set())
        await closed.wait()
    print(f"完成。請在 .env 設定：MEETBOT_{field.upper()}={profile}")


async def _join(url: str, name: str | None) -> None:
    from .manager import BotManager

    mgr = BotManager(settings, persist=False)
    session = mgr.submit(url, name)
    task = mgr._tasks[session.id]
    try:
        await asyncio.shield(task)
    except (KeyboardInterrupt, asyncio.CancelledError):
        session.stop_event.set()
        await task
    print(session.to_dict())


if __name__ == "__main__":
    main()
