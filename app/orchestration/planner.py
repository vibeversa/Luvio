"""Whole-script translation planner (PLAN sections 41-42).

Prefer 1 translation request. Split into semantic chapters only when the
payload would exceed headroom below the model limits (900K input / 55K
output tokens vs 1M / 64K hard limits for gemini-3.8-flash).
"""

from __future__ import annotations

from dataclasses import dataclass

INPUT_TOKEN_HEADROOM = 900_000
OUTPUT_TOKEN_HEADROOM = 55_000

# Rough estimate: ~4 chars per token for English prose + JSON overhead.
_CHARS_PER_TOKEN = 4.0
_OUTPUT_EXPANSION = 1.3  # fa output tends to run longer than en input


@dataclass(frozen=True)
class TranslationPlan:
    requests: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    split: bool


def estimate_tokens(chars: int) -> int:
    return max(1, int(chars / _CHARS_PER_TOKEN))


def plan_translation(num_segments: int, total_source_chars: int) -> TranslationPlan:
    overhead = num_segments * 120  # per-segment JSON envelope
    in_tokens = estimate_tokens(total_source_chars + overhead)
    out_tokens = int(in_tokens * _OUTPUT_EXPANSION)
    split = in_tokens > INPUT_TOKEN_HEADROOM or out_tokens > OUTPUT_TOKEN_HEADROOM
    return TranslationPlan(
        requests=1 if not split else max(2, (in_tokens // INPUT_TOKEN_HEADROOM) + 1),
        estimated_input_tokens=in_tokens,
        estimated_output_tokens=out_tokens,
        split=split,
    )
