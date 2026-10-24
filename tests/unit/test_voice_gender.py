"""Unit tests for voice profiles, gender detection, and matching."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import pytest

from app.domain.models import VoiceProfile
from app.errors import ConfigurationError
from app.voice import (
    detect_speaker_voice,
    estimate_pitch_f0,
    resolve_voice,
)


def _generate_tone_wav(path: Path, freq: float, duration_s: float = 1.0, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(duration_s * rate)
    samples = [int(10000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)]
    pcm = struct.pack(f"<{n}h", *samples)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return path


def test_resolve_voice_profiles():
    # Male profiles
    male_voice = resolve_voice("fa-male-01")
    assert male_voice.voice_name == "Charon"
    assert "male" in male_voice.director_notes.lower()
    assert "strictly avoid exaggerated" in male_voice.director_notes.lower()

    puck_voice = resolve_voice("puck")
    assert puck_voice.voice_name == "Puck"
    assert "strictly avoid exaggerated" in puck_voice.director_notes.lower()

    # Female profiles
    female_voice = resolve_voice("fa-female-01")
    assert female_voice.voice_name == "Kore"
    assert "female" in female_voice.director_notes.lower()
    assert "strictly avoid exaggerated" in female_voice.director_notes.lower()

    aoede_voice = resolve_voice("aoede")
    assert aoede_voice.voice_name == "Aoede"

    # Default narrator
    assert resolve_voice("narrator").voice_name == "Kore"

    # Unknown voice raises ConfigurationError
    with pytest.raises(ConfigurationError):
        resolve_voice("unknown-voice-name")


def test_resolve_voice_by_gender():
    # If generic narrator or auto is requested with gender="male", pick male profile
    male = resolve_voice("narrator", gender="male")
    assert male.voice_name in ("Charon", "Puck", "Fenrir")

    female = resolve_voice("narrator", gender="female")
    assert female.voice_name in ("Kore", "Aoede")


def test_estimate_pitch_f0_male(tmp_path: Path):
    # 120 Hz is typical male pitch (F0 < 165 Hz)
    wav_path = _generate_tone_wav(tmp_path / "male_120hz.wav", freq=120.0, duration_s=1.0)
    f0, gender = estimate_pitch_f0(wav_path)
    assert f0 == pytest.approx(120.0, abs=15.0)
    assert gender == "male"


def test_estimate_pitch_f0_female(tmp_path: Path):
    # 220 Hz is typical female pitch (F0 >= 165 Hz)
    wav_path = _generate_tone_wav(tmp_path / "female_220hz.wav", freq=220.0, duration_s=1.0)
    f0, gender = estimate_pitch_f0(wav_path)
    assert f0 == pytest.approx(220.0, abs=20.0)
    assert gender == "female"


def test_detect_speaker_voice_fallback(tmp_path: Path):
    # Low-pitch male audio
    male_wav = _generate_tone_wav(tmp_path / "speaker_male.wav", freq=110.0, duration_s=1.0)
    male_profile = detect_speaker_voice(male_wav, api_key=None)
    assert isinstance(male_profile, VoiceProfile)
    assert male_profile.voice_name in ("Charon", "Puck")
    assert "male" in male_profile.audio_profile.lower()

    # High-pitch female audio
    female_wav = _generate_tone_wav(tmp_path / "speaker_female.wav", freq=225.0, duration_s=1.0)
    female_profile = detect_speaker_voice(female_wav, api_key=None)
    assert isinstance(female_profile, VoiceProfile)
    assert female_profile.voice_name == "Kore"
    assert "female" in female_profile.audio_profile.lower()
