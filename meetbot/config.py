from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All settings can be overridden with environment variables prefixed MEETBOT_ or in a .env file."""

    model_config = SettingsConfigDict(env_prefix="MEETBOT_", env_file=".env", extra="ignore")

    # Display name the bot uses when joining as a guest.
    bot_name: str = "會議錄音機器人"

    # Where finished recordings are written.
    recordings_dir: Path = Path("recordings")

    # Output format after the meeting ends: "webm" keeps the raw browser recording,
    # anything else ("mp3", "m4a", "wav") is converted with ffmpeg.
    output_format: str = "mp3"

    # Browser options. channel="chrome" uses the installed Google Chrome; empty uses Playwright's Chromium.
    browser_channel: str = "chrome"
    headless: bool = False

    # Optional Chrome profile directories that are already signed in to a bot account.
    # Needed when a platform does not allow anonymous guests (e.g. Google Meet in many Workspace orgs).
    google_profile_dir: Path | None = None
    teams_profile_dir: Path | None = None
    zoom_profile_dir: Path | None = None

    # Timeouts (seconds).
    lobby_timeout: int = 15 * 60  # waiting to be admitted
    max_duration: int = 4 * 60 * 60  # hard cap on recording length
    silence_timeout: int = 10 * 60  # leave after hearing nothing this long
    silence_level: float = 0.003  # RMS below this counts as silence

    # How many meetings may be recorded at the same time.
    max_concurrent: int = 3

    # Uploader: "folder" (keep the file only) or "http" (multipart POST to upload_url).
    uploader: str = "folder"
    upload_url: str = ""
    upload_field: str = "file"
    # Extra request headers as JSON, e.g. {"Authorization": "Bearer ..."}
    upload_headers: str = "{}"
    # File extensions the endpoint accepts; anything else is converted to m4a before sending.
    # Empty = send the file as it is.
    upload_accept: str = ".m4a,.wav,.webm,.mp4"
    # Mail the transcription result to the meeting's organizer when it is ready. Off until smtp_host and a sender
    # are set. smtp_security: "none" (plain, typical for an internal relay), "starttls" or "ssl".
    smtp_host: str = ""
    smtp_port: int = 25
    smtp_security: str = "none"
    smtp_user: str = ""  # leave empty when the relay needs no login
    smtp_password: str = ""
    mail_from: str = ""  # sender address (defaults to smtp_user when that is an address)
    mail_from_name: str = "MeetBot 會議摘要"
    mail_subject_prefix: str = "[會議摘要] "
    # Only mail addresses in these domains (comma-separated, exact match, e.g. "example.com"); "" = no limit.
    # Keeps a summary from being sent to an outside organizer.
    mail_allowed_domains: str = ""
    mail_default_to: str = ""  # recipient for recordings whose organizer is unknown (e.g. a link pasted by hand); "" = none
    # Send a copy with the long silences cut out and the loudness evened out. Transcription models turn long
    # silences into nonsense ("please subscribe...") that can swallow a whole meeting; the saved recording is unchanged.
    upload_clean_audio: bool = True
    # Seconds to wait before each automatic retry of a failed upload (3 retries by default).
    upload_retry_delays: str = "30,120,600"
    # How often to ask the receiving site whether a sent recording has been transcribed (seconds).
    transcript_poll_seconds: float = 10

    # Web API
    host: str = "127.0.0.1"
    port: int = 8000
    # Password for the web UI. Empty disables login; set it before exposing the UI beyond this machine.
    web_password: str = ""


settings = Settings()
