"""Speaker identity preserved and mapped to distinct voice profiles."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment, VoiceProfile
from app.tts.chunking import plan_chunks, speaker_voice_map_for_project
from app.tts.service import TTSService
from app.voice import (
    GEMINI_PREBUILT_VOICES,
    detect_speaker_voices,
    get_voice_catalog,
    resolve_voice,
)


def _write_two_speaker_wav(path: Path, *, freq1: float = 120.0, freq2: float = 220.0, rate: int = 16000) -> Path:
    """Create a 4-second mono WAV: 0-2s speaker 1, 2-4s speaker 2."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_half = rate * 2
    s1 = [int(10000 * math.sin(2 * math.pi * freq1 * i / rate)) for i in range(n_half)]
    s2 = [int(10000 * math.sin(2 * math.pi * freq2 * i / rate)) for i in range(n_half)]
    pcm = struct.pack(f"<{len(s1) + len(s2)}h", *(s1 + s2))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return path


def test_all_30_gemini_voices_resolve_and_are_cataloged():
    assert len(GEMINI_PREBUILT_VOICES) == 30
    catalog = get_voice_catalog()
    ids = {str(entry["id"]) for entry in catalog}
    assert "auto" in ids
    for key, (vname, _gender) in GEMINI_PREBUILT_VOICES.items():
        assert key in ids, f"missing {key} in VOICE_CATALOG"
        resolved = resolve_voice(key)
        assert resolved.voice_name == vname
    for entry in catalog:
        assert str(entry.get("description", "")).strip(), f"missing description for {entry['id']}"
        assert str(entry.get("style", "")).strip(), f"missing style for {entry['id']}"


def test_resolve_auto_voice_without_explicit_gender():
    auto_profile = resolve_voice("auto")
    assert isinstance(auto_profile, VoiceProfile)
    assert auto_profile.voice_name


def test_detect_speaker_voices_assigns_distinct_profiles(tmp_path: Path):
    wav = _write_two_speaker_wav(tmp_path / "dialog.wav", freq1=120.0, freq2=225.0)
    segments = [
        DubbingSegment("S0001", 0, 2000, speaker_id="spk_1", source_text="Hello there."),
        DubbingSegment("S0002", 2000, 4000, speaker_id="spk_2", source_text="Hi, how are you?"),
    ]
    voices = detect_speaker_voices(wav, segments, api_key=None)
    assert set(voices.keys()) == {"spk_1", "spk_2"}
    assert voices["spk_1"].voice_name != voices["spk_2"].voice_name
    assert "male" in voices["spk_1"].audio_profile.lower()
    assert "female" in voices["spk_2"].audio_profile.lower()


def test_detect_speaker_voices_same_gender_still_distinct(tmp_path: Path):
    wav = _write_two_speaker_wav(tmp_path / "two_males.wav", freq1=115.0, freq2=120.0)
    segments = [
        DubbingSegment("S0001", 0, 2000, speaker_id="spk_1", source_text="First speaker."),
        DubbingSegment("S0002", 2000, 4000, speaker_id="spk_2", source_text="Second speaker."),
    ]
    voices = detect_speaker_voices(wav, segments, api_key=None)
    assert len({vp.voice_name for vp in voices.values()}) == 2


def test_dubbing_project_roundtrips_speaker_voices():
    v1 = resolve_voice("charon")
    v2 = resolve_voice("kore")
    project = DubbingProject(
        project_id="multi-test",
        source_media="input.mp4",
        segments=[
            DubbingSegment("S0001", 0, 1000, speaker_id="spk_1", source_text="A", target_text="الف"),
            DubbingSegment("S0002", 1000, 2000, speaker_id="spk_2", source_text="B", target_text="ب"),
        ],
        speaker_voices={"spk_1": v1, "spk_2": v2},
    )
    restored = DubbingProject.from_dict(project.to_dict())
    assert set(restored.speaker_voices.keys()) == {"spk_1", "spk_2"}
    assert restored.speaker_voices["spk_1"].voice_name == "Charon"
    assert restored.speaker_voices["spk_2"].voice_name == "Kore"
    assert speaker_voice_map_for_project(restored) == {"spk_1": "Charon", "spk_2": "Kore"}


class _RecordingSynth:
    def __init__(self) -> None:
        self.model = "fake-tts"
        self.requests_made = 0
        self.calls: list[tuple[list[str], str]] = []

    async def synthesize_chunk(self, segments, voice, out_path: Path) -> Path:
        self.requests_made += 1
        self.calls.append(([s.id for s in segments], voice.voice_name))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"\x01\x02" * 240)
        return out_path


async def test_voice_mapping_per_speaker(tmp_path: Path):
    project = DubbingProject(
        project_id="tts-multi",
        source_media="input.mp4",
        segments=[
            DubbingSegment(
                "S0001",
                0,
                1000,
                speaker_id="spk_1",
                source_text="Hello",
                target_text="سلام",
                status=SegmentStatus.TRANSLATED,
            ),
            DubbingSegment(
                "S0002",
                1000,
                2000,
                speaker_id="spk_2",
                source_text="World",
                target_text="دنیا",
                status=SegmentStatus.TRANSLATED,
            ),
        ],
        speaker_voices={"spk_1": resolve_voice("charon"), "spk_2": resolve_voice("aoede")},
    )
    synth = _RecordingSynth()
    svc = TTSService(primary=synth, strategy="quality")
    run = await svc.synthesize_project(project, resolve_voice("auto"), tmp_path / "tts")

    assert synth.calls == [(["S0001"], "Charon"), (["S0002"], "Aoede")]
    expected_chunks = plan_chunks(project.segments, speaker_voice_map=speaker_voice_map_for_project(project))
    assert [c.chunk_id for c in run.chunks] == [c.chunk_id for c in expected_chunks]
