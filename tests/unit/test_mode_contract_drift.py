"""Contract-drift checks between PipelineMode, config, CLI, StudioRequest, and UI."""

from __future__ import annotations

from pathlib import Path

from app.cli import build_parser
from app.config import VALID_PIPELINE_MODES
from app.domain.enums import PIPELINE_MODE_VALUES
from app.orchestration.rerun import VALID_PIPELINE_MODES as RERUN_PIPELINE_MODES
from app.studio.application import StudioJobRequest


def test_pipeline_mode_enum_consistent_across_layers() -> None:
    expected = ("regular", "live_segmented", "live_translate")
    assert PIPELINE_MODE_VALUES == expected
    assert VALID_PIPELINE_MODES == expected
    assert RERUN_PIPELINE_MODES == expected

    req = StudioJobRequest(input_path="a.mp4")
    assert req.pipeline_mode == "regular"
    assert hasattr(req, "gemini_model")


def test_cli_exposes_pipeline_mode_and_gemini_model() -> None:
    parser = build_parser()
    args = parser.parse_args(["--input", "a.mp4", "--output", "b.mp4", "--pipeline-mode", "live_translate"])
    assert args.pipeline_mode == "live_translate"
    assert args.gemini_model is None


def test_studio_html_matches_pipeline_modes_without_unlimited_label() -> None:
    html_path = Path(__file__).resolve().parents[2] / "app" / "studio" / "static" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    assert 'id="pipeline-mode-select"' in html
    assert 'id="live-translate-notice"' in html
    for mode in PIPELINE_MODE_VALUES:
        assert f'value="{mode}"' in html
    # Must never promise "Unlimited" in the pipeline mode selector block.
    start = html.index('id="pipeline-mode-select"')
    block = html[start : start + 1200]
    assert "unlimited" not in block.lower()
