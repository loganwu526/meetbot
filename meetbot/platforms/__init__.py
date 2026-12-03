import re

from ..meeting_links import MEETING_URL_RE, extract_meeting_url  # noqa: F401  (re-exported)
from .base import JoinError, Platform
from .google_meet import GoogleMeet
from .teams import Teams
from .zoom import Zoom

PLATFORMS: list[type[Platform]] = [GoogleMeet, Teams, Zoom]

def detect_platform(url: str) -> type[Platform] | None:
    for cls in PLATFORMS:
        if cls.matches(url):
            return cls
    return None


def normalize_url(url: str) -> str:
    url = url.strip()
    if re.fullmatch(r"[a-z]{3}-[a-z]{4}-[a-z]{3}", url):
        return GoogleMeet.normalize(url)
    cls = detect_platform(url)
    normalize = getattr(cls, "normalize", None)
    return normalize(url) if normalize else url


__all__ = ["JoinError", "Platform", "PLATFORMS", "detect_platform", "normalize_url", "extract_meeting_url"]
