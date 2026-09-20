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


def main():
    parser = argparse.ArgumentParser(description="Dub MP4 videos with Gemini Live Translation")
    parser.add_argument('--input', type=Path, required=True, help='Input MP4 file')
    parser.add_argument('--output', type=Path, required=True, help='Output MP4 file')
    parser.add_argument('--mode', choices=('fast', 'segment'), default='fast',
                        help='fast: legacy Live stream + global stretch; segment: IR timing/mix path')
    parser.add_argument('--segments', type=Path, default=None,
                        help='Segment JSON for --mode segment (see app/dubbing.py)')
    parser.add_argument('--job-dir', type=Path, default=None,
                        help='Durable job dir for manifest/cache (default: <output>.job)')
    parser.add_argument('--bed-db', type=float, default=-20.0,
                        help='Background bed attenuation in dB (segment mode)')
    parser.add_argument('--tts', choices=('tone',), default='tone',
                        help='Segment-mode TTS stand-in (real TTS provider slots into SegmentTTS)')
    parser.add_argument('--source-lang', default=None, help='Override source language (segment mode)')
    parser.add_argument('--target-lang', default=None, help='Override target language (segment mode)')
    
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

        if args.mode == "segment":
            _run_segment_mode(args, config, ffmpeg_path, media_info)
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


def _run_segment_mode(args, config, ffmpeg_path, media_info) -> None:
    """Quality path: segments -> TTS -> per-segment timing -> mix -> mux."""
    import json
    import subprocess
    import uuid

    from app.dubbing import DubbingProject, load_segments_json
    from app.errors import InputMediaError, OutputError
    from app.manifest import (
        create_manifest, is_stage_complete, load_manifest,
        mark_stage_complete, sha256_file,
    )
    from app.mixing import quality_gates
    from app.segment_pipeline import (
        ToneTTS, mix_with_background_bed, render_dialogue_track,
        stretch_segment_wavs, synthesize_project, time_project,
    )

    if not args.segments or not args.segments.exists():
        print("Error: --mode segment requires --segments <segments.json>", file=sys.stderr)
        sys.exit(ExitCode.INPUT_ERROR)

    job_dir = args.job_dir or args.output.with_suffix(".job")
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        manifest = load_manifest(job_dir)
        if manifest.input_sha256 and manifest.input_sha256 != sha256_file(args.input):
            print("Error: job dir belongs to a different input (hash mismatch)", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)
    except FileNotFoundError:
        manifest = create_manifest(
            job_dir,
            input_path=args.input,
            source_language=args.source_lang or "en",
            target_language=args.target_lang or config.target_language,
        )
    print(f"[1/6] Job {manifest.job_id} (resume: {manifest.completed_stages})")

    source_lang = args.source_lang or manifest.source_language
    target_lang = args.target_lang or manifest.target_language

    # SEGMENTED
    segments = load_segments_json(args.segments)
    project = DubbingProject(
        project_id=manifest.job_id,
        source_media=str(args.input),
        source_language=source_lang,
        target_language=target_lang,
        segments=segments,
    )
    project_path = job_dir / "project.json"
    project_path.write_text(json.dumps(project.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    if not is_stage_complete(job_dir, "SEGMENTED"):
        mark_stage_complete(job_dir, "SEGMENTED", {"project": "project.json"})
    print(f"[2/6] Segmented: {len(segments)} segments")

    # TRANSLATED (v1: segments file must already carry translations)
    missing = [s.id for s in project.segments if not s.translated_text]
    if missing:
        print(
            f"Error: segments lack translated_text for {missing}. "
            "Translate them first (text-MT provider not yet wired; "
            "see SegmentTranslator protocol).",
            file=sys.stderr,
        )
        sys.exit(ExitCode.INPUT_ERROR)
    if not is_stage_complete(job_dir, "TRANSLATED"):
        mark_stage_complete(job_dir, "TRANSLATED", {"project": "project.json"})
    print("[3/6] Translated (from segments file)")

    # TTS_READY (dev stand-in ToneTTS; real voice provider implements SegmentTTS)
    print("[4/6] Synthesizing per-segment audio (--tts tone: dev stand-in, not a real voice)")
    tts = ToneTTS()
    asyncio.run(synthesize_project(project, tts, job_dir / "tts"))
    project_path.write_text(json.dumps(project.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    # Manifest requires real files: register one sample WAV as proof.
    if not is_stage_complete(job_dir, "TTS_READY"):
        first = next(iter((job_dir / "tts").glob("*.wav")), None)
        if first is None:
            raise OutputError("TTS produced no audio")
        mark_stage_complete(job_dir, "TTS_READY", {"tts_sample": str(first.relative_to(job_dir))})

    # TIMED
    plans = time_project(project)
    timing_path = job_dir / "timing.json"
    timing_path.write_text(
        json.dumps([vars(p) for p in plans], indent=2), encoding="utf-8"
    )
    if not is_stage_complete(job_dir, "TIMED"):
        mark_stage_complete(job_dir, "TIMED", {"timing": "timing.json"})
    for w in quality_gates(plans):
        print(f"QA warning [{w.code}]: {w.message}", file=sys.stderr)
    print("[5/6] Timing planned per-segment (no global stretch)")

    # Stretch fitted WAVs only where the plan calls for it, then assemble.
    fitted = stretch_segment_wavs(ffmpeg_path, project, plans, job_dir / "fitted")
    for seg in project.segments:
        seg.audio_path = str(fitted[seg.id])
    dialogue_path = job_dir / "dialogue.wav"
    render_dialogue_track(
        project, plans, dialogue_path,
        total_duration_s=media_info.duration_seconds,
    )

    # MIXED: dialogue over attenuated original bed (separator gap documented).
    background_path = job_dir / "background.wav"
    cmd = [
        str(ffmpeg_path), "-nostdin", "-loglevel", "error",
        "-i", str(args.input), "-map", "0:a:0", "-ac", "1", "-ar", "24000",
        "-f", "wav", "-y", str(background_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise OutputError(f"background extraction failed: {result.stderr}")
    mixed_path = job_dir / "mixed.wav"
    mix_with_background_bed(dialogue_path, background_path, mixed_path, bed_db=args.bed_db)
    mark_stage_complete(job_dir, "MIXED", {"mixed": "mixed.wav"})
    print("[6/6] Mixed dialogue + background bed")

    mux_video_and_audio(
        ffmpeg_path=ffmpeg_path,
        input_video_path=args.input,
        dubbed_audio_path=mixed_path,
        output_path=args.output,
        audio_bitrate=config.output_audio_bitrate,
    )
    mark_stage_complete(job_dir, "RENDERED", {})
    _ = uuid.uuid4  # keep import surface stable for future job ids


if __name__ == "__main__":
    main()