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
from app.providers.retry import execute_with_retry
from app.translation.providers.gemini_flash import extract_json, response_text

logger = logging.getLogger("app.translation.gemini_flash_lite")

MODEL_ID = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
]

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

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_json_schema=REPAIR_SCHEMA,
            temperature=0.2,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        def _execute(model: str, api_key: str) -> dict[str, Any]:
            client = genai.Client(api_key=api_key)
            response = client.models.generate_content(
                model=model,
                contents=[json.dumps(payload, ensure_ascii=False)],
                config=config,
            )
            text = response_text(response)
            if not text.strip():
                raise GeminiError(f"Repair returned empty response from {model}")
            return extract_json(text)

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
