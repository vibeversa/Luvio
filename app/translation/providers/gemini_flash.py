"""Gemini 3.8 Flash whole-script translator (PLAN Stage 4).

Single request for the entire dubbing script. Never per-segment.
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
    DEFAULT_TRANSLATION_FALLBACKS,
    DEFAULT_TRANSLATION_MODEL,
    supports_capability,
)
from app.providers.retry import execute_with_retry
from app.translation.prompts import SYSTEM_INSTRUCTIONS, TRANSLATION_RESPONSE_SCHEMA

logger = logging.getLogger("app.translation.gemini_flash")

MODEL_ID = DEFAULT_TRANSLATION_MODEL
DEFAULT_FALLBACK_MODELS = list(DEFAULT_TRANSLATION_FALLBACKS)


def extract_json(text: str) -> dict[str, Any]:
    """Parse model JSON, tolerating markdown fences."""
    raw = text.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise GeminiError(f"Translation response is not valid JSON: {e}") from e
    if not isinstance(parsed, dict):
        raise GeminiError("Translation response must be a JSON object")
    return parsed


def response_text(response: object) -> str:
    text = getattr(response, "text", "")
    if isinstance(text, str) and text.strip():
        return text
    chunks: list[str] = []
    for cand in getattr(response, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
            t = getattr(part, "text", "")
            if t:
                chunks.append(t)
    return "".join(chunks)


class GeminiFlashTranslator:
    """Raw whole-script translation call. Service owns validation/apply."""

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

        def _build_config(model: str) -> Any:
            cfg_kwargs: dict[str, Any] = {
                "system_instruction": SYSTEM_INSTRUCTIONS,
                "response_mime_type": "application/json",
                "response_json_schema": TRANSLATION_RESPONSE_SCHEMA,
                "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
            }
            if supports_capability(model, "supports_thinking_level"):
                # Gemini Helium rejects thinking_budget (HTTP 400) and ignores
                # custom temperature/top_p; set thinking_level explicitly.
                thinking_cfg_cls = getattr(types, "ThinkingConfig", None)
                if thinking_cfg_cls is not None:
                    try:
                        cfg_kwargs["thinking_config"] = thinking_cfg_cls(thinking_level="MEDIUM")
                    except Exception:
                        pass
            else:
                cfg_kwargs["temperature"] = 0.2
            http_opts_cls = getattr(types, "HttpOptions", None)
            if http_opts_cls is not None:
                try:
                    # Bound hung 503/network stalls so fallback happens in ~60s instead of ~4m.
                    cfg_kwargs["http_options"] = http_opts_cls(timeout=60_000)
                except Exception:
                    pass
            return types.GenerateContentConfig(**cfg_kwargs)

        def _execute(model: str, api_key: str) -> dict[str, Any]:
            client = genai.Client(api_key=api_key)
            response = client.models.generate_content(
                model=model,
                contents=[json.dumps(payload, ensure_ascii=False)],
                config=_build_config(model),
            )
            text = response_text(response)
            if not text.strip():
                raise GeminiError(f"Translation returned empty response from {model}")
            return extract_json(text)

        return execute_with_retry(
            key_pool=self.key_pool,
            model=self.model,
            fallback_models=self.fallback_models,
            exhausted_models=self.exhausted_models,
            operation_label="translation",
            fn=_execute,
            state_target=self,
            logger=logger,
        )

    async def translate_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One API request for the whole payload."""
        return await asyncio.to_thread(self._call, payload)
