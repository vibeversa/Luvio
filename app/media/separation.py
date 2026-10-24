"""Vocal separation and background audio isolation for dubbing.

Provides:
- Pluggable VocalSeparator protocol.
- DemucsVocalSeparator: Uses Demucs neural separation (htdemucs --two-stems=vocals)
  to extract pure background audio (no_vocals.wav) with zero original speaker voice.
- PassThroughVocalSeparator: Fast zero-dependency fallback for standard ducking.
"""

from __future__ import annotations

import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.util.process_manager import SubprocessManager

logger = logging.getLogger("app.media.separation")


@dataclass(frozen=True)
class SeparationResult:
    vocals_path: Path | None
    background_path: Path | None
    success: bool
    method: str


class VocalSeparator(Protocol):
    def is_available(self) -> bool: ...

    def separate(self, audio_path: Path, out_dir: Path) -> SeparationResult: ...


class DemucsVocalSeparator:
    """Isolates background accompaniment from vocals using Demucs."""

    def __init__(self, model_name: str = "htdemucs") -> None:
        self.model_name = model_name

    def is_available(self) -> bool:
        """Check if Demucs is installed in python or as CLI."""
        import importlib.util

        if importlib.util.find_spec("demucs") is not None:
            return True
        return shutil.which("demucs") is not None

    def separate(self, audio_path: Path, out_dir: Path) -> SeparationResult:
        if not audio_path.exists():
            return SeparationResult(None, None, False, "missing_input")

        out_dir.mkdir(parents=True, exist_ok=True)
        cached_bg = out_dir / "no_vocals.wav"
        if cached_bg.exists():
            logger.info("Using cached separated background: %s", cached_bg)
            return SeparationResult(
                vocals_path=out_dir / "vocals.wav" if (out_dir / "vocals.wav").exists() else None,
                background_path=cached_bg,
                success=True,
                method="demucs_cached",
            )

        if not self.is_available():
            logger.info("Demucs is not installed; vocal separation skipped")
            return SeparationResult(None, None, False, "unavailable")

        logger.info("Running Demucs vocal separation on %s...", audio_path.name)
        cmd = [
            sys.executable,
            "-m",
            "demucs",
            "--two-stems=vocals",
            "-n",
            self.model_name,
            "-o",
            str(out_dir / "demucs_out"),
            str(audio_path),
        ]

        try:
            res = SubprocessManager.run_tracked(cmd)
            if res.returncode != 0:
                logger.warning("Demucs process exited with code %d: %s", res.returncode, res.stderr[:500])
                return SeparationResult(None, None, False, "error")

            # Look for produced stems: demucs_out/<model>/<stem_name>/no_vocals.wav
            stem_name = audio_path.stem
            candidate_bg = out_dir / "demucs_out" / self.model_name / stem_name / "no_vocals.wav"
            candidate_voc = out_dir / "demucs_out" / self.model_name / stem_name / "vocals.wav"

            if candidate_bg.exists():
                shutil.copyfile(candidate_bg, cached_bg)
                voc_final = None
                if candidate_voc.exists():
                    voc_final = out_dir / "vocals.wav"
                    shutil.copyfile(candidate_voc, voc_final)
                logger.info("Demucs vocal separation succeeded -> %s", cached_bg)
                return SeparationResult(voc_final, cached_bg, True, "demucs")

            logger.warning("Demucs output missing expected files at %s", candidate_bg)
            return SeparationResult(None, None, False, "not_found")
        except Exception as exc:
            logger.warning("Demucs execution failed: %s", exc)
            return SeparationResult(None, None, False, "exception")


class PassThroughVocalSeparator:
    """Pass-through separator that relies on envelope ducking without neural separation."""

    def is_available(self) -> bool:
        return True

    def separate(self, audio_path: Path, out_dir: Path) -> SeparationResult:
        return SeparationResult(None, None, False, "passthrough")


def get_vocal_separator(strategy: str = "auto") -> VocalSeparator:
    """Factory for vocal separator."""
    strat = (strategy or "auto").strip().lower()
    if strat in ("auto", "demucs"):
        demucs_sep = DemucsVocalSeparator()
        if strat == "demucs" or demucs_sep.is_available():
            return demucs_sep
    return PassThroughVocalSeparator()
