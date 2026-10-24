"""Unit tests for data models."""

import pytest

from app.models import JobResult, MediaInfo, PipelineStage, StreamStats, TranslationStats


class TestMediaInfo:
    """Tests for MediaInfo dataclass."""

    def test_mediainfo_is_frozen(self) -> None:
        """MediaInfo is frozen (immutable)."""
        info = MediaInfo(
            duration_seconds=60.0,
            has_video=True,
            has_audio=True,
        )
        with pytest.raises(AttributeError):
            info.duration_seconds = 120.0  # type: ignore[misc]

    def test_mediainfo_with_all_fields(self) -> None:
        """MediaInfo accepts all optional fields."""
        info = MediaInfo(
            duration_seconds=120.5,
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            audio_sample_rate=48000,
            audio_channels=2,
        )
        assert info.duration_seconds == 120.5
        assert info.has_video is True
        assert info.has_audio is True
        assert info.video_codec == "h264"
        assert info.audio_codec == "aac"
        assert info.audio_sample_rate == 48000
        assert info.audio_channels == 2

    def test_mediainfo_defaults_optional_fields(self) -> None:
        """MediaInfo defaults optional fields to None."""
        info = MediaInfo(
            duration_seconds=30.0,
            has_video=False,
            has_audio=True,
        )
        assert info.video_codec is None
        assert info.audio_codec is None
        assert info.audio_sample_rate is None
        assert info.audio_channels is None


class TestPipelineStage:
    """Tests for PipelineStage enum."""

    def test_pipeline_stage_contains_init(self) -> None:
        """PipelineStage contains INIT stage."""
        assert PipelineStage.INIT.value == "init"

    def test_pipeline_stage_contains_validating(self) -> None:
        """PipelineStage contains VALIDATING stage."""
        assert PipelineStage.VALIDATING.value == "validating"

    def test_pipeline_stage_contains_probing(self) -> None:
        """PipelineStage contains PROBING stage."""
        assert PipelineStage.PROBING.value == "probing"

    def test_pipeline_stage_contains_streaming(self) -> None:
        """PipelineStage contains STREAMING stage."""
        assert PipelineStage.STREAMING.value == "streaming"

    def test_pipeline_stage_contains_translating(self) -> None:
        """PipelineStage contains TRANSLATING stage."""
        assert PipelineStage.TRANSLATING.value == "translating"

    def test_pipeline_stage_contains_finalizing_audio(self) -> None:
        """PipelineStage contains FINALIZING_AUDIO stage."""
        assert PipelineStage.FINALIZING_AUDIO.value == "finalizing_audio"

    def test_pipeline_stage_contains_muxing(self) -> None:
        """PipelineStage contains MUXING stage."""
        assert PipelineStage.MUXING.value == "muxing"

    def test_pipeline_stage_contains_completed(self) -> None:
        """PipelineStage contains COMPLETED stage."""
        assert PipelineStage.COMPLETED.value == "completed"

    def test_pipeline_stage_contains_failed(self) -> None:
        """PipelineStage contains FAILED stage."""
        assert PipelineStage.FAILED.value == "failed"

    def test_pipeline_stage_is_string_enum(self) -> None:
        """PipelineStage is a string-based enum."""
        assert isinstance(PipelineStage.INIT, str)
        assert PipelineStage.INIT == "init"


class TestStreamStats:
    """Tests for StreamStats dataclass."""

    def test_streamstats_default_values(self) -> None:
        """StreamStats has correct default values."""
        stats = StreamStats()
        assert stats.bytes_read == 0
        assert stats.chunks_read == 0
        assert stats.duration_seconds == 0.0

    def test_streamstats_custom_values(self) -> None:
        """StreamStats accepts custom values."""
        stats = StreamStats(
            bytes_read=32000,
            chunks_read=10,
            duration_seconds=1.0,
        )
        assert stats.bytes_read == 32000
        assert stats.chunks_read == 10
        assert stats.duration_seconds == 1.0

    def test_streamstats_is_frozen(self) -> None:
        """StreamStats is frozen (immutable)."""
        stats = StreamStats()
        with pytest.raises(AttributeError):
            stats.bytes_read = 1000  # type: ignore[misc]


class TestTranslationStats:
    """Tests for TranslationStats dataclass."""

    def test_translationstats_default_values(self) -> None:
        """TranslationStats has correct default values."""
        stats = TranslationStats()
        assert stats.chunks_sent == 0
        assert stats.chunks_received == 0
        assert stats.input_bytes == 0
        assert stats.output_bytes == 0
        assert stats.session_duration_seconds == 0.0

    def test_translationstats_custom_values(self) -> None:
        """TranslationStats accepts custom values."""
        stats = TranslationStats(
            chunks_sent=50,
            chunks_received=50,
            input_bytes=160000,
            output_bytes=192000,
            session_duration_seconds=5.0,
        )
        assert stats.chunks_sent == 50
        assert stats.chunks_received == 50
        assert stats.input_bytes == 160000
        assert stats.output_bytes == 192000
        assert stats.session_duration_seconds == 5.0

    def test_translationstats_is_frozen(self) -> None:
        """TranslationStats is frozen (immutable)."""
        stats = TranslationStats()
        with pytest.raises(AttributeError):
            stats.chunks_sent = 100  # type: ignore[misc]


class TestJobResult:
    """Tests for JobResult dataclass."""

    def test_jobresult_success(self) -> None:
        """JobResult represents successful completion."""
        result = JobResult(
            success=True,
            input_path="input.mp4",
            output_path="output.mp4",
            stage_reached=PipelineStage.COMPLETED,
        )
        assert result.success is True
        assert result.error_message is None
        assert result.stage_reached == PipelineStage.COMPLETED

    def test_jobresult_failure(self) -> None:
        """JobResult represents failed job."""
        result = JobResult(
            success=False,
            input_path="input.mp4",
            output_path="",
            stage_reached=PipelineStage.FAILED,
            error_message="Something went wrong",
        )
        assert result.success is False
        assert result.error_message == "Something went wrong"
        assert result.stage_reached == PipelineStage.FAILED

    def test_jobresult_with_stats(self) -> None:
        """JobResult can include stats."""
        stream_stats = StreamStats(bytes_read=1000, chunks_read=5, duration_seconds=0.5)
        translation_stats = TranslationStats(chunks_sent=5, chunks_received=5, input_bytes=1000, output_bytes=1200)
        result = JobResult(
            success=True,
            input_path="input.mp4",
            output_path="output.mp4",
            stage_reached=PipelineStage.COMPLETED,
            stream_stats=stream_stats,
            translation_stats=translation_stats,
            total_duration_seconds=0.5,
        )
        assert result.stream_stats is not None
        assert result.stream_stats.bytes_read == 1000
        assert result.translation_stats is not None
        assert result.translation_stats.chunks_sent == 5

    def test_jobresult_is_frozen(self) -> None:
        """JobResult is frozen (immutable)."""
        result = JobResult(
            success=True,
            input_path="input.mp4",
            output_path="output.mp4",
            stage_reached=PipelineStage.COMPLETED,
        )
        with pytest.raises(AttributeError):
            result.success = False  # type: ignore[misc]
