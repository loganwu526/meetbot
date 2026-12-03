"""Entry point of the packaged desktop recorder (MeetBotDesktop.exe). Also runnable as: python desktop_entry.py"""

import logging
import os
import sys
from pathlib import Path


def _log_to_file() -> None:
    """A windowed exe has no console: keep the log in %APPDATA%\\MeetBot\\desktop.log (cut down when it gets big)."""
    from meetbot.platform_info import app_dir

    logdir = app_dir()
    logdir.mkdir(parents=True, exist_ok=True)
    logfile = logdir / "desktop.log"
    if logfile.exists() and logfile.stat().st_size > 2_000_000:
        logfile.replace(logfile.with_suffix(".old.log"))
    stream = open(logfile, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    logging.basicConfig(level=logging.INFO, stream=stream, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per server check would drown everything else


def main() -> int:
    args = sys.argv[1:]
    _log_to_file()
    if "--diagnose" in args:
        from meetbot.desktop.selftest import diagnose
        i = args.index("--diagnose")
        target = args[i + 1] if i + 1 < len(args) else str(Path.home() / "MeetBot-診斷報告.txt")
        diagnose(target)
        return 0
    if "--selftest" in args:
        from meetbot.desktop.selftest import run
        i = args.index("--selftest")
        return run(args[i + 1] if i + 1 < len(args) else "meetbot_selftest.json")
    from meetbot.desktop.app import main as desktop_main
    desktop_main(background="--background" in args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
