import struct

from app.vad import VadConfig, segment_pcm


def _tone(seconds: float, *, rate: int = 16000, loud: bool = True) -> bytes:
    import math

    n = int(seconds * rate)
    amp = 5000 if loud else 0
    return struct.pack(f"<{n}h", *(int(amp * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n)))


class TestVad:
    def test_detects_two_bursts(self):
        pcm = _tone(0.6, loud=True) + _tone(0.6, loud=False) + _tone(0.6, loud=True)
        regions = segment_pcm(pcm, config=VadConfig())
        assert len(regions) == 2
        assert regions[0][0] < 0.2
        assert regions[1][0] > 1.0

    def test_silence_gives_no_regions(self):
        assert segment_pcm(_tone(1.0, loud=False), config=VadConfig()) == []

    def test_empty_gives_no_regions(self):
        assert segment_pcm(b"", config=VadConfig()) == []

    def test_short_blip_ignored(self):
        pcm = _tone(0.05, loud=True) + _tone(1.0, loud=False)
        assert segment_pcm(pcm, config=VadConfig()) == []
