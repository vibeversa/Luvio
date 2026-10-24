"""Quota ledger persists daily usage and respects reserve."""

from __future__ import annotations

from pathlib import Path

from app.orchestration.ledger import DEFAULT_TTS_MODEL, QuotaLedger


def test_ledger_written_and_reserved(tmp_path: Path):
    # Initial state
    ledger = QuotaLedger(date="2026-09-22", daily_limit=10, reserved_for_retry=2)
    assert ledger.available_for_plan() == 8
    assert ledger.remaining_for(DEFAULT_TTS_MODEL) == 10

    # Record usage
    ledger.record_usage(DEFAULT_TTS_MODEL, count=3, base=tmp_path)
    assert ledger.used == 3
    assert ledger.available_for_plan() == 5
    assert ledger.remaining_for(DEFAULT_TTS_MODEL) == 7

    # Load back from disk
    loaded = QuotaLedger.load(base=tmp_path, ledger_date="2026-09-22")
    assert loaded.used == 3
    assert loaded.available_for_plan() == 5
    assert loaded.remaining_for(DEFAULT_TTS_MODEL) == 7

    # Record usage again
    loaded.record_usage(DEFAULT_TTS_MODEL, count=5, base=tmp_path)
    assert loaded.used == 8
    assert loaded.available_for_plan() == 0  # 10 - 2 - 8 = 0
    assert loaded.remaining_for(DEFAULT_TTS_MODEL) == 2  # 10 - 8 = 2 (the reserved retry chunks)


def test_ledger_load_missing_returns_default(tmp_path: Path):
    ledger = QuotaLedger.load(base=tmp_path, ledger_date="2099-01-01")
    assert ledger.used == 0
    assert ledger.available_for_plan() == 8
    assert ledger.remaining_for(DEFAULT_TTS_MODEL) == 10
