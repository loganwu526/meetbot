"""Finding a Teams / Meet / Zoom link in free text. Pure regex, no browser automation, so light programs can use it."""

import re

# Meeting links as they appear in invitations and calendar event bodies.
MEETING_URL_RE = re.compile(
    r"https://(?:meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}"
    r"|teams\.(?:microsoft|live)\.com/(?:l/meetup-join|meet)/[^\s\"'<>]+"
    r"|[\w.-]*zoom\.(?:us|com)/(?:j|w|wc/join)/\d+[^\s\"'<>]*)"
)


def extract_meeting_url(text: str) -> str | None:
    """First meeting link found in free text (e.g. a calendar event description)."""
    m = MEETING_URL_RE.search(text or "")
    return m.group(0) if m else None
