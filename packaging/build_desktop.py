"""Builds the packaged desktop recorder for the system this runs on (PyInstaller cannot build for another system):

    Windows:  .venv\\Scripts\\python packaging\\build_desktop.py   -> dist/MeetBotDesktop/MeetBotDesktop.exe, dist/MeetBotDesktop-windows.zip
    Linux:    .venv/bin/python packaging/build_desktop.py        -> dist/MeetBotDesktop/MeetBotDesktop,     dist/MeetBotDesktop-linux-<cpu>.tar.gz
    macOS:    .venv/bin/python packaging/build_desktop.py        -> dist/MeetBotDesktop.app,                dist/MeetBotDesktop-macos-<cpu>.zip
              (build the system-audio helper first: native/macos/build.sh)

Needs PyInstaller in the same environment (pip install pyinstaller). The result is a FOLDER (a .app on macOS),
not a single file: it starts faster and antivirus flags it far less often.

--no-audio: the self-test that runs after the build skips the steps that need a sound card (for build servers).
"""

import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST, BUILD = ROOT / "dist", ROOT / "build"
NAME = "MeetBotDesktop"
IS_WINDOWS, IS_MAC = sys.platform == "win32", sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
sys.path.insert(0, str(ROOT))


def cpu() -> str:
    return platform.machine().lower().replace("amd64", "x86_64")


def archive_name() -> str:
    return f"{NAME}-windows.zip" if IS_WINDOWS else (f"{NAME}-macos-{cpu()}.zip" if IS_MAC else f"{NAME}-linux-{cpu()}.tar.gz")


def program_path() -> Path:
    if IS_WINDOWS:
        return DIST / NAME / f"{NAME}.exe"
    if IS_MAC:
        return DIST / f"{NAME}.app" / "Contents" / "MacOS" / NAME
    return DIST / NAME / NAME


def make_icon() -> Path:
    from meetbot.desktop.tray import _icon_image

    img = _icon_image(False).resize((512, 512))
    BUILD.mkdir(exist_ok=True)
    if IS_WINDOWS:
        path = BUILD / "meetbot.ico"
        img.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    elif IS_MAC:
        path = BUILD / "meetbot.icns"
        img.save(path, format="ICNS")
    else:
        path = BUILD / "meetbot.png"
        img.save(path, format="PNG")
    return path


def check_sources() -> None:
    """PyInstaller silently leaves out a module it cannot compile, which only shows up as a crash on the user's PC."""
    r = subprocess.run([sys.executable, "-m", "compileall", "-q", str(ROOT / "meetbot"), str(ROOT / "desktop_entry.py")],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("A source file does not compile, nothing was built:\n" + (r.stdout + r.stderr)[-1500:])


def check_built_program(exe: Path, no_audio: bool) -> None:
    """Run the packaged program's own self-test (records 2 s, mixes an mp3, ...). Refuse to make an archive if it fails."""
    report = Path(tempfile.mkdtemp()) / "selftest.json"
    env = dict(os.environ, APPDATA=tempfile.mkdtemp(), MEETBOT_APP_DIR=tempfile.mkdtemp())  # throw-away settings folders
    if no_audio:
        env["MEETBOT_SELFTEST_NO_AUDIO"] = "1"
    r = subprocess.run([str(exe), "--selftest", str(report)], cwd=tempfile.gettempdir(), env=env)
    if not report.exists():
        sys.exit(f"The built program did not even write a self-test report (exit code {r.returncode}); nothing was packed.")
    result = json.loads(report.read_text(encoding="utf-8"))
    for s in result["steps"]:
        print(f"  self-test: {s['step']:<28} {'ok' if s['ok'] else 'FAILED'}  {s['detail'][:80]}")
    if not result["ok"]:
        sys.exit("The built program failed its own self-test; nothing was packed.")


def pyinstaller_command(icon: Path) -> list[str]:
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed", "--name", NAME,
        "--icon", str(icon), "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"), "--specpath", str(BUILD),
        "--paths", str(ROOT),
        "--collect-all", "imageio_ffmpeg",  # the ffmpeg program that turns recordings into mp3
        # reading the user's own calendar (ICS)
        "--collect-all", "icalendar", "--collect-all", "recurring_ical_events", "--collect-all", "tzdata",
        "--collect-submodules", "dateutil",
    ]
    if IS_WINDOWS:
        cmd += ["--collect-all", "pyaudiowpatch", "--hidden-import", "pystray._win32",
                "--hidden-import", "win32com.client", "--hidden-import", "pythoncom", "--hidden-import", "pywintypes"]
    elif IS_MAC:
        cmd += ["--collect-all", "sounddevice", "--osx-bundle-identifier", "com.meetbot.desktop"]
        for name, what in (("meetbot-sysaudio", "record system audio"), ("meetbot-micusers", "notice that a meeting has ended"),
                           ("meetbot-calendar", "read the Mac calendar")):
            helper = ROOT / "native" / "macos" / "build" / name
            if helper.exists():
                cmd += ["--add-binary", f"{helper}:."]
            else:
                print(f"WARNING: native/macos/build/{name} is missing: this build cannot {what} (run native/macos/build.sh first).")
    else:
        cmd += ["--hidden-import", "pystray._xorg"]
    # the server side is not part of this program
    for m in ("playwright", "fastapi", "uvicorn", "starlette", "pydantic", "pydantic_settings", "matplotlib", "scipy", "pandas",
              "IPython", "pytest"):
        cmd += ["--exclude-module", m]
    cmd.append(str(ROOT / "desktop_entry.py"))
    return cmd


def finish_mac_bundle(app: Path) -> None:
    """Permission texts macOS shows, and an ad-hoc signature (without one the bundle may not start at all)."""
    plist_path = app / "Contents" / "Info.plist"
    info = plistlib.loads(plist_path.read_bytes())
    info.update({
        "NSMicrophoneUsageDescription": "MeetBot 需要使用麥克風來錄下你在會議中的聲音。",
        "NSScreenCaptureUsageDescription": "MeetBot 需要錄製系統聲音，才能錄下會議中對方的聲音。",
        "NSCalendarsUsageDescription": "MeetBot 需要讀取你的行事曆，才能在會議開始時自動錄音。",
        "NSCalendarsFullAccessUsageDescription": "MeetBot 需要讀取你的行事曆，才能在會議開始時自動錄音。",
        "LSMinimumSystemVersion": "11.0",
        "CFBundleName": "MeetBot", "CFBundleDisplayName": "MeetBot 桌面錄音",
    })
    plist_path.write_bytes(plistlib.dumps(info))
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app)], check=True)


def add_defaults() -> None:
    """Put packaging/meetbot-defaults.json (transcription site, mail server: kept out of git) into the program."""
    src = ROOT / "packaging" / "meetbot-defaults.json"
    if not src.exists():
        print("NOTE: packaging/meetbot-defaults.json not found: the program starts without a preset transcription site and "
              "mail server (see packaging/meetbot-defaults.example.json).")
        return
    json.loads(src.read_text(encoding="utf-8-sig"))  # refuse a broken file now, not on a colleague's PC
    dest = DIST / f"{NAME}.app" / "Contents" / "Resources" if IS_MAC else DIST / NAME
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest / "meetbot-defaults.json")
    print(f"added meetbot-defaults.json to {dest}")


def pack() -> Path:
    archive = DIST / archive_name()
    archive.unlink(missing_ok=True)
    guide = ROOT / "packaging" / "使用說明.txt"
    if IS_MAC:
        app = DIST / f"{NAME}.app"
        shutil.copy(guide, DIST / "使用說明.txt")
        subprocess.run(["ditto", "-c", "-k", "--keepParent", str(app), str(archive)], check=True)  # keeps the bundle's symlinks
    elif IS_LINUX:
        folder = DIST / NAME
        shutil.copy(guide, folder / "使用說明.txt")
        with tarfile.open(archive, "w:gz") as t:
            t.add(folder, arcname=NAME)  # keeps the executable bit
    else:
        folder = DIST / NAME
        shutil.copy(guide, folder / "使用說明.txt")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in sorted(folder.rglob("*")):
                if f.is_file():
                    z.write(f, Path(NAME) / f.relative_to(folder))
    return archive


def main() -> None:
    check_sources()
    icon = make_icon()
    shutil.rmtree(DIST / NAME, ignore_errors=True)
    shutil.rmtree(DIST / f"{NAME}.app", ignore_errors=True)
    cmd = pyinstaller_command(icon)
    print(" ".join(cmd[:6]), "...")
    subprocess.run(cmd, check=True, cwd=ROOT)
    add_defaults()  # before the macOS signature is made: changing the bundle afterwards would break it
    if IS_MAC:
        finish_mac_bundle(DIST / f"{NAME}.app")
    check_built_program(program_path(), no_audio="--no-audio" in sys.argv)
    archive = pack()
    print(f"\nprogram: {program_path()}\narchive: {archive}  ({archive.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
