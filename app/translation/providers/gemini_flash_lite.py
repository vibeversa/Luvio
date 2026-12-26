"""Gemini 3.5 Flash-Lite repair path only (PLAN section 13).

One repair request for ALL suspicious segments. Never part of the
normal translation path, never per-segment.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any

from app.errors import GeminiError
from app.keys import ApiKeyPool
from app.orchestration.model_catalog import (
    DEFAULT_REPAIR_FALLBACKS,
    DEFAULT_REPAIR_MODEL,
    supports_capability,
)
from app.providers.retry import execute_with_retry
from app.translation.providers.gemini_flash import extract_json, response_text

logger = logging.getLogger("app.translation.gemini_flash_lite")

MODEL_ID = DEFAULT_REPAIR_MODEL
DEFAULT_FALLBACK_MODELS = list(DEFAULT_REPAIR_FALLBACKS)

REPAIR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["segments"],
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "target"],
                "properties": {
                    "id": {"type": "string"},
                    "target": {"type": "string"},
                    "pronunciation": {"type": "array", "items": {"type": "string"}},
                    "flags": {"type": "array", "items": {"type": "string"}},
                },
            },
        }
    },
}


class GeminiFlashLiteRepair:
    """Single-batch repair for flagged segments."""

    def __init__(
        self,
        api_key: str | Sequence[str] | ApiKeyPool,
        model: str = MODEL_ID,
        fallback_models: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.key_pool = ApiKeyPool.ensure(api_key)
        self.model = model or MODEL_ID
        self.fallback_models = list(fallback_models) if fallback_models is not None else list(DEFAULT_FALLBACK_MODELS)
        self.model_used = self.model
        self.requests_made = 0
        self.exhausted_models: set[str] = set()

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        from google import genai
        from google.genai import types

        def _build_prompt_and_config(model: str, *, strict_retry: bool = False) -> tuple[str, Any]:
            use_schema = supports_capability(model, "supports_json_schema")
            base_prompt = json.dumps(payload, ensure_ascii=False)
            if use_schema:
                cfg = types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_json_schema=REPAIR_SCHEMA,
                    temperature=0.2,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                )
                return base_prompt, cfg
            # Capability-gated fallback for models (e.g. Gemma 4) where
            # response_json_schema is not guaranteed (Q3).
            schema_hint = (
                "Return ONLY a valid JSON object matching this schema (no prose, no markdown fences):\n"
                f"{json.dumps(REPAIR_SCHEMA, ensure_ascii=False)}\n\n"
                f"INPUT:\n{base_prompt}"
            )
            if strict_retry:
                schema_hint = (
                    "STRICT RETRY: Previous output was not valid JSON matching the schema. "
                    "Output ONLY raw JSON.\n\n" + schema_hint
                )
            cfg = types.GenerateContentConfig(
                temperature=0.1 if strict_retry else 0.2,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            return schema_hint, cfg

        def _validate_repair_obj(obj: dict[str, Any]) -> dict[str, Any]:
            segs = obj.get("segments")
            if not isinstance(segs, list):
                raise GeminiError("Repair response missing 'segments' list")
            for item in segs:
                if not isinstance(item, dict) or "id" not in item or "target" not in item:
                    raise GeminiError("Repair segment item missing required 'id' or 'target'")
            return obj

        def _execute(model: str, api_key: str) -> dict[str, Any]:
            client = genai.Client(api_key=api_key)
            prompt_text, cfg = _build_prompt_and_config(model, strict_retry=False)
            response = client.models.generate_content(
                model=model,
                contents=[prompt_text],
                config=cfg,
            )
            text = response_text(response)
            if not text.strip():
                raise GeminiError(f"Repair returned empty response from {model}")
            try:
                return _validate_repair_obj(extract_json(text))
            except GeminiError:
                if supports_capability(model, "supports_json_schema"):
                    raise
                retry_prompt, retry_cfg = _build_prompt_and_config(model, strict_retry=True)
                retry_response = client.models.generate_content(
                    model=model,
                    contents=[retry_prompt],
                    config=retry_cfg,
                )
                retry_text = response_text(retry_response)
                if not retry_text.strip():
                    raise GeminiError(f"Repair strict retry returned empty response from {model}")
                return _validate_repair_obj(extract_json(retry_text))

        return execute_with_retry(
            key_pool=self.key_pool,
            model=self.model,
            fallback_models=self.fallback_models,
            exhausted_models=self.exhausted_models,
            operation_label="repair",
            fn=_execute,
            state_target=self,
            logger=logger,
        )

    async def repair_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One API request for all flagged segments."""
        return await asyncio.to_thread(self._call, payload)
