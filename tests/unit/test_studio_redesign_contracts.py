"""Regression tests for the Studio Ink UI redesign contracts."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC_DIR = Path(__file__).resolve().parents[2] / "app" / "studio" / "static"


def test_select_job_resets_failed_segment_state() -> None:
    """Switching jobs must clear stale failure highlights and guard async callbacks (H-1)."""
    source = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    start = source.index("function selectJob(jobId)")
    body = source[start : start + 600]
    assert "currentJob = null;" in body
    assert "activeJobFailedSegmentIds = [];" in body
    assert "expandedSegmentIds.clear()" in body
    assert "timelineInstance.setFailedSegments([])" in body

    alert_start = source.index("function renderAlert(job, state)")
    alert_body = source[alert_start : alert_start + 500]
    assert 'if (state !== "failed" || !job.error)' in alert_body
    assert "activeJobFailedSegmentIds = [];" in alert_body

    seg_start = source.index("async function loadJobSegments(jobId")
    seg_body = source[seg_start : seg_start + 450]
    assert "jobId !== activeJobId" in seg_body

    poll_start = source.index("async function pollJobStatus(jobId)")
    poll_body = source[poll_start : poll_start + 400]
    assert "jobId !== activeJobId" in poll_body


def test_rerun_preview_skips_unchanged_params_without_suppressing_errors() -> None:
    """Opening Re-run modal unchanged must not fire HTTP 400 preview request (M-2)."""
    source = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    start = source.index("async function refreshRerunPreview()")
    body = source[start : start + 1400]
    assert "if (Object.keys(overrides).length === 0 && !fromStage)" in body
    assert "data.error || `HTTP ${res.status}`" in body
    assert "nothing to re-run|at least one changed parameter" not in body


def test_completed_stage_count_shows_verified_when_partial() -> None:
    """Completed status with fewer verified stages must label truthfully (M-4)."""
    source = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    dots_start = source.index("function renderStepDots(job)")
    dots_body = source[dots_start : dots_start + 1200]
    assert "verified" in dots_body

    stepper_start = source.index("function renderStepper(job, p)")
    stepper_body = source[stepper_start : stepper_start + 2200]
    assert "p.doneCount < p.total" in stepper_body
    assert "verified" in stepper_body


def test_qa_correction_css_rules_present() -> None:
    """Verify CSS fixes for H-2, M-1, M-5, L-1, L-2, L-3, and L-4."""
    css = (STATIC_DIR / "studio.css").read_text(encoding="utf-8")
    assert ".mobile-guide-link {\n  display: none !important;\n}" in css
    assert "@media (min-width: 901px)" in css
    assert "@media (max-width: 1150px)" in css
    assert "grid-template-columns: 76px minmax(0, 1fr);" in css
    assert ".job-head-line {\n    flex-direction: column;" in css
    assert "#settings-api-key-card #cfg-google-api-key {" in css
    assert "padding-bottom: 120px;" in css


def test_studio_ink_tokens_and_breakpoints() -> None:
    css = (STATIC_DIR / "studio.css").read_text(encoding="utf-8")
    assert "#8b7cf6" in css
    assert "#6d5be0" in css
    assert "#6450e4" in css
    assert "#5643d6" in css
    assert "prefers-reduced-motion" in css
    assert "@media (max-width: 1080px)" in css
    assert "@media (max-width: 900px)" in css
    assert "@media (max-width: 560px)" in css


def test_index_html_redesign_structure() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for hook in (
        'id="btn-menu"',
        'id="btn-drawer-close"',
        'id="sidebar-scrim"',
        'id="btn-topbar-new-job"',
        'class="jd-grid"',
        'class="jd-aside"',
        'class="jd-main"',
        'class="pipeline-steps vsteps"',
        'id="player-placeholder"',
        'class="settings-grid"',
        'id="settings-nav"',
        'id="settings-save-bar"',
        'id="settings-dirty-dot"',
        'class="settings-guardrails-details"',
    ):
        assert hook in html, f"Missing redesign hook: {hook}"

    # Approved decision: User Guide TOC is on the LEFT (before .guide-body).
    guide_start = html.index('id="view-guide"')
    guide_html = html[guide_start : guide_start + 1500]
    assert guide_html.index("guide-toc-aside") < guide_html.index("guide-body")


def test_guide_css_left_toc_and_breakpoints() -> None:
    css = (STATIC_DIR / "guide.css").read_text(encoding="utf-8")
    assert "grid-template-columns: 232px minmax(0, 1fr);" in css
    assert "@media (max-width: 1080px)" in css
    assert "@media (max-width: 900px)" in css


def test_waveform_uses_iris_violet_and_empty_state() -> None:
    js = (STATIC_DIR / "waveform.js").read_text(encoding="utf-8")
    assert "139, 124, 246" in js
    assert "100, 80, 228" in js
    assert "Audio peaks unavailable" in js


def test_dashboard_status_vocabulary_separates_stopped_from_active() -> None:
    js = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    stats_start = js.index("function renderStats()")
    stats_body = js[stats_start : stats_start + 600]
    assert 's === "running" || s === "queued"' in stats_body
    assert 's === "stopped"' not in stats_body

    filter_start = js.index("function matchesJobFilter(job, filter)")
    filter_body = js[filter_start : filter_start + 500]
    assert 'if (filter === "stopped") return s === "stopped";' in filter_body
    assert 'if (filter === "cancelled") return s === "cancelled";' in filter_body


@pytest.mark.parametrize(
    "filename",
    ["studio.js", "timeline.js", "waveform.js", "guide.js", "studio_delete_confirm.js"],
)
def test_static_js_syntax(filename: str) -> None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    proc = subprocess.run(
        ["node", "--check", str(STATIC_DIR / filename)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{filename} syntax error:\n{proc.stderr}"
