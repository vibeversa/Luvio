import argparse
import sys
from pathlib import Path
from typing import NoReturn

from app.config import load_config
from app.ffmpeg import find_ffmpeg, find_ffprobe, probe_media, require_audio
from app.logging import setup_logging
from app.progress import ExitCode, format_progress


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

  Re-running an existing job into another language, reusing Source/Transcribe/Segment:
    python -m app.cli --rerun my-video --target-lang es

  Re-running an existing job with a different voice, keeping the translation:
    python -m app.cli --rerun my-video --voice kore

  Duplicating a job into a new one and re-running the copy, original untouched:
    python -m app.cli --duplicate my-video --target-lang es

  Same, naming the copy:
    python -m app.cli --duplicate my-video --as my-video-spanish --voice kore
"""

    parser = argparse.ArgumentParser(
        description="Luvio — AI Video Dubbing Studio\n"
        "Automated speech-to-speech dubbing into Persian (Farsi) and other languages.",
        epilog=epilog_text,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    req_group = parser.add_argument_group("Required Arguments (CLI Mode)")
    req_group.add_argument("--input", "-i", type=Path, default=None, help="Path to input MP4 video file")
    req_group.add_argument("--url", default=None, help="URL of source video to download and dub (requires yt-dlp)")
    req_group.add_argument("--output", "-o", type=Path, default=None, help="Path to output dubbed MP4 video file")
    req_group.add_argument(
        "--cookies",
        dest="cookies",
        default=None,
        help="Path to cookies.txt (Netscape format) for yt-dlp authentication",
    )
    req_group.add_argument(
        "--cookies-from-browser",
        dest="cookies_from_browser",
        default=None,
        help="Extract cookies from browser (e.g. chrome, firefox, edge, brave) for yt-dlp authentication",
    )

    studio_group = parser.add_argument_group("Web Studio UI Options")
    studio_group.add_argument(
        "--studio", action="store_true", help="Launch the local Web Studio UI server on http://127.0.0.1:8765"
    )
    studio_group.add_argument("--port", type=int, default=8765, help="Port for Web Studio server (default: 8765)")
    studio_group.add_argument(
        "--no-browser", action="store_true", help="Do not open browser automatically when launching studio"
    )

    job_group = parser.add_argument_group("Job Management & Execution Options")
    job_group.add_argument(
        "--rerun",
        metavar="JOB_ID",
        default=None,
        help="Re-run an existing job with new parameters, reusing the stages the new\n"
        "parameters do not affect (e.g. --rerun my-video --target-lang es re-translates\n"
        "onward but keeps Source/Transcribe/Segment). Implies --resume; --input/-i and\n"
        "--output/-o are not needed. The stage to re-run from is derived from which\n"
        "parameters changed, and can be pulled earlier with --from-stage.",
    )
    job_group.add_argument(
        "--from-stage",
        default=None,
        help="With --rerun/--duplicate, re-run from at least this stage. Never honoured\n"
        "if it is later than the stage the changed parameters already require.",
    )
    job_group.add_argument(
        "--duplicate",
        metavar="JOB_ID",
        default=None,
        help="Copy an existing job into a new one and re-run the copy with new parameters.\n"
        "The original job is left completely untouched — its manifest, artifacts,\n"
        "source video and output file are all preserved. Like --rerun, the stage to\n"
        "re-run from is derived from which parameters changed.",
    )
    job_group.add_argument(
        "--as",
        dest="new_name",
        metavar="NAME",
        default=None,
        help="With --duplicate, name the new job (default: <job-id>-copy, -copy-2, …).\n"
        "Becomes a directory name, so it goes through the same sanitisation as a job title.",
    )
    job_group.add_argument(
        "--job-dir",
        type=Path,
        default=None,
        help="Durable job directory for manifest and cached stage artifacts (default: <output>.job,\n"
        "or .dub with --rerun)",
    )
    job_group.add_argument(
        "--resume",
        action="store_true",
        help="Resume an existing job from its last completed stage (reuses cached artifacts)",
    )
    job_group.add_argument(
        "--validate",
        metavar="JOB_ID",
        default=None,
        help="Validate the integrity of an existing job directory and its manifest.\n"
        "Standalone mode; mutually exclusive with --input, --output, --url, --rerun,\n"
        "--duplicate, and pipeline-stage flags.",
    )
    job_group.add_argument(
        "--force-stage",
        default=None,
        help="Re-run from this stage onwards (e.g. TRANSLATED, TTS_PARTIAL, MIXED);\n"
        "drops this stage and all subsequent stages from the manifest cache",
    )

    lang_group = parser.add_argument_group("Language & Content Context")
    lang_group.add_argument(
        "--source-lang",
        "--source-language",
        dest="source_lang",
        default=None,
        help="Override source language (default: en / detected)",
    )
    lang_group.add_argument(
        "--target-lang",
        "--target-language",
        dest="target_lang",
        default=None,
        help="Override target language (default: fa / from config)",
    )
    lang_group.add_argument(
        "--context",
        choices=("auto", "course", "comedy", "tech", "documentary", "story", "vlog"),
        default=None,
        help="Video content context genre (default: auto):\n"
        "  auto (detect from transcript), course, comedy, tech, documentary, story, vlog",
    )

    voice_group = parser.add_argument_group("Voice & TTS Options")
    voice_group.add_argument(
        "--voice",
        default=None,
        help="TTS voice profile ID, alias, or Gemini voice name (default: fa-narrator-01).\n"
        "Options: fa-narrator-01, narrator, fa-male-01, fa-female-01, male, female,\n"
        "puck, charon, fenrir, kore, aoede\n"
        "A named voice is used exactly as selected. Only the narrator default\n"
        "(fa-narrator-01 / narrator / male / female) is resolved from --gender.",
    )
    voice_group.add_argument(
        "--gender",
        choices=("auto", "male", "female"),
        default=None,
        help="Speaker gender for dubbing voice (default: auto):\n"
        "  auto:   detect from source audio (Gemini / pitch F0 analysis)\n"
        "  male:   force male voice profile (e.g. Charon / Puck / Fenrir)\n"
        "  female: force female voice profile (e.g. Kore / Aoede)\n"
        "Only consulted when --voice is the narrator default; an explicitly\n"
        "named voice is never swapped out for the detected one.",
    )
    voice_group.add_argument(
        "--tts-strategy",
        choices=("quality", "balanced", "throughput"),
        default=None,
        help="TTS quota routing and generation strategy (studio mode, default: balanced)",
    )

    audio_group = parser.add_argument_group("Audio Processing & Mixing")
    audio_group.add_argument(
        "--bed-db",
        type=float,
        default=None,
        help="Background bed attenuation in dB under dubbed speech (studio mode, default: -28.0)",
    )
    audio_group.add_argument(
        "--dialogue-db", type=float, default=None, help="Dubbed dialogue volume boost in dB (studio mode, default: 4.0)"
    )
    audio_group.add_argument(
        "--vocal-removal",
        choices=("auto", "demucs", "none"),
        default=None,
        help="Vocal isolation strategy for background music retention (default: auto):\n"
        "  auto:   use Demucs if installed, otherwise skip vocal separation\n"
        "  demucs: isolate vocals using Demucs (preserves background music and SFX)\n"
        "  none:   keep original audio mixed with ducking",
    )
    audio_group.add_argument(
        "--mute-speech",
        action="store_true",
        default=None,
        help="Mute original audio under speech windows completely instead of ducking",
    )

    model_group = parser.add_argument_group("Model Overrides")
    model_group.add_argument(
        "--pipeline-mode",
        choices=("regular", "live_segmented", "live_translate"),
        default=None,
        help="Dubbing pipeline workflow: regular (batch quality), live_segmented (Live API TTS + batch alignment), or live_translate (continuous audio-to-audio)",
    )
    model_group.add_argument(
        "--gemini-model",
        default=None,
        help="Override live translate model (default: gemini-4-live-translate)",
    )
    model_group.add_argument(
        "--translation-model", default=None, help="Override primary translation model (default: gemini-helium)"
    )
    model_group.add_argument(
        "--transcribe-model", default=None, help="Override primary transcription model (default: gemini-3.5-transcribe)"
    )
    model_group.add_argument(
        "--tts-model", default=None, help="Override primary TTS model (default: gemini-3.8-flash-tts)"
    )
    model_group.add_argument(
        "--repair-model", default=None, help="Override primary repair model (default: gemini-3.5-flash-lite)"
    )

    key_group = parser.add_argument_group("API Key Options")
    key_group.add_argument(
        "--api-key",
        "--api-keys",
        dest="api_keys",
        default=None,
        help="Google API Key or comma-separated pool of keys (overrides GOOGLE_API_KEY / GOOGLE_API_KEYS in .env)",
    )

    return parser


# CLI dest -> re-runnable parameter name (app/orchestration/rerun.py).
#
# Every one of these flags defaults to None so that "not supplied" stays
# distinguishable from "supplied the same value as last time". A re-run has to
# tell those apart: passing the recorded value through unchanged must be a
# no-op, not a reason to re-translate the whole script.
RERUN_ARG_DEST: dict[str, str] = {
    "pipeline_mode": "pipeline_mode",
    "gemini_model": "gemini_model",
    "source_lang": "source_language",
    "target_lang": "target_language",
    "context": "context",
    "voice": "voice",
    "gender": "gender",
    "tts_strategy": "tts_strategy",
    "bed_db": "bed_db",
    "dialogue_db": "dialogue_db",
    "vocal_removal": "vocal_removal",
    "mute_speech": "mute_speech",
    "translation_model": "translation_model",
    "transcribe_model": "transcribe_model",
    "tts_model": "tts_model",
    "repair_model": "repair_model",
}


def _rerun_overrides(args) -> dict:
    """The parameters the user actually typed on this invocation."""
    return {
        param: getattr(args, dest) for dest, param in RERUN_ARG_DEST.items() if getattr(args, dest, None) is not None
    }


# Stage id -> the name used in the --rerun report. `SOURCE_READY` is what the
# manifest stores and what --force-stage takes, but "Source" is what the person
# reading the terminal is actually looking for.
SHORT_STAGE_NAMES = {
    "SOURCE_READY": "Source",
    "TRANSCRIBED": "Transcribe",
    "SEGMENTED": "Segment",
    "TRANSLATED": "Translate",
    "TTS_PARTIAL": "TTS",
    "ALIGNED": "Align",
    "TIMED": "Time",
    "MIXED": "Mix",
    "RENDERED": "Render",
    "COMPLETED": "Done",
}


def _short_stage(stage: str) -> str:
    return SHORT_STAGE_NAMES.get(str(stage).upper(), str(stage))


def _exit_for_error(e: Exception) -> NoReturn:
    from app.errors import (
        AudioExtractionError,
        AuthenticationError,
        ConfigurationError,
        ConnectionError,
        DurationExceededError,
        FFmpegError,
        FFmpegNotFoundError,
        GeminiError,
        InputMediaError,
        InvalidAudioError,
        InvalidModelError,
        MediaDownloadError,
        MuxError,
        OutputError,
        ProbeError,
        QuotaExceededError,
        RateLimitError,
        SessionError,
        TimingOverflowError,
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
    elif isinstance(
        e,
        (
            GeminiError,
            AuthenticationError,
            InvalidModelError,
            RateLimitError,
            QuotaExceededError,
            SessionError,
            ConnectionError,
            InvalidAudioError,
        ),
    ):
        print(f"Gemini error: {e}", file=sys.stderr)
        sys.exit(ExitCode.GEMINI_ERROR)
    elif isinstance(e, OutputError):
        print(f"Output error: {e}", file=sys.stderr)
        sys.exit(ExitCode.OUTPUT_ERROR)
    elif isinstance(e, MediaDownloadError):
        print(f"Download error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)
    elif isinstance(e, TimingOverflowError):
        print(f"Timing error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)
    else:
        print(f"Internal error: {e}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)


def _run_validate_mode(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    conflicts: list[str] = []
    if args.input is not None:
        conflicts.append("--input/-i")
    if args.output is not None:
        conflicts.append("--output/-o")
    if getattr(args, "url", None) is not None:
        conflicts.append("--url")
    if getattr(args, "rerun", None) is not None:
        conflicts.append("--rerun")
    if getattr(args, "duplicate", None) is not None:
        conflicts.append("--duplicate")
    if getattr(args, "resume", False):
        conflicts.append("--resume")
    if getattr(args, "force_stage", None) is not None:
        conflicts.append("--force-stage")
    if getattr(args, "from_stage", None) is not None:
        conflicts.append("--from-stage")
    if getattr(args, "new_name", None) is not None:
        conflicts.append("--as")
    if getattr(args, "studio", False):
        conflicts.append("--studio")
    if getattr(args, "source_lang", None) is not None:
        conflicts.append("--source-lang")
    if getattr(args, "target_lang", None) is not None:
        conflicts.append("--target-lang")
    if getattr(args, "context", None) is not None:
        conflicts.append("--context")
    if getattr(args, "voice", None) is not None:
        conflicts.append("--voice")
    if getattr(args, "gender", None) is not None:
        conflicts.append("--gender")
    if getattr(args, "tts_strategy", None) is not None:
        conflicts.append("--tts-strategy")
    if getattr(args, "bed_db", None) is not None:
        conflicts.append("--bed-db")
    if getattr(args, "dialogue_db", None) is not None:
        conflicts.append("--dialogue-db")
    if getattr(args, "vocal_removal", None) is not None:
        conflicts.append("--vocal-removal")
    if getattr(args, "mute_speech", None):
        conflicts.append("--mute-speech")
    if getattr(args, "translation_model", None) is not None:
        conflicts.append("--translation-model")
    if getattr(args, "transcribe_model", None) is not None:
        conflicts.append("--transcribe-model")
    if getattr(args, "tts_model", None) is not None:
        conflicts.append("--tts-model")
    if getattr(args, "repair_model", None) is not None:
        conflicts.append("--repair-model")
    if getattr(args, "api_keys", None) is not None:
        conflicts.append("--api-key")

    if conflicts:
        parser.error(f"--validate is mutually exclusive with {', '.join(conflicts)}")

    import logging

    logger = logging.getLogger("app.cli")

    from app.studio.application import StudioApplication

    job_id = args.validate
    base_dir = getattr(args, "job_dir", None)
    try:
        with StudioApplication(base_dir=base_dir) as app:
            report = app.validate_job(job_id)
    except Exception as exc:
        logger.exception("Unexpected error validating job %s: %s", job_id, exc)
        print(f"Error validating job {job_id}: {exc}", file=sys.stderr)
        sys.exit(ExitCode.INTERNAL_ERROR)

    for check in report.checks:
        if check.ok:
            print(f"  [OK]   {check.name}")
        else:
            detail_str = f" — {check.detail}" if check.detail else ""
            print(f"  [FAIL] {check.name}{detail_str}")

    if report.ok:
        print(f"Job {job_id}: OK")
        sys.exit(ExitCode.SUCCESS)
    else:
        passed = sum(1 for c in report.checks if c.ok)
        total = len(report.checks)
        print(f"Job {job_id}: {passed}/{total} checks passed")
        sys.exit(ExitCode.INPUT_ERROR)


def main():
    parser = build_parser()
    args = parser.parse_args()

    if getattr(args, "validate", None) is not None:
        _run_validate_mode(parser, args)
        return

    if getattr(args, "studio", False):
        from app.studio.server import run_studio_server

        run_studio_server(port=args.port, base_dir=args.job_dir, open_browser=not getattr(args, "no_browser", False))
        return

    if getattr(args, "rerun", None) or getattr(args, "duplicate", None):
        if getattr(args, "url", None):
            parser.error("--url cannot be used with --rerun or --duplicate")
        # Both re-run an existing job, so neither needs --input/--output: the job
        # directory already records them, and re-using them is the point.
        try:
            config = load_config()
            setup_logging(config.log_level)
            if getattr(args, "duplicate", None):
                _run_duplicate_mode(args, config)
            else:
                _run_rerun_mode(args, config)
            print("Done.")
            sys.exit(ExitCode.SUCCESS)
        except SystemExit:
            raise
        except Exception as e:
            _exit_for_error(e)

    if args.input and getattr(args, "url", None):
        parser.error("--input/-i and --url are mutually exclusive")

    if not args.input and not getattr(args, "url", None):
        parser.error(
            "the following arguments are required: --input/-i or --url, --output/-o "
            "(or use --rerun/--duplicate <job-id> to re-run an existing job)"
        )

    if not args.output:
        parser.error("the following arguments are required: --output/-o")

    try:
        config = load_config()
        setup_logging(config.log_level)
        ffmpeg_path = find_ffmpeg()
        find_ffprobe()

        if getattr(args, "url", None):
            _run_studio_mode(args, config, ffmpeg_path, None)
            print("Done.")
            sys.exit(ExitCode.SUCCESS)

        # Validate input file existence BEFORE loading config
        print(format_progress(1, 5, "Validating input"))
        if not args.input.exists():
            print(f"Error: Input file does not exist: {args.input}", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)

        if args.input == args.output:
            print("Error: Input and output paths cannot be the same", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)

        # Probe input
        print(format_progress(2, 5, "Probing media"))
        media_info = probe_media(args.input)
        require_audio(media_info)

        if media_info.duration_seconds > config.max_duration_seconds:
            print("Error: Input duration exceeds maximum allowed", file=sys.stderr)
            sys.exit(ExitCode.INPUT_ERROR)

        _run_studio_mode(args, config, ffmpeg_path, media_info)
        print("Done.")
        sys.exit(ExitCode.SUCCESS)

    except SystemExit:
        raise
    except Exception as e:
        _exit_for_error(e)


def _print_rerun_report(report: dict, *, verb: str) -> None:
    """Print the plan a re-run or a duplicate will follow, before it happens."""
    reused = [_short_stage(s) for s in report["reused_stages"]] or ["(nothing)"]
    print(f"{verb} job {report['job_id']} from stage {_short_stage(report['from_stage'])} ({report['from_stage']})")
    print(f"  Reusing cached stages : {', '.join(reused)}")
    if report.get("new_job_id"):
        print(f"  New job                : {report['new_job_id']}")
    if report.get("copied_artifacts"):
        print(f"  Copying {len(report['copied_artifacts'])} artifact(s):")
        for rel in report["copied_artifacts"]:
            print(f"    + {rel}")
    if report.get("invalidated_artifacts"):
        print(f"  Discarding {len(report['invalidated_artifacts'])} derived artifact(s):")
        for rel in report["invalidated_artifacts"]:
            print(f"    - {rel}")
    for name, delta in report["changed"].items():
        print(f"  {name}: {delta['from']!r} -> {delta['to']!r}")
    if report["ignored_from_stage"]:
        print(
            f"  note: --from-stage was later than the changed parameters require; "
            f"re-running from {_short_stage(report['from_stage'])} instead"
        )
    if not report["changed"]:
        print("  (no parameter changed; re-running the requested stage as asked)")


def _run_rerun_mode(args, config) -> None:
    """Re-run an existing job with new parameters, reusing unaffected stages."""
    from app.studio.application import StudioApplication

    overrides = _rerun_overrides(args)
    from_stage = args.from_stage.upper() if args.from_stage else None

    # No --job-dir means the Studio default, which is also where
    # get_job_dir() looks for `<name>.job` and `videos/<name>.job` jobs.
    base_dir = args.job_dir

    with StudioApplication(base_dir=base_dir, config=config) as app:
        # Read-only preview first: a re-run spends API money and overwrites the
        # rendered output, so the user sees what survives before it happens.
        try:
            report = app.preview_rerun(args.rerun, overrides, from_stage=from_stage, base_dir=base_dir)
        except Exception as e:
            _exit_for_error(e)
            return  # unreachable; _exit_for_error always exits

        _print_rerun_report(report, verb="Re-running")

        try:
            final = app.rerun_job_sync(args.rerun, overrides, from_stage=from_stage, base_dir=base_dir)
        except Exception as e:
            _exit_for_error(e)
            return
    print(f"Studio re-run complete: {final}")


def _run_duplicate_mode(args, config) -> None:
    """Fork an existing job into a new one and re-run the copy."""
    from app.studio.application import StudioApplication

    overrides = _rerun_overrides(args)
    from_stage = args.from_stage.upper() if args.from_stage else None
    new_name = args.new_name or None
    base_dir = args.job_dir

    with StudioApplication(base_dir=base_dir, config=config) as app:
        try:
            report = app.preview_duplicate(
                args.duplicate,
                overrides,
                from_stage=from_stage,
                new_job_id=new_name,
                base_dir=base_dir,
            )
        except Exception as e:
            _exit_for_error(e)
            return

        _print_rerun_report(report, verb="Duplicating")
        print(f"  Original job left untouched: {args.duplicate}")

        try:
            final = app.duplicate_job_sync(
                args.duplicate,
                overrides,
                from_stage=from_stage,
                new_job_id=new_name,
                base_dir=base_dir,
            )
        except Exception as e:
            _exit_for_error(e)
            return
    print(f"Duplicate job complete: {report['new_job_id']} -> {final}")


def _run_studio_mode(args, config, ffmpeg_path, media_info) -> None:
    """Studio pipeline: STT -> segments -> translation -> TTS -> align -> mix -> mux."""
    from app.studio.application import StudioApplication, StudioJobRequest

    req = StudioJobRequest(
        input_path=args.input,
        output_path=args.output,
        job_dir=args.job_dir or (args.output.with_suffix(".job") if args.output else None),
        source_url=getattr(args, "url", None),
        source_language=args.source_lang or getattr(config, "source_language", "auto"),
        target_language=args.target_lang or getattr(config, "target_language", "fa"),
        pipeline_mode=args.pipeline_mode or getattr(config, "pipeline_mode", "regular"),
        # These flags default to None so a re-run can tell "not supplied" from
        # "supplied the same value again" (see _rerun_overrides). A new job has
        # nothing to compare against, so the documented defaults apply here.
        voice=args.voice or "fa-narrator-01",
        gender=args.gender or "auto",
        context=args.context or config.context,
        vocal_removal=args.vocal_removal or config.vocal_removal,
        mute_speech=args.mute_speech or config.mute_speech,
        tts_strategy=args.tts_strategy or "balanced",
        bed_db=args.bed_db if args.bed_db is not None else getattr(config, "bed_db", -28.0),
        dialogue_db=args.dialogue_db if args.dialogue_db is not None else getattr(config, "dialogue_db", 4.0),
        resume=args.resume,
        force_stage=args.force_stage.upper() if args.force_stage else None,
        gemini_model=args.gemini_model or getattr(config, "gemini_model", None),
        translation_model=args.translation_model or config.translation_model,
        transcribe_model=args.transcribe_model or config.transcribe_model,
        tts_model=args.tts_model or config.tts_model,
        repair_model=args.repair_model or config.repair_model,
        api_keys=args.api_keys if args.api_keys else config.google_api_keys,
        cookies_path=getattr(args, "cookies", None),
        cookies_from_browser=getattr(args, "cookies_from_browser", None),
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
