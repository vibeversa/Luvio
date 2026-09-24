from dataclasses import dataclass
from typing import Any, Dict
from app.models import TranslationStats, PipelineStage


@dataclass
class AudioJobResult:
    stats: TranslationStats
    stage_history: list[PipelineStage]


def calculate_rtf(input_duration_seconds: float, processing_seconds: float) -> float:
    """
    Calculate the real-time factor (RTF).
    
    RTF = processing_time / input_duration
    
    Args:
        input_duration_seconds: Duration of input media in seconds
        processing_seconds: Time taken for processing in seconds
        
    Returns:
        Real-time factor as a float
    """
    if input_duration_seconds <= 0:
        return 0.0
    
    return processing_seconds / input_duration_seconds


def summarize_job(result: AudioJobResult, wall_clock_seconds: float) -> Dict[str, Any]:
    """
    Summarize job metrics.
    
    Args:
        result: AudioJobResult from pipeline execution
        wall_clock_seconds: Total wall clock time in seconds
        
    Returns:
        Dictionary containing job metrics
    """
    if result.stats is None:
        return {
            "wall_clock_seconds": wall_clock_seconds,
            "rtf": 0.0
        }
    
    input_duration_estimate = 0.0
    if result.stats.input_bytes > 0:
        input_duration_estimate = result.stats.input_bytes / 32000.0
    
    rtf = calculate_rtf(input_duration_estimate, wall_clock_seconds)
    
    summary = {
        "input_duration_seconds": input_duration_estimate,
        "wall_clock_seconds": wall_clock_seconds,
        "rtf": rtf,
        "chunks_sent": result.stats.chunks_sent,
        "chunks_received": result.stats.chunks_received,
        "input_bytes": result.stats.input_bytes,
        "output_bytes": result.stats.output_bytes,
        "stage_history": [stage.name for stage in result.stage_history]
    }
    
    return summary
