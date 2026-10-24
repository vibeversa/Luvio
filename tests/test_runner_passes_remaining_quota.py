"""Runner passes real remaining quota to planner and calculates overflow fallback."""

from __future__ import annotations

from app.orchestration.quota import (
    DEFAULT_TTS_MODEL,
    FALLBACK_TTS_MODEL,
    QuotaPlanner,
)


def test_runner_uses_remaining():
    planner = QuotaPlanner()

    # Normal 500s video (~3-4 chunks of 165s) with full quota
    plan_full = planner.plan(500.0)
    assert plan_full.primary_tts_chunks == 4
    assert plan_full.fallback_tts_chunks == 0

    # With only 4 calls remaining on the primary model (leaves 2 planned after 20% reserve of 2)
    plan_constrained = planner.plan(
        500.0,
        remaining={DEFAULT_TTS_MODEL: 4},
    )
    assert plan_constrained.primary_tts_chunks == 2
    assert plan_constrained.fallback_tts_chunks == 2
    assert any(FALLBACK_TTS_MODEL in note for note in plan_constrained.notes)

    # Exhausted primary quota: all chunks route to fallback
    plan_exhausted = planner.plan(
        500.0,
        remaining={DEFAULT_TTS_MODEL: 0},
    )
    assert plan_exhausted.primary_tts_chunks == 0
    assert plan_exhausted.fallback_tts_chunks == 4
