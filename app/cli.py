from pathlib import Path
import argparse
import sys
import asyncio
from app.config import load_config
from app.logging import setup_logging
from app.ffmpeg import find_ffmpeg, find_ffprobe, probe_media, require_audio, mux_video_and_audio, stretch_audio_to_duration
from app.pipeline import AudioJobRequest, run_audio_translation_job, PipelineDependencies
from app.progress import ExitCode, format_progress
from app.metrics import summarize_job, calculate_rtf


def main():
    parser = argparse.ArgumentParser(description="Dub MP4 videos with Gemini Live Translation")
    parser.add_argument('--input', type=Path, required=True, help='Input MP4 file')
    parser.add_argument('--output', type=Path, required=True, help='Output MP4 file')
    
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
            
            deps = PipelineDependencies(ffmpeg_path=ffmpeg_path)
            result = asyncio.run(run_audio_translation_job(request, deps))
            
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
            
            from app.errors import (
                ConfigurationError, InputMediaError, DurationExceededError,
                FFmpegError, FFmpegNotFoundError, ProbeError, AudioExtractionError, MuxError,
                GeminiError, AuthenticationError, InvalidModelError, RateLimitError,
                QuotaExceededError, SessionError, ConnectionError, InvalidAudioError,
                OutputError, InternalError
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
    
    except SystemExit:
        raise
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)


if __name__ == "__main__":
    main()