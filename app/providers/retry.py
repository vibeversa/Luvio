"""Shared model fallback and API key retry loop for Gemini providers."""

from __future__ import annotations

import logging
import threading
from typing import Any, Awaitable, Callable, Sequence, TypeVar

from app.errors import GeminiError, is_429_or_quota_error
from app.keys import ApiKeyPool

logger = logging.getLogger("app.providers.retry")

T = TypeVar("T")


def _format_labels(operation_label: str) -> tuple[str, str]:
    """Return (label_title, label_lower) respecting acronyms like TTS."""
    if not operation_label:
        return "", ""
    label_title = operation_label[0].upper() + operation_label[1:]
    if operation_label in ("TTS", "Live TTS") or operation_label.lower() in ("tts", "live tts"):
        label_lower = operation_label
    else:
        label_lower = operation_label.lower()
    return label_title, label_lower


class RetryLoop:
    """Encapsulates candidate model traversal and per-model key rotation."""

    def __init__(
        self,
        key_pool: ApiKeyPool,
        model: str,
        fallback_models: Sequence[str] | None = None,
        exhausted_models: set[str] | None = None,
        operation_label: str = "operation",
        *,
        logger_instance: logging.Logger | None = None,
        state_target: Any | None = None,
        state_lock: threading.Lock | None = None,
        on_success: Callable[[str, str], None] | None = None,
    ) -> None:
        self.key_pool = key_pool
        self.model = model
        self.fallback_models = list(fallback_models) if fallback_models is not None else []
        self.exhausted_models = exhausted_models if exhausted_models is not None else set()
        self.operation_label = operation_label
        self.logger = logger_instance or logger
        self.state_target = state_target
        self.state_lock = state_lock or (
            getattr(state_target, "_state_lock", None) if state_target is not None else None
        )
        self.on_success = on_success

        self.label_title, self.label_lower = _format_labels(operation_label)
        self.errors: list[tuple[str, str]] = []
        self.last_exc: Exception | None = None

    def _prepare_candidates(self) -> list[str]:
        all_models = [self.model] + [m for m in self.fallback_models if m != self.model]
        if self.state_lock:
            with self.state_lock:
                candidates = [m for m in all_models if m not in self.exhausted_models]
                exhausted_copy = sorted(self.exhausted_models)
        else:
            candidates = [m for m in all_models if m not in self.exhausted_models]
            exhausted_copy = sorted(self.exhausted_models)

        if not candidates:
            raise GeminiError(
                f"All {self.label_lower} models have exhausted quota for this session: "
                f"{', '.join(exhausted_copy)}"
            )
        return candidates

    def _apply_state_update(self, candidate_model: str) -> None:
        if self.state_target is None:
            return
        if hasattr(self.state_target, "model_used"):
            self.state_target.model_used = candidate_model
        if hasattr(self.state_target, "model"):
            if candidate_model != self.state_target.model:
                self.logger.info(
                    "Successfully used alternative model %s for %s",
                    candidate_model,
                    self.label_lower,
                )
                self.state_target.model = candidate_model
        if hasattr(self.state_target, "requests_made"):
            self.state_target.requests_made += 1

    def _handle_success(self, candidate_model: str, key: str, result: T) -> T:
        self.key_pool.set_current_key(key)
        if self.state_target is not None:
            if self.state_lock:
                with self.state_lock:
                    self._apply_state_update(candidate_model)
            else:
                self._apply_state_update(candidate_model)
        elif candidate_model != self.model:
            self.logger.info(
                "Successfully used alternative model %s for %s",
                candidate_model,
                self.label_lower,
            )
        if self.on_success is not None:
            self.on_success(candidate_model, key)
        return result

    def _handle_error(
        self,
        candidate_model: str,
        key: str,
        key_idx: int,
        keys_to_try: Sequence[str],
        exc: Exception,
    ) -> bool:
        """Process an error during an attempt.

        Returns True to continue with the next key on the same model, or False
        to break to the next model.
        """
        self.last_exc = exc
        masked_key = self.key_pool.mask_key(key)
        self.errors.append((f"{candidate_model}[{masked_key}]", str(exc)))

        if is_429_or_quota_error(exc):
            if key_idx < len(keys_to_try) - 1:
                next_key = keys_to_try[key_idx + 1]
                self.key_pool.set_current_key(next_key)
                self.logger.warning(
                    "%s with model %s and API key %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded. Switching to next API key (%s)...",
                    self.label_title,
                    candidate_model,
                    masked_key,
                    self.key_pool.mask_key(next_key),
                )
                return True
            else:
                if self.state_lock:
                    with self.state_lock:
                        self.exhausted_models.add(candidate_model)
                else:
                    self.exhausted_models.add(candidate_model)
                self.logger.warning(
                    "%s with model %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded on all %d API key(s). Marking model exhausted for session. Trying alternative model...",
                    self.label_title,
                    candidate_model,
                    len(keys_to_try),
                )
                return False
        else:
            self.logger.warning(
                "%s with model %s failed: %s. Trying alternative model...",
                self.label_title,
                candidate_model,
                exc,
            )
            return False

    def _raise_exhausted_or_failed(self) -> None:
        error_details = "; ".join(f"{m}: {err}" for m, err in self.errors)
        raise GeminiError(
            f"All {self.label_lower} models failed: {error_details}"
        ) from self.last_exc

    def run(self, fn: Callable[[str, str], T]) -> T:
        """Run synchronous callback with retry and model fallback."""
        candidates = self._prepare_candidates()
        for candidate_model in candidates:
            keys_to_try = self.key_pool.keys_starting_from_current()
            for key_idx, key in enumerate(keys_to_try):
                try:
                    result = fn(candidate_model, key)
                    return self._handle_success(candidate_model, key, result)
                except Exception as e:
                    if self._handle_error(candidate_model, key, key_idx, keys_to_try, e):
                        continue
                    break
        self._raise_exhausted_or_failed()

    async def run_async(self, fn: Callable[[str, str], Awaitable[T]]) -> T:
        """Run asynchronous callback with retry and model fallback."""
        candidates = self._prepare_candidates()
        for candidate_model in candidates:
            keys_to_try = self.key_pool.keys_starting_from_current()
            for key_idx, key in enumerate(keys_to_try):
                try:
                    result = await fn(candidate_model, key)
                    return self._handle_success(candidate_model, key, result)
                except Exception as e:
                    if self._handle_error(candidate_model, key, key_idx, keys_to_try, e):
                        continue
                    break
        self._raise_exhausted_or_failed()


def execute_with_retry(
    key_pool: ApiKeyPool,
    model: str,
    fallback_models: Sequence[str] | None = None,
    exhausted_models: set[str] | None = None,
    operation_label: str = "operation",
    fn: Callable[[str, str], T] | None = None,
    *,
    logger: logging.Logger | None = None,
    state_target: Any | None = None,
    state_lock: threading.Lock | None = None,
    on_success: Callable[[str, str], None] | None = None,
) -> T:
    """Execute a synchronous API call with key rotation and candidate model fallback."""
    if fn is None:
        raise ValueError("fn callback must be provided")
    loop = RetryLoop(
        key_pool=key_pool,
        model=model,
        fallback_models=fallback_models,
        exhausted_models=exhausted_models,
        operation_label=operation_label,
        logger_instance=logger,
        state_target=state_target,
        state_lock=state_lock,
        on_success=on_success,
    )
    return loop.run(fn)


async def execute_with_retry_async(
    key_pool: ApiKeyPool,
    model: str,
    fallback_models: Sequence[str] | None = None,
    exhausted_models: set[str] | None = None,
    operation_label: str = "operation",
    fn: Callable[[str, str], Awaitable[T]] | None = None,
    *,
    logger: logging.Logger | None = None,
    state_target: Any | None = None,
    state_lock: threading.Lock | None = None,
    on_success: Callable[[str, str], None] | None = None,
) -> T:
    """Execute an asynchronous API call with key rotation and candidate model fallback."""
    if fn is None:
        raise ValueError("fn callback must be provided")
    loop = RetryLoop(
        key_pool=key_pool,
        model=model,
        fallback_models=fallback_models,
        exhausted_models=exhausted_models,
        operation_label=operation_label,
        logger_instance=logger,
        state_target=state_target,
        state_lock=state_lock,
        on_success=on_success,
    )
    return await loop.run_async(fn)
