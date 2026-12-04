"""Checks that everything the desktop recorder needs works in THIS installation (used on the packaged program).

Run:  MeetBotDesktop --selftest result.json     (or python -m meetbot desktop --selftest result.json)
Writes a JSON report (a windowed program has no console to print to) and exits 0 when everything passed.
Records 2 seconds from the default devices and mixes them to an mp3; nothing is uploaded or sent anywhere.

MEETBOT_SELFTEST_NO_AUDIO=1 skips the steps that need a sound card (build servers have none).
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

from ..platform_info import IS_LINUX, IS_MAC, IS_WINDOWS, no_window_flags


def run(outfile: str) -> int:
    results: list[dict] = []
    no_audio = os.environ.get("MEETBOT_SELFTEST_NO_AUDIO") == "1"

    def step(name: str, fn) -> None:
        t = time.time()
        try:
            detail = fn()
            results.append({"step": name, "ok": True, "detail": detail, "seconds": round(time.time() - t, 2)})
        except Exception as e:
            results.append({"step": name, "ok": False, "detail": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-600:]})

    def imports():
        import httpx  # noqa: F401
        import numpy  # noqa: F401
        import tkinter  # noqa: F401
        from PIL import Image  # noqa: F401

        from . import audio, direct  # direct: upload, transcription follow-up and mail, which must work without the server's libraries
        direct.make_mailer({"smtp_host": "x", "mail_from": "a@b.c"})
        return f"tkinter, numpy, Pillow, httpx; audio backend: {audio.backend.NAME}; upload and mail ready"

    def ffmpeg():
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                             creationflags=no_window_flags()).stdout.splitlines()[0]
        return out[:60]

    devices = {}

    def device_list():
        if no_audio:
            return "skipped (no sound card on this machine)"
        from .audio import list_devices
        loops, mics, dl, dm = list_devices()
        devices.update(loop=dl, loops=loops, mic=dm)
        return f"{len(loops)} source(s) for the other side, {len(mics)} microphone(s); default: {dl.name if dl else None} / {dm.name if dm else None}"

    def record_and_mix():
        if no_audio:
            return "skipped (no sound card on this machine)"
        from .audio import LocalRecorder, auto_loopbacks
        loops = auto_loopbacks(devices.get("loops") or [])
        if not loops and devices.get("mic") is None:
            raise RuntimeError("no audio device to record from")
        work = Path(tempfile.mkdtemp(prefix="meetbot_selftest_"))
        rec = LocalRecorder(work / "w", loops or None, devices.get("mic"))  # every playback device, as the window does
        rec.start()
        time.sleep(2.2)
        rec.stop()
        out = work / "test.mp3"
        rec.mix(out, "mp3", False)
        import imageio_ffmpeg
        info = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(out)], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", creationflags=no_window_flags()).stderr
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info)
        seconds = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0
        if not out.exists() or out.stat().st_size < 1000 or not 1.5 < seconds < 3.5:
            raise RuntimeError(f"unexpected result: size={out.stat().st_size if out.exists() else 0}, length={seconds}s")
        return f"mp3 of {seconds:.1f} s, {out.stat().st_size} bytes"

    def tray_icon():
        from .tray import _icon_image
        img = _icon_image(True)
        return f"icon {img.size}"

    def startup_shortcut():
        from .. import startup
        with tempfile.TemporaryDirectory() as d:  # never touch the real startup folder
            old = os.environ.get("MEETBOT_STARTUP_DIR")
            os.environ["MEETBOT_STARTUP_DIR"] = d
            try:
                path = startup.enable("desktop")
                program, args = startup.describe("desktop")
                startup.disable("desktop")
            finally:
                if old is None:
                    os.environ.pop("MEETBOT_STARTUP_DIR", None)
                else:
                    os.environ["MEETBOT_STARTUP_DIR"] = old
        if startup.FROZEN and Path(program).resolve() != Path(sys.executable).resolve():
            raise RuntimeError(f"startup entry points to {program}, not this program")
        if "--background" not in args:
            raise RuntimeError(f"unexpected startup arguments: {args}")
        return f"startup entry created and removed ({path.suffix or path.name}: {Path(program).name} {args})"

    def calendar_parsing():
        from datetime import datetime, timedelta, timezone

        from ..calendar_core import parse_ics
        nl = chr(10)
        ics = nl.join([
            "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//t//EN",
            "BEGIN:VEVENT", "UID:a", "SUMMARY:每週例會",
            "DTSTART;TZID=Taipei Standard Time:20260101T100000", "DTEND;TZID=Taipei Standard Time:20260101T110000",
            "RRULE:FREQ=WEEKLY", "LOCATION:https://teams.microsoft.com/meet/431877307142980?p=abc",
            "ORGANIZER;CN=Amy:mailto:amy@example.com", "END:VEVENT", "END:VCALENDAR", ""])
        now = datetime.now(timezone.utc)
        events = parse_ics(ics, "s", "t", now, now + timedelta(days=15))
        if len(events) < 2:
            raise RuntimeError(f"a weekly meeting should show up at least twice in 15 days, got {len(events)}")
        if not events[0].meeting_url or events[0].organizer_email != "amy@example.com":
            raise RuntimeError("meeting link or organizer not read")
        return f"weekly meeting expanded to {len(events)} occurrences; link and organizer read"

    def outlook_com():
        import pythoncom  # noqa: F401
        import win32com.client

        try:
            win32com.client.GetActiveObject("Outlook.Application")
            running = "Outlook is running"
        except Exception:
            running = "Outlook is not running (fine: it only has to be open when the calendar is connected)"
        return f"win32com / pythoncom load; {running}"

    def system_audio_tools():
        """What the other side's sound needs on this system."""
        if IS_LINUX:
            import shutil
            missing = [t for t in ("pactl", "parec") if not shutil.which(t)]
            if missing:
                raise RuntimeError(f"missing {', '.join(missing)}: install pulseaudio-utils")
            return "pactl and parec found"
        if IS_MAC:
            from . import audio_mac
            names = ("meetbot-sysaudio", "meetbot-micusers", "meetbot-calendar")
            found = {n: audio_mac.helper_path(n) for n in names}
            missing = [n for n, p in found.items() if p is None]
            if missing:
                raise RuntimeError(f"helper program(s) missing: {', '.join(missing)} (build them with native/macos/build.sh)")
            r = subprocess.run([str(found["meetbot-micusers"]), "--ignore", "1"], capture_output=True, text=True, timeout=15)
            if r.returncode not in (0, 4):  # 4 = macOS older than 14.2
                raise RuntimeError(f"meetbot-micusers exited with {r.returncode}: {r.stderr.strip()[:150]}")
            version = ".".join(map(str, audio_mac.macos_version()))
            return (f"macOS {version}: helpers found; system audio via ScreenCaptureKit "
                    f"{'available' if audio_mac.sck_available() else 'NOT available (needs macOS 13+)'}; "
                    f"meeting-end detection {'available' if r.returncode == 0 else 'not available (needs macOS 14.2+)'}")
        return "WASAPI loopback (built into Windows)"

    step("imports", imports)
    step("calendar (ICS) parsing", calendar_parsing)
    if IS_WINDOWS:
        step("Outlook (COM) support", outlook_com)
    step("system audio tools", system_audio_tools)
    step("ffmpeg", ffmpeg)
    step("audio devices", device_list)
    step("record 2 s and mix to mp3", record_and_mix)
    step("tray icon", tray_icon)
    step("startup entry", startup_shortcut)

    ok = all(r["ok"] for r in results)
    report = {"ok": ok, "frozen": bool(getattr(sys, "frozen", False)), "platform": sys.platform, "python": sys.version.split()[0], "steps": results}
    Path(outfile).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if ok else 1


def diagnose(outfile: str) -> int:
    """A plain-text report for support: system, devices, helpers, recent log lines, calendar names (never links or
    passwords) and the self-test. Testers send this one file."""
    import platform

    from ..platform_info import app_dir

    lines = [f"MeetBot 診斷報告  {time.strftime('%Y-%m-%d %H:%M:%S')}", "=" * 60,
             f"系統: {platform.platform()}", f"Python: {sys.version.split()[0]} ({'打包版' if getattr(sys, 'frozen', False) else '原始碼'})",
             f"設定資料夾: {app_dir()}", ""]

    def section(title: str, fn) -> None:
        lines.append(f"--- {title} ---")
        try:
            result = fn()
            lines.extend(result if isinstance(result, list) else [str(result)])
        except Exception as e:
            lines.append(f"(失敗) {type(e).__name__}: {e}")
        lines.append("")

    def devices():
        from .audio import auto_loopbacks, list_devices
        loops, mics, dl, dm = list_devices()
        out = [f"對方的聲音（{len(loops)}）:"] + [f"  {'*' if dl and d.id == dl.id and d.index == dl.index else ' '} {d.name}  [{d.rate} Hz, {d.channels}ch]" for d in loops]
        out += [f"麥克風（{len(mics)}）:"] + [f"  {'*' if dm and d.index == dm.index else ' '} {d.name}  [{d.rate} Hz, {d.channels}ch]" for d in mics]
        out.append("「自動」會錄: " + (", ".join(d.name for d in auto_loopbacks(loops)) or "（沒有）"))
        return out

    def permissions_section():
        import os

        from . import permissions

        out = []
        if sys.platform == "darwin":
            access = permissions.screen_access()
            out.append("螢幕與系統音訊錄製（這個程序）: " + ("已允許" if access else "未允許" if access is False else "無法判斷"))
        from_terminal = sys.stdin is not None and sys.stdin.isatty()
        out.append(f"從終端機執行: {'是' if from_terminal else '否'}" + (f"（{os.environ.get('TERM_PROGRAM')}）" if os.environ.get("TERM_PROGRAM") else ""))
        if from_terminal and sys.platform == "darwin":
            out.append("注意：從終端機執行時，macOS 檢查的是「終端機」的權限，不是 MeetBotDesktop 的。"
                       "下面「自我檢查」的錄音失敗只代表終端機沒有權限；要確認程式本身，請從 Finder 開啟程式再按「開始錄音」。")
        exe = Path(sys.executable).resolve()
        out.append(f"程式位置: {exe}")
        return out

    def mic_users():
        from .micuse import other_programs_using_mic
        users = other_programs_using_mic()
        return "這個系統無法查詢" if users is None else ("現在使用麥克風的其他程式: " + (", ".join(users) or "（沒有）"))

    def settings():
        data = json.loads((app_dir() / "desktop.json").read_text(encoding="utf-8"))
        keep = {k: v for k, v in data.items() if k in ("auto_calendar", "auto_upload", "split_channels", "loopback_auto", "loopback_name",
                                                         "mic_name", "quiet_seconds", "end_grace_seconds")}
        keep["伺服器網址"] = "有設定" if data.get("server_url") else "（空）"
        keep["連結的行事曆"] = [f"{s.get('kind')}: {s.get('name')}" for s in data.get("local_sources", [])]  # no links
        keep["勾選的會議數"] = len(data.get("local_selected", {}))
        return [f"{k}: {v}" for k, v in keep.items()]

    def log_tail():
        text = (app_dir() / "desktop.log").read_text(encoding="utf-8", errors="replace").splitlines()
        return text[-40:] or ["（空的）"]

    def selftest_result():
        import tempfile
        path = Path(tempfile.mkdtemp()) / "r.json"
        code = run(str(path))
        report = json.loads(path.read_text(encoding="utf-8"))
        return [f"結果: {'全部通過' if code == 0 else '有項目失敗'}"] + [f"  [{'OK' if s['ok'] else '失敗'}] {s['step']}: {s['detail'][:150]}" for s in report["steps"]]

    section("權限與啟動方式", permissions_section)
    section("音訊裝置", devices)
    section("誰在使用麥克風", mic_users)
    section("設定（不含任何連結或密碼）", settings)
    section("自我檢查", selftest_result)
    section("日誌最後 40 行", log_tail)
    Path(outfile).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0
