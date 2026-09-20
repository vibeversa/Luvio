"""Phase 3 tests: whole-script translation, no per-segment API calls."""

from __future__ import annotations

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.translation.prompts import build_repair_payload, build_translation_payload
from app.translation.service import (
    TranslationService,
    apply_translation,
    split_for_translation,
    translation_cache_key,
)
from app.translation.validators import collect_repair_ids, validate_translation_output


def _project(n: int = 3) -> DubbingProject:
    segs = [
        DubbingSegment(
            id=f"S{i + 1:04d}",
            start_ms=i * 3000,
            end_ms=i * 3000 + 2750,
            speaker_id="spk_1",
            source_text=f"Hello world number {i}",
        )
        for i in range(n)
    ]
    return DubbingProject(project_id="p1", source_media="in.mp4", segments=segs)


def _output_for(project: DubbingProject, **overrides) -> dict:
    segs = []
    for s in project.segments:
        segs.append(
            {
                "id": s.id,
                "start_ms": s.start_ms,
                "end_ms": s.end_ms,
                "speaker": s.speaker_id,
                "target": f"سلام {s.id}",
                "duration_target_ms": 2600,
                "pronunciation": [],
                "flags": [],
                **overrides.get(s.id, {}),
            }
        )
    return {"segments": segs, "global_quality": "good", "flags": []}


class FakePrimary:
    requests_made = 0

    def __init__(self, output=None):
        self.output = output
        self.calls: list[dict] = []

    async def translate_payload(self, payload):
        self.calls.append(payload)
        self.requests_made += 1
        return self.output


class FakeRepair:
    requests_made = 0

    def __init__(self, fixed):
        self.fixed = fixed
        self.calls: list[dict] = []

    async def repair_payload(self, payload):
        self.calls.append(payload)
        self.requests_made += 1
        return self.fixed


def test_payload_preserves_ids_and_timestamps():
    p = _project(2)
    payload = build_translation_payload(p.segments)
    assert payload["task"] == "create_dubbing_script"
    assert payload["rules"]["preserve_segment_ids"] is True
    assert payload["rules"]["preserve_timestamps"] is True
    assert [s["id"] for s in payload["segments"]] == ["S0001", "S0002"]
    assert payload["segments"][0]["start_ms"] == 0
    assert payload["segments"][0]["duration_ms"] == 2750


def test_validate_rejects_mutated_timeline():
    p = _project(2)
    out = _output_for(p)
    out["segments"][0]["end_ms"] = 99999
    with pytest.raises(ValueError, match="immutable|modified"):
        validate_translation_output(p.segments, out)


def test_validate_rejects_empty_target_and_count_mismatch():
    p = _project(2)
    out = _output_for(p)
    out["segments"][0]["target"] = "   "
    with pytest.raises(ValueError, match="empty target"):
        validate_translation_output(p.segments, out)
    with pytest.raises(ValueError, match="count/id mismatch"):
        validate_translation_output(p.segments, {"segments": out["segments"][:1]})


def test_repair_ids_only_medium_plus():
    out = {
        "segments": [
            {"id": "S0001", "target": "x", "flags": [{"severity": "low"}]},
            {"id": "S0002", "target": "x", "flags": [{"severity": "high"}]},
        ],
        "flags": [{"segment_id": "S0001", "severity": "critical"}],
    }
    assert sorted(collect_repair_ids(out)) == ["S0001", "S0002"]


async def test_service_single_request_no_repair():
    p = _project(3)
    primary = FakePrimary(_output_for(p))
    svc = TranslationService(primary)
    await svc.translate_project(p)
    assert len(primary.calls) == 1  # whole script, one request
    assert svc.primary_requests == 1 and svc.repair_requests == 0
    assert all(s.target_text and s.status == SegmentStatus.TRANSLATED for s in p.segments)


async def test_service_single_repair_batch():
    p = _project(2)
    out = _output_for(p)
    out["segments"][1]["flags"] = [{"type": "proper_noun", "severity": "high"}]
    out["flags"] = [{"segment_id": "S0002", "type": "proper_noun", "severity": "high"}]
    primary = FakePrimary(out)
    fixed = {"segments": [{**out["segments"][1], "target": "fixed", "flags": []}]}
    repair = FakeRepair(fixed)
    svc = TranslationService(primary, repair)
    await svc.translate_project(p)
    assert len(primary.calls) == 1
    assert len(repair.calls) == 1  # one batch for all flagged
    assert p.segments[1].target_text == "fixed"


async def test_service_low_flags_no_repair():
    p = _project(2)
    out = _output_for(p)
    out["segments"][0]["flags"] = [{"type": "note", "severity": "low"}]
    primary = FakePrimary(out)
    repair = FakeRepair({"segments": []})
    svc = TranslationService(primary, repair)
    await svc.translate_project(p)
    assert len(repair.calls) == 0


def test_cache_key_deterministic():
    k1 = translation_cache_key(["a", "b"], source_language="en", target_language="fa")
    k2 = translation_cache_key(["a", "b"], source_language="en", target_language="fa")
    k3 = translation_cache_key(["a", "CHANGED"], source_language="en", target_language="fa")
    assert k1 == k2 and k1 != k3


def test_split_overlap():
    p = _project(10)
    batches = split_for_translation(p.segments, 3)
    assert len(batches) == 3
    # overlap: second batch starts before first ends
    assert batches[1][0].id in {s.id for s in batches[0]}


def test_repair_payload_shape():
    payload = build_repair_payload([{"id": "S0002", "source": "hi", "target": "x"}])
    assert payload["task"] == "repair_dubbing_segments"
    assert payload["segments"][0]["id"] == "S0002"


def test_apply_translation_sets_status():
    p = _project(1)
    apply_translation(p, [{"id": "S0001", "target": "سلام"}])
    assert p.segments[0].target_text == "سلام"
    assert p.segments[0].status == SegmentStatus.TRANSLATED
