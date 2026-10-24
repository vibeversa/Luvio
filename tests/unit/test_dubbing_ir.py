import json

import pytest

from app.dubbing import DubbingProject, DubbingSegment, load_segments_json


def _seg(sid="s1", s=0.0, e=2.0, **kw):
    return DubbingSegment(id=sid, source_start=s, source_end=e, source_text="hi", **kw)


class TestDubbingIR:
    def test_valid_segment(self):
        s = _seg()
        assert s.source_duration == 2.0

    def test_rejects_empty_window(self):
        with pytest.raises(ValueError):
            _seg(s=2.0, e=2.0)

    def test_rejects_overlap(self):
        with pytest.raises(ValueError):
            DubbingProject(
                project_id="p",
                source_media="m",
                segments=[_seg("a", 0.0, 2.0), _seg("b", 1.5, 3.0)],
            )

    def test_json_roundtrip(self, tmp_path):
        p = DubbingProject(
            project_id="p1",
            source_media="in.mp4",
            segments=[
                _seg("a", 0.0, 1.0, translated_text="t", speaker_id="spk1"),
                _seg("b", 1.0, 2.5),
            ],
        )
        data = p.to_dict()
        p2 = DubbingProject.from_dict(data)
        assert p2.segments[0].speaker_id == "spk1"
        assert p2.total_source_duration() == 2.5

    def test_load_segments_list_and_dict(self, tmp_path):
        f = tmp_path / "segs.json"
        f.write_text(json.dumps([{"id": "a", "source_start": 0, "source_end": 1}]), encoding="utf-8")
        assert load_segments_json(f)[0].id == "a"
        f.write_text(json.dumps({"segments": [{"id": "b", "source_start": 0, "source_end": 1}]}), encoding="utf-8")
        assert load_segments_json(f)[0].id == "b"
