"""Windows audio backend: WASAPI loopback (everything the speakers or a headset play) and the microphone,
through PyAudioWPatch."""

import pyaudiowpatch as pyaudio

from .audio_types import Device

NAME = "windows"


def _device(info: dict) -> Device:
    return Device(info["index"], info["name"], int(info["defaultSampleRate"]), int(info["maxInputChannels"]))


def list_devices() -> tuple[list[Device], list[Device], Device | None, Device | None]:
    """(loopbacks, microphones, default loopback, default microphone)."""
    p = pyaudio.PyAudio()
    try:
        wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        loopbacks, mics = [], []
        for i in range(p.get_device_count()):
            info = p.get_device_info_by_index(i)
            if info["hostApi"] != wasapi["index"] or info["maxInputChannels"] < 1:
                continue
            (loopbacks if info.get("isLoopbackDevice") else mics).append(_device(info))
        try:
            default_loop = _device(p.get_default_wasapi_loopback())
        except Exception:
            default_loop = None
        default_mic = None
        if wasapi["defaultInputDevice"] >= 0:
            default_mic = _device(p.get_device_info_by_index(wasapi["defaultInputDevice"]))
        return loopbacks, mics, default_loop, default_mic
    finally:
        p.terminate()


def auto_loopbacks(loopbacks: list[Device]) -> list[Device]:
    """"Record every playback device": all of them (a Bluetooth headset plays calls on a different one than music)."""
    return list(loopbacks)


class Session:
    """The open PortAudio instance and the streams made from it."""

    def __init__(self):
        self._pa = pyaudio.PyAudio()

    def open(self, dev: Device, track):
        """A stream that feeds `track` once started (start=False: nothing is captured until .start())."""
        stream = self._pa.open(
            format=pyaudio.paInt16, channels=dev.channels, rate=dev.rate, input=True,
            input_device_index=dev.index, frames_per_buffer=dev.rate // 10,
            stream_callback=track.callback, start=False,
        )
        return _Stream(stream)

    def close(self) -> None:
        if self._pa is not None:
            self._pa.terminate()
            self._pa = None


class _Stream:
    def __init__(self, stream):
        self._stream = stream

    def start(self) -> None:
        self._stream.start_stream()

    def close(self) -> None:
        # Not under the track's lock: stopping waits for a running callback, which takes the lock.
        self._stream.stop_stream()
        self._stream.close()
