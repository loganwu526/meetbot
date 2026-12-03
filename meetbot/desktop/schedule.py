"""When the desktop recorder should start and stop on its own. Pure functions, no window or network."""

from dataclasses import dataclass
from datetime import datetime, timedelta

END_GRACE = 30  # default seconds after the meeting program lets go of the microphone before recording stops
START_EARLY = timedelta(seconds=30)  # the countdown starts this long before the meeting
OVERRUN_LIMIT = timedelta(minutes=30)  # never keep recording longer than this after the scheduled end
QUIET_AFTER_END = 60  # default seconds of silence, after the scheduled end, that end the recording
SOUND_LEVEL = 0.01  # peak (0..1) above which a source counts as making sound


def parse_meetings(items: list[dict]) -> list[dict]:
    """The server's meeting list with start/end turned into aware datetimes."""
    out = []
    for m in items:
        try:
            out.append({**m, "start": datetime.fromisoformat(m["start"]), "end": datetime.fromisoformat(m["end"])})
        except (KeyError, ValueError):
            continue
    return out


def due_meeting(meetings: list[dict], now: datetime, handled: dict) -> dict | None:
    """The earliest switched-on meeting that is about to start (or already running) and not dealt with yet."""
    for m in sorted(meetings, key=lambda m: m["start"]):
        if m.get("desktop") and m["key"] not in handled and m["start"] - START_EARLY <= now < m["end"]:
            return m
    return None


def quiet_text(seconds: float) -> str:
    """60 -> "1 分鐘", 90 -> "90 秒"."""
    return f"{int(seconds) // 60} 分鐘" if seconds >= 60 and seconds % 60 == 0 else f"{int(seconds)} 秒"


@dataclass
class MicWatch:
    """What we have seen of other programs using the microphone since this recording started."""

    seen: bool = False  # some other program (Teams, Zoom, a browser...) held the microphone at some point
    idle_for: float = 0.0  # seconds since the last time one did (0 while one still does)


def stop_reason(meeting: dict, listed: dict | None, now: datetime, quiet_for: float,
                quiet_limit: float | None = None, mic: MicWatch | None = None,
                end_grace: float = END_GRACE) -> str | None:
    """Why a recording that was started for `meeting` should stop now (None = keep going).

    `listed` is the same meeting from the latest server list, or None when it is no longer listed. The server
    drops meetings once they end, so being absent only means something before the scheduled end.

    The meeting's real end is when the meeting program lets go of the microphone (the window was closed or the
    call left), which can be long before or after the calendar's end time. Once that has been seen, only that
    counts. When it cannot be seen (e.g. joined without a microphone), the calendar end plus `quiet_limit`
    seconds of silence (default QUIET_AFTER_END) is used instead.
    """
    limit = QUIET_AFTER_END if quiet_limit is None else quiet_limit
    if listed is not None and not listed.get("desktop"):
        return "你在網頁上關閉了這場的桌面錄音"
    if now >= meeting["end"] + OVERRUN_LIMIT:
        return "已超過預定結束時間 30 分鐘"
    if mic is not None and mic.seen:
        if mic.idle_for >= end_grace:
            return f"會議視窗已關閉（會議程式已有 {quiet_text(end_grace)}沒有使用麥克風）"
        return None
    if now >= meeting["end"] and quiet_for >= limit:
        return f"會議已結束，而且連續 {quiet_text(limit)}沒有聲音"
    return None


def next_meeting(meetings: list[dict], now: datetime, handled: dict) -> dict | None:
    """The next switched-on meeting that has not started yet, for the status line."""
    upcoming = [m for m in meetings if m.get("desktop") and m["key"] not in handled and m["end"] > now]
    return min(upcoming, key=lambda m: m["start"], default=None)
