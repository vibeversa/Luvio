import pytest
from app.timing import plan_all, plan_segment


class TestTiming:
    def test_exact_fit(self):
        p = plan_segment("a", 0.0, 2.0, 2.0)
        assert p.stretch_ratio == pytest.approx(2.0 / 2.0)
        assert p.needs_regeneration is False
        assert p.placed_start == 0.0

    def test_short_tts_pads_without_stretch(self):
        p = plan_segment("a", 0.0, 4.0, 1.0)
        assert p.stretch_ratio == 1.0
        assert p.needs_regeneration is False
        assert "padded" in (p.warning or "")

    def test_long_tts_degraded_but_fitted(self):
        p = plan_segment("a", 0.0, 2.0, 5.0)  # 2.5x
        assert p.needs_regeneration is True
        assert p.stretch_ratio == pytest.approx(2.0)

    def test_impossible_flags_regeneration(self):
        p = plan_segment("a", 0.0, 1.0, 10.0)  # 10x
        assert p.needs_regeneration is True
        assert "regeneration" in (p.warning or "")

    def test_missing_audio_flags_regeneration(self):
        p = plan_segment("a", 0.0, 1.0, 0.0)
        assert p.needs_regeneration is True

    def test_empty_window_rejected(self):
        with pytest.raises(ValueError):
            plan_segment("a", 1.0, 1.0, 1.0)

    def test_plan_all_preserves_local_starts(self):
        plans = plan_all([("a", 0.0, 2.0, 2.0), ("b", 5.0, 7.0, 1.0)])
        assert [p.placed_start for p in plans] == [0.0, 5.0]
