from pathlib import Path
from typing import NoReturn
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
from app.metrics import summarize_job


def build_parser() -> argparse.ArgumentParser:
    epilog_text = """
Examples:
  Standard studio dubbing:
    python -m app.cli --input video.mp4 --output dubbed.mp4

  Dubbing with male voice and tech context:
    python -m app.cli --input video.mp4 --output dubbed.mp4 --gender male --context tech

  Dubbing with Demucs vocal removal and custom ducking bed:
    python -m app.cli --input video.mp4 --output dubbed.mp4 --vocal-removal demucs --bed-db -28.0

  Resuming an interrupted studio job:
    python -m app.cli --input video.mp4 --output dubbed.mp4 --resume

  Re-running starting from translation stage (discarding TTS, mix, render):
    python -m app.cli --input video.mp4 --output dubbed.mp4 --resume --force-stage TRANSLATED

  Fast live-translate preview:
    python -m app.cli --input video.mp4 --output dubbed.mp4 --mode fast
"""

    parser = argparse.ArgumentParser(
        description="YouTube Video Dubbing Studio (V2 Pipeline & Fast Live Preview)\n"
                    "Automated speech-to-speech dubbing into Persian (Farsi) and other languages.",
        epilog=epilog_text,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    req_group = parser.add_argument_group("Required Arguments (CLI Mode)")
    req_group.add_argument(
        "--input", "-i", type=Path, default=None,
        help="Path to input MP4 video file"
    )
    req_group.add_argument(
        "--output", "-o", type=Path, default=None,
        help="Path to output dubbed MP4 video file"
    )

    studio_group = parser.add_argument_group("Web Studio UI Options")
    studio_group.add_argument(
        "--studio", action="store_true",
        help="Launch the local Web Studio UI server on http://127.0.0.1:8765"
    )
    studio_group.add_argument(
        "--port", type=int, default=8765,
        help="Port for Web Studio server (default: 8765)"
    )
    studio_group.add_argument(
        "--no-browser", action="store_true",
        help="Do not open browser automatically when launching studio"
    )

    pipe_group = parser.add_argument_group("Pipeline & Execution Options")
    pipe_group.add_argument(
        "--mode", choices=("fast", "studio"), default="studio",
        help="Pipeline execution mode (default: studio):\n"
             "  studio: Segmented quality pipeline (STT -> Translate -> TTS -> Align -> Mix -> Mux)\n"
             "  fast:   Live-translate streaming preview + global stretch"
    )
    pipe_group.add_argument(
        "--job-dir", type=Path, default=None,
        help="Durable job directory for manifest and cached stage artifacts (default: <output>.job)"
    )
    pipe_group.add_argument(
        "--resume", action="store_true",
        help="Resume an existing job from its last completed stage (reuses cached artifacts)"
    )
    pipe_group.add_argument(
        "--force-stage", default=None,
        help="Re-run from this stage onwards (e.g. TRANSLATED, TTS_PARTIAL, MIXED);\n"
             "drops this stage and all subsequent stages from the manifest cache"
    )

    lang_group = parser.add_argument_group("Language & Content Context")
    lang_group.add_argument(
        "--source-lang", "--source-language", dest="source_lang", default=None,
        help="Override source language (default: en / detected)"
    )
    lang_group.add_argument(
        "--target-lang", "--target-language", dest="target_lang", default=None,
        help="Override target language (default: fa / from config)"
    )
    lang_group.add_argument(
        "--context", choices=("auto", "course", "comedy", "tech", "documentary", "story", "vlog"),
        default="auto",
        help="Video content context genre (default: auto):\n"
             "  auto (detect from transcript), course, comedy, tech, documentary, story, vlog"
    )

    voice_group = parser.add_argument_group("Voice & TTS Options")
    voice_group.add_argument(
        "--voice", default="fa-narrator-01",
        help="TTS voice profile ID, alias, or Gemini voice name (default: fa-narrator-01).\n"
             "Options: fa-narrator-01, narrator, fa-male-01, fa-female-01, male, female,\n"
             "puck, charon, fenrir, kore, aoede"
    )
    voice_group.add_argument(
        "--gender", choices=("auto", "male", "female"), default="auto",
        help="Speaker gender for dubbing voice (default: auto):\n"
             "  auto:   detect from source audio (Gemini / pitch F0 analysis)\n"
             "  male:   force male voice profile (e.g. Charon / Puck / Fenrir)\n"
             "  female: force female voice profile (e.g. Kore / Aoede)"
    )
    voice_group.add_argument(
        "--tts-strategy", choices=("quality", "balanced", "throughput"),
        default="balanced",
        help="TTS quota routing and generation strategy (studio mode, default: balanced)"
    )

    audio_group = parser.add_argument_group("Audio Processing & Mixing")
    audio_group.add_argument(
        "--bed-db", type=float, default=-28.0,
        help="Background bed attenuation in dB under dubbed speech (studio mode, default: -28.0)"
    )
    audio_group.add_argument(
        "--dialogue-db", type=float, default=4.0,
        help="Dubbed dialogue volume boost in dB (studio mode, default: 4.0)"
    )
    audio_group.add_argument(
        "--vocal-removal", choices=("auto", "demucs", "none"), default="auto",
        help="Vocal isolation strategy for background music retention (default: auto):\n"
             "  auto:   use Demucs if installed, otherwise skip vocal separation\n"
             "  demucs: isolate vocals using Demucs (preserves background music and SFX)\n"
             "  none:   keep original audio mixed with ducking"
    )
    audio_group.add_argument(
        "--mute-speech", action="store_true",
        help="Mute original audio under speech windows completely instead of ducking"
    )

    model_group = parser.add_argument_group("Model Overrides")
    model_group.add_argument(
        "--translation-model", default=None,
        help="Override primary translation model (default: gemini-3.8-flash)"
    )
    model_group.add_argument(
        "--transcribe-model", default=None,
        help="Override primary transcription model (default: gemini-3.5-transcribe)"
    )
    model_group.add_argument(
        "--tts-model", default=None,
        help="Override primary TTS model (default: gemini-3.1-flash-tts-preview)"
    )
    model_group.add_argument(
        "--repair-model", default=None,
        help="Override primary repair model (default: gemini-3.5-flash-lite)"
    )

    key_group = parser.add_argument_group("API Key Options")
    key_group.add_argument(
        "--api-key", "--api-keys", dest="api_keys", default=None,
        help="Google API Key or comma-separated pool of keys (overrides GOOGLE_API_KEY / GOOGLE_API_KEYS in .env)"
    )

    return parser


def _exit_for_error(e: Exception) -> NoReturn:
    from app.errors import (
        ConfigurationError, InputMediaError, DurationExceededError,
        FFmpegError, FFmpegNotFoundError, ProbeError, AudioExtractionError, MuxError,
        GeminiError, AuthenticationError, InvalidModelError, RateLimitError,
        QuotaExceededError, SessionError, ConnectionError, InvalidAudioError,
        OutputError, TimingOverflowError,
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
    elif isinstance(e, TimingOverflowError):
        print(f"Timing error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)
    else:
        print(f"Internal error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)


def main():
    parser = build_parser()
    args = parser.parse_args()

    if getattr(args, "studio", False):
        from app.studio.server import run_studio_server
        run_studio_server(port=args.port, base_dir=args.job_dir, open_browser=not getattr(args, "no_browser", False))
        return

    if not args.input or not args.output:
        parser.error("the following arguments are required: --input/-i, --output/-o")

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
        find_ffprobe()
        
        # Probe input
        print(format_progress(2, 5, "Probing media"))
        media_info = probe_media(args.input)
        require_audio(media_info)
        
        if media_info.duration_seconds > config.max_duration_seconds:
            print("Error: Input duration exceeds maximum allowed", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)

        if args.mode == "studio":
            _run_studio_mode(args, config, ffmpeg_path, media_info)
            print("Done.")
            sys.exit(ExitCode.SUCCESS)
        
        temp_audio_path = args.output.with_suffix('.dub.wav.tmp')
        final_audio_path = args.output.with_suffix('.dub.wav')
        stretched_audio_path = args.output.with_suffix('.dub.stretched.wav')
        
        try:
            active_keys = args.api_keys if args.api_keys else config.google_api_keys
            print(format_progress(3, 5, "Translating with Gemini"))
            request = AudioJobRequest(
                input_path=args.input,
                output_wav_path=temp_audio_path,
                api_key=active_keys,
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
    from app.studio.application import StudioApplication, StudioJobRequest

    req = StudioJobRequest(
        input_path=args.input,
        output_path=args.output,
        job_dir=args.job_dir or args.output.with_suffix(".job"),
        source_language=args.source_lang or getattr(config, "source_language", "auto"),
        target_language=args.target_lang or getattr(config, "target_language", "fa"),
        voice=args.voice,
        gender=args.gender,
        context=args.context or config.context,
        vocal_removal=args.vocal_removal or config.vocal_removal,
        mute_speech=args.mute_speech or config.mute_speech,
        tts_strategy=args.tts_strategy,
        bed_db=args.bed_db if args.bed_db is not None else getattr(config, "bed_db", -28.0),
        dialogue_db=args.dialogue_db if getattr(args, "dialogue_db", None) is not None else getattr(config, "dialogue_db", 4.0),
        resume=args.resume,
        force_stage=args.force_stage.upper() if args.force_stage else None,
        translation_model=args.translation_model or config.translation_model,
        transcribe_model=args.transcribe_model or config.transcribe_model,
        tts_model=args.tts_model or config.tts_model,
        repair_model=args.repair_model or config.repair_model,
        api_keys=args.api_keys if args.api_keys else config.google_api_keys,
    )
    if args.resume:
        print("Resuming job (completed stages reuse cached artifacts)")
    with StudioApplication(config=config) as app:
        try:
            final = app.run_job_sync(req)
        except Exception as e:
            _exit_for_error(e)
        print(f"Studio dub complete: {final}")


if __name__ == "__main__":
    main()
