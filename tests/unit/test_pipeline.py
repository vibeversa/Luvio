import pytest
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path
from app.pipeline import AudioJobRequest, run_audio_translation_job, PipelineDependencies
from app.models import MediaInfo, PipelineStage, TranslationStats


class FakeDependencies(PipelineDependencies):
    def __init__(self):
        self.ffmpeg_path = Path("/fake/ffmpeg")
        self.media_info = None
        self.chunk_bytes_result = 3200
        self.pcm_chunks = []
        self.translation_stats = None
    
    def probe_media(self, path: Path):
        return self.media_info or MediaInfo(duration_seconds=60.0, has_video=True, has_audio=True, video_codec="h264", audio_codec="aac", audio_sample_rate=44100, audio_channels=2)
    
    def require_audio(self, media):
        if not media.has_audio:
            from app.errors import InputMediaError
            raise InputMediaError("No audio")
    
    def calculate_chunk_bytes(self, sample_rate: int, channels: int, sample_width: int, chunk_ms: int) -> int:
        return self.chunk_bytes_result
    
    def iter_pcm_chunks(self, *args):
        async def fake():
            for c in self.pcm_chunks:
                yield c
        return fake()
    
    def create_wav_writer(self, path):
        m = Mock()
        m.close = Mock()
        return m
    
    def create_translator(self, api_key):
        m = Mock()
        m.translate_stream = AsyncMock(return_value=self.translation_stats)
        return m


class TestPipeline:
    @pytest.mark.asyncio
    async def test_happy_path(self):
        deps = FakeDependencies()
        deps.translation_stats = TranslationStats(chunks_sent=2, chunks_received=2, input_bytes=12, output_bytes=12, session_duration_seconds=1.0)
        with patch('pathlib.Path.exists', return_value=True):
            request = AudioJobRequest(input_path=Path("/fake/input.mp4"), output_wav_path=Path("/fake/output.wav"), api_key="key")
            result = await run_audio_translation_job(request, deps)
            assert result.stats == deps.translation_stats
            assert PipelineStage.COMPLETED in result.stage_history

    @pytest.mark.asyncio
    async def test_missing_input(self):
        deps = FakeDependencies()
        with patch('pathlib.Path.exists', return_value=False):
            request = AudioJobRequest(input_path=Path("/nonexistent.mp4"), output_wav_path=Path("/out.wav"), api_key="key")
            from app.errors import InputMediaError
            with pytest.raises(InputMediaError):
                await run_audio_translation_job(request, deps)

    @pytest.mark.asyncio
    async def test_duration_exceeded(self):
        deps = FakeDependencies()
        deps.media_info = MediaInfo(duration_seconds=2000.0, has_video=True, has_audio=True, video_codec="h264", audio_codec="aac", audio_sample_rate=44100, audio_channels=2)
        with patch('pathlib.Path.exists', return_value=True):
            request = AudioJobRequest(input_path=Path("/fake.mp4"), output_wav_path=Path("/out.wav"), api_key="key", max_duration_seconds=1800)
            from app.errors import DurationExceededError
            with pytest.raises(DurationExceededError):
                await run_audio_translation_job(request, deps)
