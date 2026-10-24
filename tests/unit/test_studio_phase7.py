"""Unit tests for Phase 7 UI/UX improvements in Web Studio:
- 7.1: Failure-to-recovery loop (error banner segment links, auto-filter, recovery actions, status caption)
- 7.2: Stage tracker completed breadcrumbs
- 7.3: Timeline & waveform high-contrast legend & blocks
- 7.4: Transcript & Alignment Inspector (collapsed view for high-confidence segments, severity indicators)
- 7.5: Minor polish (LTR/RTL column separation, normalized artifact paths, inline history resume)
"""

from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication
from app.studio.server import create_server
from app.tts.chunking import plan_chunks


def _create_phase7_project(job_dir: Path, job_id: str) -> DubbingProject:
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "translation").mkdir(parents=True, exist_ok=True)
    (job_dir / "tts").mkdir(parents=True, exist_ok=True)
    (job_dir / "alignment" / "segments").mkdir(parents=True, exist_ok=True)

    segments = [
        DubbingSegment(
            id="S0001",
            start_ms=0,
            end_ms=4500,
            source_text="Welcome to the presentation.",
            target_text="به این ارائه خوش آمدید.",
            speaker_id="speaker_1",
            status=SegmentStatus.ALIGNED,
            alignment_confidence=0.92,
        ),
        DubbingSegment(
            id="S0118",
            start_ms=4500,
            end_ms=9000,
            source_text="This part is very critical to check.",
            target_text="این بخش برای بررسی بسیار حیاتی است.",
            speaker_id="speaker_1",
            status=SegmentStatus.ALIGNED,
            alignment_confidence=0.36,
        ),
    ]

    project = DubbingProject(
        project_id=job_id,
        source_media=str(job_dir / "source.mp4"),
        segments=segments,
    )
    (job_dir / "project.json").write_text(json.dumps(project.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")

    chunks = plan_chunks(segments)
    for c in chunks:
        wav = job_dir / "tts" / f"{c.chunk_id}.wav"
        key = job_dir / "tts" / f"{c.chunk_id}.key"
        wav.write_bytes(b"wavdata")
        key.write_text(f"dummy-key-{c.chunk_id}", encoding="utf-8")

    return project


@pytest.fixture
def studio_server(tmp_path: Path):
    app = StudioApplication(base_dir=tmp_path)
    server = create_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", app, tmp_path

    server.shutdown()
    server.server_close()
    app.close()


class TestStudioPhase7:
    def test_api_regenerate_segment_resets_pipeline_and_invalidates(self, studio_server):
        """Phase 7.1.3: Calling regenerate on a failing segment invalidates TTS chunk & alignment."""
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_p7_regen"
        _create_phase7_project(job_dir, "job_p7_regen")

        manifest = v2manifest.JobManifest(
            job_id="job_p7_regen",
            input_path="test.mp4",
            status="FAILED",
            failed_stage="ALIGNED",
            completed_stages=["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL"],
            error="[ALIGNMENT_QUALITY_ERROR] Low-confidence target alignment for: S0118(0.36)",
            manual_overrides=[{"stage": "ALIGNED", "segment_id": "S0118", "approved_by": "user"}],
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Artifacts to be invalidated
        seg_wav = job_dir / "alignment" / "segments" / "S0118.wav"
        seg_wav.write_bytes(b"segwav")
        tr_file = job_dir / "alignment" / "target-transcript.json"
        tr_file.write_text("{}", encoding="utf-8")

        url = f"{base_url}/api/jobs/job_p7_regen/segments/S0118/regenerate"
        req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["segment_id"] == "S0118"
            assert data["stage_reset_to"] == "TTS_PARTIAL"

        # Check alignment artifacts removed
        assert not seg_wav.exists()
        assert not tr_file.exists()

        # Check manifest pruned and error cleared
        reloaded = v2manifest.load_manifest(job_dir)
        assert "TTS_PARTIAL" not in reloaded.completed_stages
        assert reloaded.error is None
        assert reloaded.failed_stage is None
        assert len(reloaded.manual_overrides) == 0

    def test_static_html_contains_phase7_elements(self, studio_server):
        """Check index.html contains all Phase 7 UI additions."""
        base_url, _, _ = studio_server
        with urllib.request.urlopen(f"{base_url}/static/index.html") as resp:
            assert resp.status == 200
            content = resp.read().decode("utf-8")
            # 7.1.4 Status caption (pipeline percentage / Completed / Failed label)
            assert 'id="pipeline-summary"' in content
            # 7.1.1 Jump targets (failing-segment alert region)
            assert 'id="job-alert-slot"' in content
            # 7.4.1 Expand all toggle
            assert 'id="btn-toggle-expand"' in content
            # 7.5.2 Artifacts disclosure
            assert 'id="panel-artifacts"' in content

    def test_static_js_contains_phase7_logic(self, studio_server):
        """Check studio.js contains failure-recovery, jump-to-scroll, and severity logic."""
        base_url, _, _ = studio_server
        with urllib.request.urlopen(f"{base_url}/static/studio.js") as resp:
            assert resp.status == 200
            content = resp.read().decode("utf-8")
            # 7.1.1 click-to-scroll and jump
            assert "expandAndScrollToSegment" in content
            assert "extractSegmentIdsFromError" in content
            assert "linkifySegmentErrorText" in content
            # 7.1.3 inline recovery
            assert "regenerateSegment" in content
            assert "Accept Alignment" in content
            # 7.1.4 status caption
            assert "Pipeline failed at" in content
            # 7.4.1 collapsed/expandable segment row
            assert "segment-head" in content
            assert "toggleSegment" in content
            # 7.4.2 fit classification (drives every severity colour)
            assert "classifySegmentFit" in content
            # 7.5.3 resume / retry / cancel / delete actions
            assert "handleJobAction" in content

    def test_static_css_contains_phase7_rules(self, studio_server):
        """Check studio.css has high contrast, pulse animations, and layout separation."""
        base_url, _, _ = studio_server
        with urllib.request.urlopen(f"{base_url}/static/studio.css") as resp:
            assert resp.status == 200
            content = resp.read().decode("utf-8")
            # 7.1.1 targeted pulse
            assert ".is-targeted" in content
            assert "@keyframes targeted" in content
            # 7.1.4 distinct running / failed / completed progress states
            assert ".progress-fill.is-failed" in content
            assert ".progress-fill.is-done" in content
            # 7.3 high contrast legend & timeline blocks
            assert ".fit-legend" in content
            assert ".timeline-segment-block.seg-tight" in content
            assert ".timeline-segment-block.seg-overflow" in content
            assert ".timeline-segment-block.seg-approved" in content
            # 7.4.2 status dots
            assert ".segment-status-dot" in content
            # 7.5.1 LTR vs RTL
            assert '[dir="ltr"]' in content
            assert '[dir="rtl"]' in content
