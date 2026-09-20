import wave
import pytest
from app.dubbing import DubbingProject, DubbingSegment
from app.segment_pipeline import (
    PassthroughTranslator, ToneTTS, mix_with_background_bed,
    render_dialogue_track, synthesize_project, time_project,
    translate_project,
)


def _project() -> DubbingProject:
    return DubbingProject(
        project_id="p", source_media="m",
        segments=[
            DubbingSegment(id="a", source_start=0.0, source_end=2.0, source_text="hello"),
            DubbingSegment(id="b", source_start=2.0, source_end=4.0, source_text="world"),
        ],
    )


class TestSegmentPipeline:
    @pytest.mark.asyncio
    async def test_translate_then_synthesize_time_render(self, tmp_path):
        p = _project()
        await translate_project(p, PassthroughTranslator())
        assert p.segments[0].translated_text == "[fa] hello"
        # Short text -> short tone: force exact 2s fit via per-char rate.
        tts = ToneTTS(seconds_per_char=2.0 / len("[fa] hello"))
        await synthesize_project(p, tts, tmp_path / "tts")
        assert all(s.status == "synthesized" for s in p.segments)
        plans = time_project(p)
        assert [x.placed_start for x in plans] == [0.0, 2.0]
        out = tmp_path / "dialogue.wav"
        render_dialogue_track(p, plans, out, total_duration_s=4.0)
        with wave.open(str(out), "rb") as wav:
            assert wav.getnframes() == 4 * 24000

    @pytest.mark.asyncio
    async def test_synthesize_cache_hit(self, tmp_path):
        p = _project()
        await translate_project(p, PassthroughTranslator())
        tts = ToneTTS()
        await synthesize_project(p, tts, tmp_path / "tts")
        first = [s.audio_path for s in p.segments]
        await synthesize_project(p, tts, tmp_path / "tts")
        assert [s.audio_path for s in p.segments] == first

    @pytest.mark.asyncio
    async def test_synthesize_requires_translation(self, tmp_path):
        from app.errors import OutputError
        with pytest.raises(OutputError):
            await synthesize_project(_project(), ToneTTS(), tmp_path / "tts")

    def test_mix_with_bed(self, tmp_path):
        from app.mixing import write_mono_s16_wav
        d = tmp_path / "d.wav"
        b = tmp_path / "b.wav"
        write_mono_s16_wav(d, b"\x01\x00" * 24000, 24000)
        write_mono_s16_wav(b, b"\x02\x00" * 24000, 24000)
        out = tmp_path / "mix.wav"
        mix_with_background_bed(d, b, out, bed_db=-20.0)
        assert out.stat().st_size > 44
