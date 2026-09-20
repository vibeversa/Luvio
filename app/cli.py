from pathlib import Path
import argparse
import logging
import sys
import asyncio
import time
from app.config import load_config
from app.logging import setup_logging
from app.ffmpeg import find_ffmpeg, find_ffprobe, probe_media, require_audio, mux_video_and_audio, stretch_audio_to_duration
from app.pipeline import AudioJobRequest, run_audio_translation_job, PipelineDependencies
from app.progress import ExitCode, format_progress
from app.metrics import summarize_job, calculate_rtf


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dub MP4 videos (Studio quality pipeline; fast Live preview available)"
    )
    parser.add_argument('--input', type=Path, required=True, help='Input MP4 file')
    parser.add_argument('--output', type=Path, required=True, help='Output MP4 file')
    parser.add_argument('--mode', choices=('fast', 'studio'), default='studio',
                        help='studio: segmented quality pipeline (default); '
                             'fast: Live-translate preview + global stretch')
    parser.add_argument('--job-dir', type=Path, default=None,
                        help='Durable job dir for manifest/cache (default: <output>.job)')
    parser.add_argument('--bed-db', type=float, default=-20.0,
                        help='Background bed attenuation in dB (studio mode)')
    parser.add_argument('--tts-strategy', choices=('quality', 'balanced', 'throughput'),
                        default='balanced', help='TTS quota routing (studio mode)')
    parser.add_argument('--voice', default='fa-narrator-01',
                        help='TTS voice profile id or alias (studio mode)')
    parser.add_argument('--gender', choices=('auto', 'male', 'female'), default='auto',
                        help='Speaker gender for dubbing voice: auto (detect from source audio), male, female')
    parser.add_argument('--resume', action='store_true',
                        help='Resume the existing job dir for this input (default: resume on same input)')
    parser.add_argument('--force-stage', default=None,
                        help='Re-run from this stage (e.g. TRANSLATED); drops it and later stages')
    parser.add_argument('--source-lang', '--source-language', dest='source_lang', default=None,
                        help='Override source language (studio mode)')
    parser.add_argument('--target-lang', '--target-language', dest='target_lang', default=None,
                        help='Override target language (studio mode)')
    parser.add_argument('--translation-model', default=None,
                        help='Override primary translation model (default: gemini-3.8-flash)')
    parser.add_argument('--transcribe-model', default=None,
                        help='Override primary transcription model (default: gemini-3.5-transcribe)')
    parser.add_argument('--tts-model', default=None,
                        help='Override primary TTS model (default: gemini-3.1-flash-tts-preview)')
    parser.add_argument('--repair-model', default=None,
                        help='Override primary repair model (default: gemini-3.5-flash-lite)')
    return parser


def _exit_for_error(e: Exception) -> "NoReturn":
    from app.errors import (
        ConfigurationError, InputMediaError, DurationExceededError,
        FFmpegError, FFmpegNotFoundError, ProbeError, AudioExtractionError, MuxError,
        GeminiError, AuthenticationError, InvalidModelError, RateLimitError,
        QuotaExceededError, SessionError, ConnectionError, InvalidAudioError,
        OutputError,
    )

    if isinstance(e, ConfigurationError):
        print(f"Configuration error: {e}", file=sys.stderr)
        sys.exit(ExitCode.CONFIG_ERROR)
    elif isinstance(e, (InputMediaError, DurationExceededError)):
        print(f"Input error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INPUT_ERROR)
    elif isinstance(e, (FFmpegError, FFmpegNotFoundError, ProbeError, AudioExtractionError, MuxError)):
        print(f"FFmpeg error: {e}", file=sys.stderr)
        sys.exit(ExitCode.FFMPEG_ERROR)
    elif isinstance(e, (GeminiError, AuthenticationError, InvalidModelError, RateLimitError,
                      QuotaExceededError, SessionError, ConnectionError, InvalidAudioError)):
        print(f"Gemini error: {e}", file=sys.stderr)
        sys.exit(ExitCode.GEMINI_ERROR)
    elif isinstance(e, OutputError):
        print(f"Output error: {e}", file=sys.stderr)
        sys.exit(ExitCode.OUTPUT_ERROR)
    else:
        print(f"Internal error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)


def main():
    parser = build_parser()
    args = parser.parse_args()
    
    try:
        # Validate input file existence BEFORE loading config
        print(format_progress(1, 5, "Validating input"))
        if not args.input.exists():
            print(f"Error: Input file does not exist: {args.input}", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)
        
        if args.input == args.output:
            print("Error: Input and output paths cannot be the same", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)
        
        # Now load configuration
        config = load_config()
        setup_logging(config.log_level)
        ffmpeg_path = find_ffmpeg()
        ffprobe_path = find_ffprobe()
        
        # Probe input
        print(format_progress(2, 5, "Probing media"))
        media_info = probe_media(args.input)
        require_audio(media_info)
        
        if media_info.duration_seconds > config.max_duration_seconds:
            print(f"Error: Input duration exceeds maximum allowed", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)

        if args.mode == "studio":
            _run_studio_mode(args, config, ffmpeg_path, media_info)
            print("Done.")
            sys.exit(ExitCode.SUCCESS)
        
        temp_audio_path = args.output.with_suffix('.dub.wav.tmp')
        final_audio_path = args.output.with_suffix('.dub.wav')
        stretched_audio_path = args.output.with_suffix('.dub.stretched.wav')
        
        try:
            print(format_progress(3, 5, "Translating with Gemini"))
            request = AudioJobRequest(
                input_path=args.input,
                output_wav_path=temp_audio_path,
                api_key=config.google_api_key,
                max_duration_seconds=config.max_duration_seconds,
                chunk_ms=config.chunk_ms
            )
            
            deps = PipelineDependencies(
                ffmpeg_path=ffmpeg_path,
                gemini_model=config.gemini_model,
                target_language=config.target_language,
            )
            job_start = time.monotonic()
            result = asyncio.run(run_audio_translation_job(request, deps))
            job_seconds = time.monotonic() - job_start
            summary = summarize_job(result, wall_clock_seconds=job_seconds)
            logging.getLogger("app").info(
                "translation complete: chunks_sent=%s chunks_received=%s "
                "input_bytes=%s output_bytes=%s rtf=%.2f wall_clock=%.1fs",
                summary.get("chunks_sent"), summary.get("chunks_received"),
                summary.get("input_bytes"), summary.get("output_bytes"),
                summary.get("rtf", 0.0), summary.get("wall_clock_seconds", job_seconds),
            )
            
            temp_audio_path.rename(final_audio_path)
            
            print(format_progress(4, 5, "Finalizing Persian audio"))

            # Time-stretch the dubbed audio to match the original video's
            # duration exactly (global sync fix — corrects overall length
            # drift; does not correct mid-video sentence-level drift).
            stretch_audio_to_duration(
                ffmpeg_path=ffmpeg_path,
                input_audio_path=final_audio_path,
                target_duration_seconds=media_info.duration_seconds,
                output_audio_path=stretched_audio_path,
            )
            
            print(format_progress(5, 5, "Muxing video"))
            mux_video_and_audio(
                ffmpeg_path=ffmpeg_path,
                input_video_path=args.input,
                dubbed_audio_path=stretched_audio_path,
                output_path=args.output,
                audio_bitrate=config.output_audio_bitrate
            )
            
            if final_audio_path.exists():
                final_audio_path.unlink()
            if stretched_audio_path.exists():
                stretched_audio_path.unlink()
            
            print("Done.")
            sys.exit(ExitCode.SUCCESS)
            
        except Exception as e:
            if temp_audio_path.exists():
                temp_audio_path.unlink()
            if final_audio_path.exists():
                final_audio_path.unlink()
            if stretched_audio_path.exists():
                stretched_audio_path.unlink()
            
            _exit_for_error(e)
    
    except SystemExit:
        raise
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)


def _run_studio_mode(args, config, ffmpeg_path, media_info) -> None:
    """Studio pipeline: STT -> segments -> translation -> TTS -> align -> mix -> mux."""
    import re

    from app.orchestration.runner import (
        default_studio_context,
        resolve_voice,
        run_studio_job,
    )

    voice = resolve_voice(args.voice, gender=args.gender)
    base = args.job_dir or args.output.with_suffix(".job")
    job_id = re.sub(r'[<>:"/\\|?*]', "_", args.input.stem).strip() or "job"

    ctx = default_studio_context(
        api_key=config.google_api_key,
        input_path=args.input,
        source_language=args.source_lang or "en",
        target_language=args.target_lang or config.target_language,
        voice=voice,
        gender=args.gender,
        tts_strategy=args.tts_strategy,
        ffmpeg_path=ffmpeg_path,
        audio_bitrate=config.output_audio_bitrate,
        bed_db=args.bed_db,
        final_destination=args.output,
        force_stage=args.force_stage.upper() if args.force_stage else None,
        translation_model=args.translation_model or config.translation_model,
        translation_fallbacks=config.translation_fallbacks,
        transcribe_model=args.transcribe_model or config.transcribe_model,
        transcribe_fallbacks=config.transcribe_fallbacks,
        tts_model=args.tts_model or config.tts_model,
        tts_fallbacks=config.tts_fallbacks,
        repair_model=args.repair_model or config.repair_model,
        repair_fallbacks=config.repair_fallbacks,
    )
    if args.resume:
        print(f"Resuming job {job_id} (completed stages reuse cached artifacts)")
    try:
        final = asyncio.run(run_studio_job(base, job_id, ctx))
    except Exception as e:
        _exit_for_error(e)
    print(f"Studio dub complete: {final}")


if __name__ == "__main__":
    main()
