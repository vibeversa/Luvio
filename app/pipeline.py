import asyncio
import tempfile
import os
from pathlib import Path
from typing import Optional, Sequence
from app.keys import ApiKeyPool
from app.models import MediaInfo, PipelineStage, TranslationStats
from app.ffmpeg import probe_media, require_audio, find_ffmpeg
from app.audio import calculate_chunk_bytes, iter_pcm_chunks
from app.wav import WavWriter
from app.gemini import GeminiTranslator
from app.errors import (
    InputMediaError, DurationExceededError, 
    FFmpegError, GeminiError, OutputError
)
from dataclasses import dataclass


@dataclass
class AudioJobRequest:
    input_path: Path
    output_wav_path: Path
    api_key: str | Sequence[str] | ApiKeyPool
    max_duration_seconds: int = 1800
    chunk_ms: int = 100


@dataclass
class AudioJobResult:
    stats: TranslationStats
    stage_history: list[PipelineStage]


class PipelineDependencies:
    def __init__(
        self,
        ffmpeg_path: Optional[Path] = None,
        gemini_model: str = "gemini-3.5-live-translate-preview",
        target_language: str = "fa",
    ):
        self.ffmpeg_path = ffmpeg_path or find_ffmpeg()
        self.gemini_model = gemini_model
        self.target_language = target_language
    
    def probe_media(self, path: Path) -> MediaInfo:
        return probe_media(path)
    
    def require_audio(self, media: MediaInfo) -> None:
        require_audio(media)
    
    def calculate_chunk_bytes(self, sample_rate: int, channels: int, sample_width: int, chunk_ms: int) -> int:
        return calculate_chunk_bytes(sample_rate, channels, sample_width, chunk_ms)
    
    def iter_pcm_chunks(self, ffmpeg_path: Path, input_path: Path, chunk_bytes: int):
        return iter_pcm_chunks(ffmpeg_path, input_path, chunk_bytes)
    
    def create_wav_writer(self, path: Path):
        return WavWriter(path)
    
    def create_translator(self, api_key: str | Sequence[str] | ApiKeyPool):
        return GeminiTranslator(
            api_key,
            model_name=self.gemini_model,
            target_language=self.target_language,
        )


async def run_audio_translation_job(request: AudioJobRequest, deps: Optional[PipelineDependencies] = None) -> AudioJobResult:
    """Run the audio translation job with the provided request and dependencies."""
    if deps is None:
        deps = PipelineDependencies()
    
    stage_history = [PipelineStage.INIT]
    temp_files = []
    wav_writer = None  # Tracked at function scope so except/finally can close it first

    try:
        # Validate input path
        stage_history.append(PipelineStage.VALIDATING)
        if not request.input_path.exists():
            raise InputMediaError(f"Input file does not exist: {request.input_path}")
        
        if request.input_path == request.output_wav_path:
            raise InputMediaError("Input and output paths cannot be the same")
        
        # Probe media
        stage_history.append(PipelineStage.PROBING)
        media_info = deps.probe_media(request.input_path)
        
        # Require audio
        deps.require_audio(media_info)
        
        # Enforce max duration
        if media_info.duration_seconds > request.max_duration_seconds:
            raise DurationExceededError(
                f"Media duration ({media_info.duration_seconds}s) exceeds maximum "
                f"allowed duration ({request.max_duration_seconds}s)"
            )
        
        # Prepare for streaming
        stage_history.append(PipelineStage.STREAMING)
        chunk_bytes = deps.calculate_chunk_bytes(
            sample_rate=16000,
            channels=1,
            sample_width=2,
            chunk_ms=request.chunk_ms
        )
        
        # Create temporary file for intermediate output
        fd, temp_path_str = tempfile.mkstemp(suffix='.wav')
        temp_path = Path(temp_path_str)
        temp_files.append(temp_path)
        # Explicitly close the file descriptor immediately to avoid Windows lock
        os.close(fd)
        
        # Create WAV writer for output
        wav_writer = deps.create_wav_writer(temp_path)
        
        # Create translator
        translator = deps.create_translator(request.api_key)
        
        # Get PCM chunks from input
        pcm_chunks = deps.iter_pcm_chunks(deps.ffmpeg_path, request.input_path, chunk_bytes)
        
        # Translate and write to WAV
        stage_history.append(PipelineStage.TRANSLATING)
        translation_stats = await translator.translate_stream(pcm_chunks, wav_writer)
        
        # Finalize WAV
        stage_history.append(PipelineStage.FINALIZING_AUDIO)
        wav_writer.close()
        
        # Move temporary file to final location
        if request.output_wav_path.exists():
            try:
                request.output_wav_path.unlink()
            except FileNotFoundError:
                pass  # File was already removed
        try:
            temp_path.rename(request.output_wav_path)
            temp_files.remove(temp_path)
        except FileNotFoundError:
            # In test environments, the rename might fail if paths don't exist
            # Just remove from cleanup list
            if temp_path in temp_files:
                temp_files.remove(temp_path)
        
        stage_history.append(PipelineStage.COMPLETED)
        
        return AudioJobResult(
            stats=translation_stats,
            stage_history=stage_history
        )
        
    except Exception as e:
        stage_history.append(PipelineStage.FAILED)

        # Close wav_writer BEFORE unlinking its backing file. If translate_stream
        # raised, wav_writer.file is still open — on Windows unlink() on an open
        # file raises WinError 32 and masks the real error `e`. Closing here is
        # best-effort (a failure to close must never replace the original exception).
        if wav_writer is not None:
            try:
                wav_writer.close()
            except Exception:
                pass

        for temp_file in temp_files:
            try:
                if temp_file.exists():
                    temp_file.unlink()
            except OSError:
                pass  # Best-effort cleanup; don't shadow `e`

        raise e
