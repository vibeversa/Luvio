from enum import IntEnum


class ExitCode(IntEnum):
    SUCCESS = 0
    CLI_USAGE_ERROR = 2
    CONFIG_ERROR = 10
    INPUT_ERROR = 20
    FFMPEG_ERROR = 30
    GEMINI_ERROR = 40
    OUTPUT_ERROR = 50
    INTERNAL_ERROR = 60


def format_progress(current_stage: int, total_stages: int, stage_name: str) -> str:
    """Format progress message for CLI output."""
    return f"[{current_stage}/{total_stages}] {stage_name}..."
