import struct
import pytest
from app.mixing import (
    assemble_dialogue_track, attenuate_pcm, mix_dialogue_with_bed,
    quality_gates, read_mono_s16_wav, write_mono_s16_wav,
)
from app.timing import plan_segment


def _pcm(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


class TestMixing:
    def test_assemble_places_at_timestamp(self):
        track = assemble_dialogue_track(
            2.0, [(1.0, _pcm([1000, 2000]))], sample_rate=4
        )
        got = struct.unpack("<8h", track)
        assert got[4] == 1000 and got[5] == 2000
        assert got[0] == 0

    def test_assemble_empty(self):
        assert assemble_dialogue_track(1.0, [], sample_rate=8000) == b"\x00" * 16000

    def test_attenuate_minus_inf_silences(self):
        assert attenuate_pcm(_pcm([1000, -1000]), -100).startswith(b"\x00")

    def test_mix_adds_and_clips(self):
        mixed = mix_dialogue_with_bed(_pcm([30000]), _pcm([30000]))
        assert struct.unpack("<h", mixed)[0] == 32767

    def test_wav_roundtrip(self, tmp_path):
        p = tmp_path / "a.wav"
        write_mono_s16_wav(p, _pcm([1, 2, 3]), 8000)
        pcm, rate = read_mono_s16_wav(p)
        assert rate == 8000
        assert struct.unpack("<3h", pcm) == (1, 2, 3)

    def test_quality_gates_flag_bad_timing(self):
        plans = [plan_segment("a", 0.0, 1.0, 10.0)]
        codes = [w.code for w in quality_gates(plans)]
        assert "timing" in codes
