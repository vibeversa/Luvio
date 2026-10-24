from app.metrics import AudioJobResult, calculate_rtf, summarize_job
from app.models import PipelineStage, TranslationStats


class TestMetrics:
    def test_normal_RTF_calculation(self):
        rtf = calculate_rtf(10.0, 5.0)
        assert rtf == 0.5

    def test_zero_duration_safety(self):
        rtf = calculate_rtf(0.0, 5.0)
        assert rtf == 0.0

    def test_summary_required_fields(self):
        stats = TranslationStats(
            chunks_sent=10, chunks_received=9, input_bytes=32000, output_bytes=48000, session_duration_seconds=1.0
        )
        result = AudioJobResult(stats=stats, stage_history=[PipelineStage.INIT, PipelineStage.COMPLETED])
        summary = summarize_job(result, wall_clock_seconds=2.0)
        assert "input_duration_seconds" in summary
        assert "wall_clock_seconds" in summary
        assert "rtf" in summary
        assert "chunks_sent" in summary
        assert "chunks_received" in summary
        assert "input_bytes" in summary
        assert "output_bytes" in summary

    def test_JSON_serializability(self):
        import json

        stats = TranslationStats(
            chunks_sent=5, chunks_received=5, input_bytes=16000, output_bytes=24000, session_duration_seconds=1.0
        )
        result = AudioJobResult(stats=stats, stage_history=[PipelineStage.INIT])
        summary = summarize_job(result, wall_clock_seconds=1.5)
        json_str = json.dumps(summary)
        parsed = json.loads(json_str)
        assert parsed["rtf"] == summary["rtf"]

    def test_no_API_key_leakage(self):
        stats = TranslationStats(
            chunks_sent=1, chunks_received=1, input_bytes=100, output_bytes=100, session_duration_seconds=1.0
        )
        result = AudioJobResult(stats=stats, stage_history=[PipelineStage.INIT])
        summary = summarize_job(result, wall_clock_seconds=1.0)
        for key in summary.keys():
            assert "api" not in key.lower()
            assert "key" not in key.lower()
