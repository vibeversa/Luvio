"""Shared model fallback and API key retry loop for Gemini providers."""

from __future__ import annotations

import asyncio
import enum
import logging
import random
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, NoReturn, TypeVar

from app.errors import (
    AuthenticationError,
    GeminiError,
    is_429_or_quota_error,
    is_invalid_key_error,
    is_transient_error,
)
from app.keys import ApiKeyPool

logger = logging.getLogger("app.providers.retry")

T = TypeVar("T")

DEFAULT_INITIAL_DELAY: float = 1.0
DEFAULT_BACKOFF_FACTOR: float = 2.0
DEFAULT_MAX_DELAY: float = 30.0
DEFAULT_JITTER_RATIO: float = 0.5
DEFAULT_MAX_RETRIES_PER_PAIR: int = 2
DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES: int = 5
DEFAULT_SLEEP_FN: Callable[[float], None] = time.sleep
DEFAULT_SLEEP_ASYNC_FN: Callable[[float], Awaitable[None]] = asyncio.sleep


class _Action(enum.Enum):
    RETRY = "retry"
    NEXT_KEY = "next_key"
    NEXT_MODEL = "next_model"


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
    """Encapsulates candidate model traversal, per-model key rotation, and transient retries."""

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
        max_retries_per_pair: int | None = None,
        max_total_transient_retries: int | None = None,
        initial_delay: float | None = None,
        backoff_factor: float | None = None,
        max_delay: float | None = None,
        jitter: float | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        sleep_async_fn: Callable[[float], Awaitable[None]] | None = None,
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

        self.max_retries_per_pair = (
            max_retries_per_pair if max_retries_per_pair is not None else DEFAULT_MAX_RETRIES_PER_PAIR
        )
        self.max_total_transient_retries = (
            max_total_transient_retries
            if max_total_transient_retries is not None
            else DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES
        )
        self.initial_delay = initial_delay if initial_delay is not None else DEFAULT_INITIAL_DELAY
        self.backoff_factor = backoff_factor if backoff_factor is not None else DEFAULT_BACKOFF_FACTOR
        self.max_delay = max_delay if max_delay is not None else DEFAULT_MAX_DELAY
        self.jitter = jitter if jitter is not None else DEFAULT_JITTER_RATIO
        self.sleep_fn = sleep_fn if sleep_fn is not None else DEFAULT_SLEEP_FN
        self.sleep_async_fn = sleep_async_fn if sleep_async_fn is not None else DEFAULT_SLEEP_ASYNC_FN

        self.label_title, self.label_lower = _format_labels(operation_label)
        self.errors: list[tuple[str, str]] = []
        self.last_exc: Exception | None = None
        self.total_transient_retries: int = 0

    def _calculate_backoff(self, retry_count: int) -> float:
        """Calculate exponential backoff delay with jitter.

        retry_count is 1-indexed (1 for first retry, 2 for second, etc.).
        """
        base_delay = min(
            self.max_delay,
            self.initial_delay * (self.backoff_factor ** (retry_count - 1)),
        )
        if self.jitter > 0:
            delay = base_delay + random.uniform(0, self.jitter * base_delay)
        else:
            delay = base_delay
        return delay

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
                f"All {self.label_lower} models have exhausted quota for this session: {', '.join(exhausted_copy)}"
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

    def _decide_error_action(
        self,
        candidate_model: str,
        key: str,
        key_idx: int,
        keys_to_try: Sequence[str],
        pair_transient_retries: int,
        exc: Exception,
    ) -> tuple[_Action, float]:
        """Classify error and return action directive (_Action) and backoff delay."""
        self.last_exc = exc
        masked_key = self.key_pool.mask_key(key)
        self.errors.append((f"{candidate_model}[{masked_key}]", str(exc)))

        if is_invalid_key_error(exc):
            self.logger.warning(
                "%s with model %s and API key %s failed: invalid/rejected API key: %s. Evicting key from pool.",
                self.label_title,
                candidate_model,
                masked_key,
                exc,
            )
            self.key_pool.invalidate_key(key)
            if not self.key_pool.has_keys():
                raise AuthenticationError("All API keys in the pool were rejected as invalid") from exc
            return _Action.NEXT_KEY, 0.0

        if is_transient_error(exc):
            if (
                self.total_transient_retries < self.max_total_transient_retries
                and pair_transient_retries < self.max_retries_per_pair
            ):
                self.total_transient_retries += 1
                delay = self._calculate_backoff(pair_transient_retries + 1)
                self.logger.warning(
                    "%s with model %s and API key %s encountered transient error: %s. Retrying attempt %d/%d (total %d/%d) in %.2fs...",
                    self.label_title,
                    candidate_model,
                    masked_key,
                    exc,
                    pair_transient_retries + 1,
                    self.max_retries_per_pair,
                    self.total_transient_retries,
                    self.max_total_transient_retries,
                    delay,
                )
                return _Action.RETRY, delay
            else:
                self.logger.warning(
                    "%s with model %s failed: transient retries exhausted (%s). Trying alternative model...",
                    self.label_title,
                    candidate_model,
                    exc,
                )
                return _Action.NEXT_MODEL, 0.0

        if is_429_or_quota_error(exc):
            # Check if there are further keys to try for this model
            remaining_keys = [k for k in keys_to_try[key_idx + 1 :] if k in self.key_pool.keys]
            if remaining_keys:
                next_key = remaining_keys[0]
                self.key_pool.set_current_key(next_key)
                self.logger.warning(
                    "%s with model %s and API key %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded. Switching to next API key (%s)...",
                    self.label_title,
                    candidate_model,
                    masked_key,
                    self.key_pool.mask_key(next_key),
                )
                return _Action.NEXT_KEY, 0.0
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
                return _Action.NEXT_MODEL, 0.0

        self.logger.warning(
            "%s with model %s failed: %s. Trying alternative model...",
            self.label_title,
            candidate_model,
            exc,
        )
        return _Action.NEXT_MODEL, 0.0

    def _raise_exhausted_or_failed(self) -> NoReturn:
        if not self.key_pool.has_keys():
            raise AuthenticationError("All API keys in the pool were rejected as invalid") from self.last_exc
        error_details = "; ".join(f"{m}: {err}" for m, err in self.errors)
        raise GeminiError(f"All {self.label_lower} models failed: {error_details}") from self.last_exc

    def run(self, fn: Callable[[str, str], T]) -> T:
        """Run synchronous callback with retry and model fallback."""
        if not self.key_pool.has_keys():
            raise AuthenticationError("All API keys in the pool were rejected as invalid")

        self.total_transient_retries = 0
        candidates = self._prepare_candidates()
        for candidate_model in candidates:
            if not self.key_pool.has_keys():
                break
            keys_to_try = self.key_pool.keys_starting_from_current()
            for key_idx, key in enumerate(keys_to_try):
                if key not in self.key_pool.keys:
                    continue
                pair_transient_retries = 0
                give_up_model = False
                while True:
                    try:
                        result = fn(candidate_model, key)
                        return self._handle_success(candidate_model, key, result)
                    except Exception as e:
                        action, delay = self._decide_error_action(
                            candidate_model,
                            key,
                            key_idx,
                            keys_to_try,
                            pair_transient_retries,
                            e,
                        )
                        if action == _Action.RETRY:
                            pair_transient_retries += 1
                            self.sleep_fn(delay)
                            continue
                        elif action == _Action.NEXT_KEY:
                            break
                        else:  # _Action.NEXT_MODEL
                            give_up_model = True
                            break
                if give_up_model:
                    break
        self._raise_exhausted_or_failed()

    async def run_async(self, fn: Callable[[str, str], Awaitable[T]]) -> T:
        """Run asynchronous callback with retry and model fallback."""
        if not self.key_pool.has_keys():
            raise AuthenticationError("All API keys in the pool were rejected as invalid")

        self.total_transient_retries = 0
        candidates = self._prepare_candidates()
        for candidate_model in candidates:
            if not self.key_pool.has_keys():
                break
            keys_to_try = self.key_pool.keys_starting_from_current()
            for key_idx, key in enumerate(keys_to_try):
                if key not in self.key_pool.keys:
                    continue
                pair_transient_retries = 0
                give_up_model = False
                while True:
                    try:
                        result = await fn(candidate_model, key)
                        return self._handle_success(candidate_model, key, result)
                    except Exception as e:
                        action, delay = self._decide_error_action(
                            candidate_model,
                            key,
                            key_idx,
                            keys_to_try,
                            pair_transient_retries,
                            e,
                        )
                        if action == _Action.RETRY:
                            pair_transient_retries += 1
                            await self.sleep_async_fn(delay)
                            continue
                        elif action == _Action.NEXT_KEY:
                            break
                        else:  # _Action.NEXT_MODEL
                            give_up_model = True
                            break
                if give_up_model:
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
    max_retries_per_pair: int | None = None,
    max_total_transient_retries: int | None = None,
    initial_delay: float | None = None,
    backoff_factor: float | None = None,
    max_delay: float | None = None,
    jitter: float | None = None,
    sleep_fn: Callable[[float], None] | None = None,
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
        max_retries_per_pair=max_retries_per_pair,
        max_total_transient_retries=max_total_transient_retries,
        initial_delay=initial_delay,
        backoff_factor=backoff_factor,
        max_delay=max_delay,
        jitter=jitter,
        sleep_fn=sleep_fn,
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
    max_retries_per_pair: int | None = None,
    max_total_transient_retries: int | None = None,
    initial_delay: float | None = None,
    backoff_factor: float | None = None,
    max_delay: float | None = None,
    jitter: float | None = None,
    sleep_async_fn: Callable[[float], Awaitable[None]] | None = None,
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
        max_retries_per_pair=max_retries_per_pair,
        max_total_transient_retries=max_total_transient_retries,
        initial_delay=initial_delay,
        backoff_factor=backoff_factor,
        max_delay=max_delay,
        jitter=jitter,
        sleep_async_fn=sleep_async_fn,
    )
    return await loop.run_async(fn)
