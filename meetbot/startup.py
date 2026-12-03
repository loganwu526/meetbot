"""Start MeetBot's parts automatically when this user signs in.

* Windows: shortcuts in the Startup folder (made through PowerShell, so no extra Python package is needed).
* Linux:   .desktop files in ~/.config/autostart (the desktop session starts them).
* macOS:   a LaunchAgent plist in ~/Library/LaunchAgents (loaded at the next login).

Works from source (python -m meetbot ...) and from the packaged desktop recorder, which has no server part.
"""

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from .platform_info import IS_LINUX, IS_MAC, IS_WINDOWS, app_dir, no_window_flags

PROJECT_DIR = Path(__file__).resolve().parent.parent
FROZEN = bool(getattr(sys, "frozen", False))  # running as the packaged program
LABELS = {"server": "com.meetbot.server", "desktop": "com.meetbot.desktop"}
WHAT = {"server": "網頁介面與行事曆機器人", "desktop": "桌面錄音（縮在系統匣常駐）"}
ARGS = {"server": "serve", "desktop": "desktop --background"}
ENTRIES: dict[str, tuple[str, str, str]]  # kind -> (file name, arguments after "python -m meetbot", what it is)


def _file_name(kind: str) -> str:
    if IS_WINDOWS:
        return {"server": "MeetBot 伺服器.lnk", "desktop": "MeetBot 桌面錄音.lnk"}[kind]
    if IS_MAC:
        return f"{LABELS[kind]}.plist"
    return f"meetbot-{kind}.desktop"


ENTRIES = {k: (_file_name(k), ARGS[k], WHAT[k]) for k in ("server", "desktop")}
if FROZEN:  # the packaged program is only the desktop recorder
    ENTRIES = {"desktop": (_file_name("desktop"), "--background", WHAT["desktop"])}


def powershell_exe() -> str:
    """Full path of Windows PowerShell, so it is found even when PATH is trimmed."""
    full = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(full) if full.exists() else "powershell"


def startup_dir() -> Path:
    override = os.environ.get("MEETBOT_STARTUP_DIR")
    if override:
        return Path(override)
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise RuntimeError("找不到 APPDATA，無法設定開機啟動")
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if IS_MAC:
        return Path.home() / "Library" / "LaunchAgents"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart"


def _pythonw() -> Path:
    """pythonw.exe next to the running interpreter: no console window, which is what a resident program needs."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return w if w.exists() else exe


def _shortcut_path(kind: str) -> Path:
    return startup_dir() / _file_name(kind)


def is_enabled(kind: str) -> bool:
    return kind in ENTRIES and _shortcut_path(kind).exists()


def _target(kind: str) -> tuple[list[str], str]:
    """(program and its arguments, working directory) that should be started."""
    args = ENTRIES[kind][1].split()
    if FROZEN:
        return [sys.executable, *args], str(Path(sys.executable).parent)
    program = str(_pythonw()) if IS_WINDOWS else sys.executable
    return [program, "-m", "meetbot", *args], str(PROJECT_DIR)  # .env and recordings/ are read from the project folder


_MAKE_SHORTCUT = (
    "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:MB_LNK); "
    "$s.TargetPath = $env:MB_TARGET; $s.Arguments = $env:MB_ARGS; $s.WorkingDirectory = $env:MB_DIR; "
    "$s.WindowStyle = 7; $s.Description = $env:MB_DESC; $s.Save()"
)


def _write_windows(path: Path, kind: str, command: list[str], workdir: str) -> None:
    # Values go through the environment, so Chinese names and spaces in paths need no quoting.
    # WScript.Shell cannot save a file whose name has characters outside the system code page (a CI machine with a
    # non-Chinese locale fails), so it writes an ASCII-named file that Python then renames.
    plain = path.with_name(f"meetbot-{kind}-{os.getpid()}.lnk")
    env = dict(os.environ, MB_LNK=str(plain), MB_TARGET=command[0], MB_ARGS=subprocess.list2cmdline(command[1:]), MB_DIR=workdir,
               MB_DESC=f"MeetBot：{WHAT[kind]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _MAKE_SHORTCUT],
                            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            creationflags=no_window_flags())
    if result.returncode != 0 or not plain.exists():
        raise RuntimeError(f"無法建立開機啟動捷徑：{(result.stderr or result.stdout).strip()[:200]}")
    os.replace(plain, path)


def _exec_line(command: list[str]) -> str:
    """The Exec= value of a .desktop file: arguments quoted the way the spec wants (double quotes, \\ escapes)."""
    def quote(arg: str) -> str:
        if arg and all(c.isalnum() or c in "-_./=:+@%" for c in arg):
            return arg
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$") + '"'
    return " ".join(quote(a) for a in command)


def parse_exec(value: str) -> list[str]:
    """The reverse of _exec_line, following the Desktop Entry specification (not shell rules): the string-level
    escape comes first (\\\\ -> \\), then arguments split at spaces, with double quotes and backslash escapes."""
    text = value.replace("\\\\", "\\")
    args, cur, quoted, started, i = [], [], False, False, 0
    while i < len(text):
        c = text[i]
        if quoted and c == "\\" and i + 1 < len(text):
            cur.append(text[i + 1])
            i += 2
            continue
        if c == '"':
            quoted, started = not quoted, True
        elif c == " " and not quoted:
            if started or cur:
                args.append("".join(cur))
            cur, started = [], False
        else:
            cur.append(c)
        i += 1
    if started or cur:
        args.append("".join(cur))
    return args


def _write_linux(path: Path, kind: str, command: list[str], workdir: str) -> None:
    exec_value = _exec_line(command).replace("\\", "\\\\")  # the string-level escape applies on top of the quoting
    path.write_text("\n".join([
        "[Desktop Entry]", "Type=Application", f"Name=MeetBot {'伺服器' if kind == 'server' else '桌面錄音'}",
        f"Comment={WHAT[kind]}", f"Exec={exec_value}", f"Path={workdir}", "Terminal=false",
        "X-GNOME-Autostart-enabled=true", "StartupNotify=false", ""]), encoding="utf-8")


def _write_mac(path: Path, kind: str, command: list[str], workdir: str) -> None:
    log = app_dir() / f"{kind}-launchd.log"
    plist = {"Label": LABELS[kind], "ProgramArguments": command, "WorkingDirectory": workdir, "RunAtLoad": True,
             "KeepAlive": False, "ProcessType": "Interactive", "LimitLoadToSessionType": "Aqua",
             "StandardOutPath": str(log), "StandardErrorPath": str(log)}
    with path.open("wb") as f:
        plistlib.dump(plist, f)


def enable(kind: str) -> Path:
    if kind not in ENTRIES:
        raise RuntimeError("這個版本沒有這個項目")
    path = _shortcut_path(kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    command, workdir = _target(kind)
    if IS_WINDOWS:
        _write_windows(path, kind, command, workdir)
    elif IS_MAC:
        app_dir().mkdir(parents=True, exist_ok=True)
        _write_mac(path, kind, command, workdir)
    else:
        _write_linux(path, kind, command, workdir)
        path.chmod(0o755)
    return path


def disable(kind: str) -> bool:
    if kind not in ENTRIES:
        return False
    path = _shortcut_path(kind)
    if path.exists():
        path.unlink()
        return True
    return False


def describe(kind: str) -> tuple[str, str]:
    """(program, arguments as text) that an existing startup entry runs. For checks and for support questions."""
    path = _shortcut_path(kind)
    if IS_WINDOWS:
        # Read a copy with an ASCII name: WScript.Shell cannot open a file whose name is outside the system code page.
        import shutil, tempfile
        tmp = Path(tempfile.mkdtemp(prefix="meetbot_lnk_"))
        try:
            plain = tmp / "entry.lnk"
            shutil.copyfile(path, plain)
            out = subprocess.run(
                [powershell_exe(), "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                 "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:P); $s.TargetPath + '|' + $s.Arguments"],
                env=dict(os.environ, P=str(plain)), capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=no_window_flags()).stdout.strip()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        program, _, args = out.partition("|")
        return program, args
    if IS_MAC:
        argv = plistlib.loads(path.read_bytes())["ProgramArguments"]
        return argv[0], " ".join(argv[1:])
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Exec="):
            argv = parse_exec(line[5:])
            return argv[0], " ".join(argv[1:])
    raise RuntimeError("Exec= not found")
