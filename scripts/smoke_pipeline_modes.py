"""Opt-in live API smoke test script for Pipeline Modes & Model Routing.

Never runs in offline pytest. Without ``--run`` this only prints the ordered
test plan and spends zero API quota.

Usage:
    .venv/bin/python scripts/smoke_pipeline_modes.py           # dry-run plan
    .venv/bin/python scripts/smoke_pipeline_modes.py --run fallbacks
    .venv/bin/python scripts/smoke_pipeline_modes.py --run classifier
    .venv/bin/python scripts/smoke_pipeline_modes.py --run translate
    .venv/bin/python scripts/smoke_pipeline_modes.py --run all
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import load_config  # noqa: E402
from app.content_classifier import CLASSIFIER_MODEL_ID, classify_content_gemini  # noqa: E402
from app.orchestration.model_catalog import (  # noqa: E402
    MAIN_TRANSLATION_CHAIN,
    SMALL_TASK_CHAIN,
    supports_capability,
)
from app.translation.providers.gemini_flash import extract_json, response_text  # noqa: E402


def _print_plan() -> None:
    print("Dry run — no API calls made. Pass --run <suite> to spend real quota.\n")
    print("Ordered live tests:")
    print("  1. translate   — Verify gemini-helium returns valid JSON with thinking_level='MEDIUM'")
    print("  2. fallbacks   — One tiny call per model in MAIN_TRANSLATION_CHAIN & SMALL_TASK_CHAIN")
    print("  3. classifier  — One real call on classify_content_gemini (gemini-3.5-flash-lite)")
    print("  4. all         — Run suites 1-3 sequentially")
    print("\nManual media checks (require a throwaway --job-dir and test clip):")
    print("  - regular mode end-to-end on a 1-2 min clip (verify model_used)")
    print("  - Live TTS recitation: names, numbers, short lines, questions")
    print("  - Live Translate >15 min: chunk endings, pauses, voice mirror, echo_target_language, cancel/resume")


def _run_translate_probe(api_key: str, model: str) -> None:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    payload = {"segments": [{"id": "s1", "source": "Hello world, welcome to Luvio."}]}
    cfg_kwargs: dict = {
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
    }
    if supports_capability(model, "supports_json_schema"):
        cfg_kwargs["response_mime_type"] = "application/json"
    if supports_capability(model, "supports_thinking_level"):
        thinking_cfg = getattr(types, "ThinkingConfig", None)
        if thinking_cfg is not None:
            cfg_kwargs["thinking_config"] = thinking_cfg(thinking_level="MEDIUM")
    else:
        cfg_kwargs["temperature"] = 0.2
    prompt = 'Return ONLY JSON: {"segments": [{"id": "s1", "target": "<Persian translation>"}]}\n' + json.dumps(
        payload, ensure_ascii=False
    )
    resp = client.models.generate_content(
        model=model,
        contents=[prompt],
        config=types.GenerateContentConfig(**cfg_kwargs),
    )
    parsed = extract_json(response_text(resp))
    print(f"  [OK] {model} -> {parsed}")


def _run_fallbacks(api_key: str) -> None:
    seen: set[str] = set()
    for model in (*MAIN_TRANSLATION_CHAIN, *SMALL_TASK_CHAIN):
        if model in seen:
            continue
        seen.add(model)
        try:
            _run_translate_probe(api_key, model)
        except Exception as exc:
            print(f"  [FAIL] {model} -> {type(exc).__name__}: {exc}")


def _run_classifier(api_key: str) -> None:
    ctx = classify_content_gemini(
        "Today we'll configure Python virtual environments and run unit tests with pytest.",
        api_key=api_key,
        gender="male",
        model=CLASSIFIER_MODEL_ID,
    )
    print(f"  [OK] classifier ({CLASSIFIER_MODEL_ID}) -> category={ctx.category}, voice={ctx.recommended_voice}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Opt-in live smoke tests for Luvio pipeline modes.")
    parser.add_argument(
        "--run",
        choices=("translate", "fallbacks", "classifier", "all"),
        default=None,
        help="Suite to execute against the live Gemini API (spends real quota).",
    )
    args = parser.parse_args()
    if not args.run:
        _print_plan()
        return

    cfg = load_config()
    api_key = cfg.google_api_key
    if args.run in ("translate", "all"):
        _run_translate_probe(api_key, MAIN_TRANSLATION_CHAIN[0])
    if args.run in ("fallbacks", "all"):
        _run_fallbacks(api_key)
    if args.run in ("classifier", "all"):
        _run_classifier(api_key)
    asyncio.run(asyncio.sleep(0))


if __name__ == "__main__":
    main()
