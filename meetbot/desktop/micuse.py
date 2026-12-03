"""Which other programs are using the microphone right now?

Windows keeps, per program, when it last started and stopped using the microphone (the same data behind the
orange "microphone in use" dot): HKCU\\...\\CapabilityAccessManager\\ConsentStore\\microphone. While a program holds
the microphone its "stop" time is 0 (or older than its "start"). Teams, Zoom and a browser tab with a web meeting all
hold it for as long as you are in the call, so "nobody but us holds it any more" means the meeting window was closed,
whatever time the calendar said the meeting would end. Our own recorder (python / pythonw) is ignored.
"""

from ..platform_info import IS_LINUX, IS_MAC, IS_WINDOWS

CONSENT_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
OWN_PROGRAMS = ("python",)  # this recorder runs as python.exe / pythonw.exe


def _readable_name(key_name: str) -> str:
    # NonPackaged entries are file paths with "\" written as "#"
    return key_name.replace("#", "\\").rsplit("\\", 1)[-1]


def _entries(base_path: str):
    """Yield (display name, start, stop) for every program listed under base_path (and its NonPackaged group)."""
    import winreg

    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, base_path)
    except OSError:
        return
    with root:
        groups = [("", root)]
        try:
            groups.append(("NonPackaged", winreg.OpenKey(root, "NonPackaged")))
        except OSError:
            pass
        for label, group in groups:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(group, i)
                except OSError:
                    break
                i += 1
                if name == "NonPackaged":
                    continue
                try:
                    with winreg.OpenKey(group, name) as k:
                        start = winreg.QueryValueEx(k, "LastUsedTimeStart")[0]
                        stop = winreg.QueryValueEx(k, "LastUsedTimeStop")[0]
                except OSError:
                    continue
                yield _readable_name(name), int(start), int(stop)
        if len(groups) > 1:
            groups[1][1].Close()


def other_programs_using_mic(base_path: str = CONSENT_KEY) -> list[str] | None:
    """Names of programs other than this recorder that hold the microphone now. None if the system cannot tell us.

    Windows: the "microphone in use" record in the registry. Linux: the programs recording from PulseAudio / PipeWire.
    macOS 14.2 and later: the helper meetbot-micusers (CoreAudio per-process objects; the simple "is the microphone
    running anywhere" question would always say yes, because we record the microphone ourselves). Older macOS: None,
    and the recorder falls back to "scheduled end plus a minute of silence"."""
    if IS_LINUX:
        try:
            from . import audio_linux

            return audio_linux.programs_recording()
        except Exception:
            return None
    if IS_MAC:
        try:
            from . import audio_mac

            return audio_mac.programs_using_input()
        except Exception:
            return None
    if not IS_WINDOWS:
        return None
    try:
        in_use = []
        for name, start, stop in _entries(base_path):
            if any(p in name.lower() for p in OWN_PROGRAMS):
                continue
            if start > 0 and (stop == 0 or stop < start):
                in_use.append(name)
        return in_use
    except Exception:
        return None
