"""Small types shared by the audio backends (no platform libraries imported here)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Device:
    index: int
    name: str
    rate: int
    channels: int
    id: str = ""  # backend's own handle where a number is not enough (PulseAudio source name, "sck" on macOS, ...)
