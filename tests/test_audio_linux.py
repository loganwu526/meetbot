"""The Linux audio backend: parsing `pactl` output, finding who uses the microphone, and a whole recording through a
stand-in for `parec` (so it runs on any system, including the Windows machine this was written on)."""

import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from meetbot.desktop import audio, audio_linux
from meetbot.desktop.audio_types import Device

FAKE = str(Path(__file__).parent / "fakes" / "fake_parec.py")

SOURCES = """\
Source #0
\tState: SUSPENDED
\tName: alsa_output.pci-0000_00_1f.3.analog-stereo.monitor
\tDescription: Monitor of Built-in Audio Analog Stereo
\tDriver: module-alsa-card.c
\tSample Specification: s16le 2ch 44100Hz
\tChannel Map: front-left,front-right
\tMonitor of Sink: alsa_output.pci-0000_00_1f.3.analog-stereo
\tLatency: 0 usec, configured 0 usec
Source #1
\tState: RUNNING
\tName: alsa_input.pci-0000_00_1f.3.analog-stereo
\tDescription: Built-in Audio Analog Stereo
\tDriver: module-alsa-card.c
\tSample Specification: s16le 2ch 44100Hz
\tMonitor of Sink: n/a
Source #2
\tState: IDLE
\tName: bluez_output.AA_BB_CC_DD_EE_FF.1.monitor
\tDescription: Monitor of WH-1000XM4
\tSample Specification: s16le 2ch 48000Hz
\tMonitor of Sink: bluez_output.AA_BB_CC_DD_EE_FF.1
Source #3
\tState: IDLE
\tName: bluez_input.AA_BB_CC_DD_EE_FF.0
\tDescription: WH-1000XM4 (headset microphone)
\tSample Specification: s16le 1ch 16000Hz
\tMonitor of Sink: n/a
"""

INFO = """\
Server String: /run/user/1000/pulse/native
Server Name: PulseAudio (on PipeWire 0.3.48)
Default Sample Specification: float32le 2ch 48000Hz
Default Sink: bluez_output.AA_BB_CC_DD_EE_FF.1
Default Source: bluez_input.AA_BB_CC_DD_EE_FF.0
"""

SOURCE_OUTPUTS = """\
Source Output #41
\tDriver: protocol-native.c
\tProperties:
\t\tapplication.name = "Google Chrome input"
\t\tapplication.process.id = "4242"
\t\tapplication.process.binary = "chrome"
Source Output #42
\tDriver: protocol-native.c
\tProperties:
\t\tapplication.name = "meetbot-recorder"
\t\tapplication.process.id = "5151"
\t\tapplication.process.binary = "parec"
Source Output #43
\tProperties:
\t\tapplication.process.id = "6000"
\t\tapplication.process.binary = "zoom"
"""


def test_parse_devices_splits_monitors_from_microphones():
    loops, mics, default_loop, default_mic = audio_linux.parse_devices(SOURCES, INFO)
    assert [d.id for d in loops] == ["alsa_output.pci-0000_00_1f.3.analog-stereo.monitor", "bluez_output.AA_BB_CC_DD_EE_FF.1.monitor"]
    assert [d.id for d in mics] == ["alsa_input.pci-0000_00_1f.3.analog-stereo", "bluez_input.AA_BB_CC_DD_EE_FF.0"]
    assert loops[1].name == "Monitor of WH-1000XM4"
    assert mics[1].channels == 1 and mics[0].channels == 2


def test_defaults_follow_pactl_info():
    loops, mics, default_loop, default_mic = audio_linux.parse_devices(SOURCES, INFO)
    assert default_loop.id == "bluez_output.AA_BB_CC_DD_EE_FF.1.monitor"
    assert default_mic.id == "bluez_input.AA_BB_CC_DD_EE_FF.0"


def test_defaults_fall_back_when_info_is_missing():
    loops, mics, default_loop, default_mic = audio_linux.parse_devices(SOURCES, "")
    assert default_loop is loops[0] and default_mic is mics[0]


def test_no_devices():
    assert audio_linux.parse_devices("", "") == ([], [], None, None)


def test_auto_records_every_monitor():
    loops, *_ = audio_linux.parse_devices(SOURCES, INFO)
    assert audio_linux.auto_loopbacks(loops) == loops


def test_programs_recording_leaves_out_our_own(monkeypatch):
    monkeypatch.setattr(audio_linux, "_run", lambda *a: SOURCE_OUTPUTS)
    monkeypatch.setattr(audio_linux, "OWN_PIDS", {5151})
    assert audio_linux.programs_recording() == ["Google Chrome input", "zoom"]
    monkeypatch.setattr(audio_linux, "OWN_PIDS", set())
    assert "meetbot-recorder" not in audio_linux.programs_recording()  # parec is left out by name too


def test_missing_tools_give_an_installable_hint(monkeypatch):
    monkeypatch.setattr(audio_linux.shutil, "which", lambda name: None)
    with pytest.raises(audio_linux.AudioToolsMissing) as e:
        audio_linux.list_devices()
    assert "pulseaudio-utils" in str(e.value)


@pytest.fixture
def fake_parec(monkeypatch):
    """Every `parec` start is replaced by fake_parec.py; the mode comes from the device's name."""
    real_popen = subprocess.Popen

    def popen(argv, **kw):
        if not any(str(a).startswith("--device=") for a in argv):
            return real_popen(argv, **kw)  # anything else (ffmpeg ...) runs for real
        device = next(a for a in argv if str(a).startswith("--device=")).split("=", 1)[1]
        rate = next(a for a in argv if str(a).startswith("--rate=")).split("=", 1)[1]
        channels = next(a for a in argv if str(a).startswith("--channels=")).split("=", 1)[1]
        mode = device.rsplit("-", 1)[-1]
        return real_popen([sys.executable, FAKE, rate, channels, mode], **{k: v for k, v in kw.items() if k != "env"})

    monkeypatch.setattr(audio_linux, "_tool", lambda name: name)
    monkeypatch.setattr(audio_linux.subprocess, "Popen", popen)
    monkeypatch.setattr(audio, "backend", audio_linux)


def dev(name, mode, channels=2, rate=48000):
    return Device(1, name, rate, channels, id=f"{name}-{mode}")


def decode(path: Path) -> np.ndarray:
    import imageio_ffmpeg
    raw = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", "48000",
                          "-f", "s16le", "-"], capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(float)


def tone_strength(x: np.ndarray, freq=440, rate=48000) -> float:
    if len(x) < rate // 2 or np.abs(x).max() < 50:
        return 0.0
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / len(x)
    f = np.fft.rfftfreq(len(x), 1 / rate)
    return float(spec[(f > freq - 15) & (f < freq + 15)].max())


def test_a_whole_recording_through_parec(fake_parec, tmp_path):
    rec = audio.LocalRecorder(tmp_path / "w", [dev("quiet", "silence"), dev("call", "tone")], dev("mic", "silence", channels=1))
    rec.start()
    time.sleep(3.0)
    levels = rec.levels
    rec.stop()
    sizes = {k: t.path.stat().st_size for k, t in rec.tracks.items()}
    out = rec.mix(tmp_path / "out.mp3", "mp3", False)
    x = decode(out)
    assert 2.5 < len(x) / 48000 < 3.6
    assert tone_strength(x[: 48000 * 2]) > 30, "the tone on the second device must be in the recording"
    assert sizes["sys"] == 0, "a device that only delivers silence writes nothing (no disk wasted)"
    assert sizes["sys2"] > 100_000
    assert levels["sys"] >= 0.0
    assert not list((tmp_path / "w").glob("*.raw")), "the raw files are removed after mixing"


def test_a_tone_that_starts_late_keeps_its_place_in_time(fake_parec, tmp_path):
    rec = audio.LocalRecorder(tmp_path / "w", [dev("late", "late")], None)
    rec.start()
    time.sleep(3.2)
    rec.stop()
    x = decode(rec.mix(tmp_path / "o.mp3", "mp3", False))
    assert tone_strength(x[: 48000]) < 5, "the first second is silence"
    assert tone_strength(x[int(48000 * 1.1): int(48000 * 2.4)]) > 30, "the tone comes where it was played"


def test_nothing_played_still_gives_a_file_of_the_right_length(fake_parec, tmp_path):
    rec = audio.LocalRecorder(tmp_path / "w", [dev("a", "silence"), dev("b", "silence")], None)
    rec.start()
    time.sleep(2.0)
    rec.stop()
    x = decode(rec.mix(tmp_path / "o.mp3", "mp3", False))
    assert 1.6 < len(x) / 48000 < 2.6 and np.abs(x).max() < 50


def test_microphone_on_the_left_and_the_other_side_on_the_right(fake_parec, tmp_path):
    import imageio_ffmpeg
    rec = audio.LocalRecorder(tmp_path / "w", [dev("call", "tone")], dev("mic", "late", channels=1))
    rec.start()
    time.sleep(3.0)
    rec.stop()
    out = rec.mix(tmp_path / "o.mp3", "mp3", True)
    raw = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-i", str(out), "-ac", "2", "-ar", "48000", "-f", "s16le", "-"],
                         capture_output=True).stdout
    st = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2).astype(float)
    assert tone_strength(st[: 48000 * 2, 1]) > 30, "other side (tone from t=0) on the right"
    assert tone_strength(st[int(48000 * 1.1): int(48000 * 2.4), 0]) > 30, "microphone (tone from t=1.0) on the left"


def test_our_parec_processes_are_known_and_forgotten(fake_parec, tmp_path):
    rec = audio.LocalRecorder(tmp_path / "w", [dev("a", "silence")], None)
    rec.start()
    assert len(audio_linux.OWN_PIDS) == 1
    rec.stop()
    assert len(audio_linux.OWN_PIDS) == 0
    rec.mix(tmp_path / "o.mp3", "mp3", False)
