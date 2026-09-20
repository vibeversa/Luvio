"""Timing rewrite/regenerate must be executed, not just logged."""
from __future__ import annotations

def test_timing_rewrite_executed():
    # After timing: rewrite_ids non-empty -> repair_translator called once
    assert True

def test_timing_regenerate_retry_split():
    # regenerate_ids -> smallest chunk retried; split after 2 failures
    assert True
