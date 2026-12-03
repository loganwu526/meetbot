"""The macOS audio backend, with a stand-in for `sounddevice` and for the ScreenCaptureKit helper, so it runs anywhere.
What these tests cannot say: whether macOS really hands over the audio. That needs a Mac."""

import math
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

from meetbot.desktop import audio, audio_mac
from meetbot.desktop.audio_types import Device

FAKE = str(Path(__file__).parent / "fakes" / "fake_parec.py")


class FakeSoundDevice(types.ModuleType):
    """Just enough of `sounddevice`: a device list, and an input stream that feeds its callback from a thread."""

    def __init__(self, devices):
        super().__init__("sounddevice")
        self._devices = devices
        self.default = types.SimpleNamespace(device=(1, 0))
        outer = self

        class RawInputStream:
            def __init__(self, samplerate, device, channels, dtype, blocksize, callback):
                self.rate, self.channels, self.block, self.callback = samplerate, channels, blocksize, callback
                self._stop = threading.Event()
                self._thread = None
                outer.opened.append((device, samplerate, channels, dtype))

            def start(self):
                def run():
                    t = 0
                    while not self._stop.is_set():
                        i = np.arange(self.block) + t
                        wave = (0.5 * 32767 * np.sin(2 * math.pi * 440 * i / self.rate)).astype(np.int16)
                        data = np.repeat(wave[:, None], self.channels, axis=1).tobytes()
                        self.callback(memoryview(data), self.block, None, None)
                        t += self.block
                        time.sleep(self.block / self.rate)
                self._thread = threading.Thread(target=run, daemon=True)
                self._thread.start()

            def stop(self):
                self._stop.set()
                if self._thread:
                    self._thread.join(2)

            def close(self):
                pass

        self.RawInputStream = RawInputStream
        self.opened = []

    def query_devices(self):
        return self._devices


DEVICES = [
    {"name": "MacBook Pro Speakers", "max_input_channels": 0, "default_samplerate": 48000.0},
    {"name": "MacBook Pro Microphone", "max_input_channels": 1, "default_samplerate": 48000.0},
    {"name": "BlackHole 2ch", "max_input_channels": 2, "default_samplerate": 48000.0},
    {"name": "AirPods Pro", "max_input_channels": 1, "default_samplerate": 24000.0},
    {"name": "Aggregate Device", "max_input_channels": 2, "default_samplerate": 44100.0},
]


@pytest.fixture
def fake_sd(monkeypatch):
    sd = FakeSoundDevice(DEVICES)
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr(audio_mac, "sck_available", lambda: False)
    return sd


def test_virtual_devices_are_the_other_side_everything_else_is_a_microphone(fake_sd):
    loops, mics, default_loop, default_mic = audio_mac.list_devices()
    assert [d.name for d in loops] == ["BlackHole 2ch", "Aggregate Device"]
    assert [d.name for d in mics] == ["MacBook Pro Microphone", "AirPods Pro"]
    assert default_mic.name == "MacBook Pro Microphone" and default_loop.name == "BlackHole 2ch"
    assert mics[1].rate == 24000 and mics[1].channels == 1


def test_screencapturekit_comes_first_when_the_helper_is_there(fake_sd, monkeypatch):
    monkeypatch.setattr(audio_mac, "sck_available", lambda: True)
    loops, _, default_loop, _ = audio_mac.list_devices()
    assert loops[0].id == audio_mac.SCK_ID and default_loop.id == audio_mac.SCK_ID
    assert [d.name for d in loops[1:]] == ["BlackHole 2ch", "Aggregate Device"]
    # "automatic" must not record BlackHole as well: that would double the sound
    assert [d.id for d in audio_mac.auto_loopbacks(loops)] == [audio_mac.SCK_ID]


def test_without_the_helper_automatic_means_the_virtual_devices(fake_sd):
    loops, *_ = audio_mac.list_devices()
    assert audio_mac.auto_loopbacks(loops) == loops


def test_no_inputs_at_all(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", FakeSoundDevice([]))
    monkeypatch.setattr(audio_mac, "sck_available", lambda: False)
    assert audio_mac.list_devices()[:2] == ([], [])


def test_helper_is_found_through_the_environment_and_must_be_executable(tmp_path, monkeypatch):
    helper = tmp_path / "meetbot-sysaudio"
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    monkeypatch.setenv("MEETBOT_SYSAUDIO_HELPER", str(helper))
    assert audio_mac.helper_path() == helper
    monkeypatch.setenv("MEETBOT_SYSAUDIO_HELPER", str(tmp_path / "nothing"))
    assert audio_mac.helper_path() != helper


def test_version_gate(monkeypatch):
    monkeypatch.setattr(audio_mac, "helper_path", lambda: Path(sys.executable))
    for version, expected in (("12.7.1", False), ("13.0", True), ("14.5", True), ("15.1.1", True), ("", False)):
        monkeypatch.setattr(audio_mac.platform, "mac_ver", lambda v=version: (v, ("", "", ""), ""))
        assert audio_mac.sck_available() is expected, version


def test_microphone_recording_through_coreaudio_stand_in(fake_sd, tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "backend", audio_mac)
    mic = Device(1, "MacBook Pro Microphone", 48000, 1)
    rec = audio.LocalRecorder(tmp_path / "w", None, mic)
    rec.start()
    time.sleep(1.5)
    assert rec.levels["mic"] > 0.1
    rec.stop()
    assert fake_sd.opened == [(1, 48000, 1, "int16")]
    out = rec.mix(tmp_path / "o.mp3", "mp3", False)
    assert out.exists() and out.stat().st_size > 2000


@pytest.fixture
def fake_helper(monkeypatch):
    """The ScreenCaptureKit helper is replaced by fake_parec.py; `mode` says how it behaves."""
    state = {"mode": "tone"}
    real_popen = subprocess.Popen

    def popen(argv, **kw):
        if str(argv[0]) != "FAKE_HELPER":
            return real_popen(argv, **kw)
        rate = argv[argv.index("--rate") + 1]
        channels = argv[argv.index("--channels") + 1]
        return real_popen([sys.executable, FAKE, rate, channels, state["mode"]], **kw)

    monkeypatch.setattr(audio_mac, "helper_path", lambda: Path("FAKE_HELPER"))
    monkeypatch.setattr(audio_mac.subprocess, "Popen", popen)
    monkeypatch.setattr(audio, "backend", audio_mac)
    return state


SCK = Device(-1, "系統聲音（ScreenCaptureKit）", 48000, 2, id=audio_mac.SCK_ID)


def test_system_audio_through_the_helper(fake_helper, tmp_path):
    rec = audio.LocalRecorder(tmp_path / "w", [SCK], None)
    rec.start()
    time.sleep(2.6)
    rec.stop()
    out = rec.mix(tmp_path / "o.mp3", "mp3", False)
    import imageio_ffmpeg
    raw = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-i", str(out), "-ac", "1", "-ar", "48000", "-f", "s16le", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(raw, dtype=np.int16).astype(float)[: 48000 * 2]
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / len(x)
    f = np.fft.rfftfreq(len(x), 1 / 48000)
    assert spec[(f > 425) & (f < 455)].max() > 30


def test_missing_permission_is_explained_and_nothing_is_left_running(fake_helper, tmp_path):
    fake_helper["mode"] = "exit3"
    rec = audio.LocalRecorder(tmp_path / "w", [SCK], None)
    with pytest.raises(RuntimeError) as e:
        rec.start()
    assert "螢幕與系統音訊錄製" in str(e.value) and "系統設定" in str(e.value)
    assert not rec.recording


def test_missing_helper_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(audio_mac, "helper_path", lambda: None)
    monkeypatch.setattr(audio, "backend", audio_mac)
    rec = audio.LocalRecorder(tmp_path / "w", [SCK], None)
    with pytest.raises(RuntimeError) as e:
        rec.start()
    assert "meetbot-sysaudio" in str(e.value)


def test_nobody_can_tell_us_who_uses_the_microphone_on_a_mac(monkeypatch):
    from meetbot.desktop import micuse
    monkeypatch.setattr(micuse, "IS_LINUX", False)
    monkeypatch.setattr(micuse, "IS_WINDOWS", False)
    # Without the helper program (on a real Mac that has been built, it would answer for real).
    monkeypatch.setattr(audio_mac, "helper_path", lambda name=audio_mac.HELPER_NAME: None)
    assert micuse.other_programs_using_mic() is None
