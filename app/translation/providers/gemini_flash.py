"""Gemini 3.8 Flash whole-script translator (PLAN Stage 4).

Single request for the entire dubbing script. Never per-segment.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app.errors import GeminiError, is_429_or_quota_error
from app.translation.prompts import SYSTEM_INSTRUCTIONS, TRANSLATION_RESPONSE_SCHEMA

logger = logging.getLogger("app.translation.gemini_flash")

MODEL_ID = "gemini-3.8-flash"
DEFAULT_FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"]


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
        api_key: str,
        model: str = MODEL_ID,
        fallback_models: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            from app.errors import AuthenticationError

            raise AuthenticationError("GOOGLE_API_KEY is required but not set")
        self.api_key = api_key
        self.model = model or MODEL_ID
        self.fallback_models = (
            list(fallback_models)
            if fallback_models is not None
            else list(DEFAULT_FALLBACK_MODELS)
        )
        self.model_used = self.model
        self.requests_made = 0
        self.exhausted_models: set[str] = set()

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTIONS,
            response_mime_type="application/json",
            response_json_schema=TRANSLATION_RESPONSE_SCHEMA,
            temperature=0.2,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        all_models = [self.model] + [m for m in self.fallback_models if m != self.model]
        candidates = [m for m in all_models if m not in self.exhausted_models]
        if not candidates:
            raise GeminiError(
                f"All translation models have exhausted quota for this session: {', '.join(sorted(self.exhausted_models))}"
            )
        errors: list[tuple[str, str]] = []
        last_exc: Exception | None = None

        for candidate_model in candidates:
            try:
                response = client.models.generate_content(
                    model=candidate_model,
                    contents=[json.dumps(payload, ensure_ascii=False)],
                    config=config,
                )
                text = response_text(response)
                if not text.strip():
                    raise GeminiError(f"Translation returned empty response from {candidate_model}")
                result = extract_json(text)
                self.model_used = candidate_model
                if candidate_model != self.model:
                    logger.info("Successfully used alternative model %s for translation", candidate_model)
                    self.model = candidate_model
                self.requests_made += 1
                return result
            except Exception as e:
                last_exc = e
                errors.append((candidate_model, str(e)))
                if is_429_or_quota_error(e):
                    self.exhausted_models.add(candidate_model)
                    logger.warning(
                        "Translation with model %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded. Marking model exhausted for session. Trying alternative...",
                        candidate_model,
                    )
                else:
                    logger.warning(
                        "Translation with model %s failed: %s. Trying alternative...",
                        candidate_model,
                        e,
                    )

        error_details = "; ".join(f"{m}: {err}" for m, err in errors)
        raise GeminiError(f"All translation models failed: {error_details}") from last_exc

    async def translate_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One API request for the whole payload."""
        return await asyncio.to_thread(self._call, payload)
