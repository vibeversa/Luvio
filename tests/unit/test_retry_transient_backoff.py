"""Unit tests for RetryLoop transient retry backoff, jitter, and authentication key invalidation."""

from __future__ import annotations

import pytest

from app.errors import AuthenticationError, GeminiError
from app.keys import ApiKeyPool
from app.providers.retry import (
    DEFAULT_BACKOFF_FACTOR,
    DEFAULT_INITIAL_DELAY,
    DEFAULT_JITTER_RATIO,
    DEFAULT_MAX_DELAY,
    DEFAULT_MAX_RETRIES_PER_PAIR,
    DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES,
    RetryLoop,
    execute_with_retry_async,
)


class SyntheticSDKError(Exception):
    """Synthetic exception shaped like google.genai.errors.APIError."""

    def __init__(
        self,
        code: int | None = None,
        status: str | None = None,
        message: str = "",
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.details = details


def test_production_default_constants():
    """Assert production default constants so they cannot silently change."""
    assert DEFAULT_MAX_RETRIES_PER_PAIR == 2
    assert DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES == 5
    assert DEFAULT_INITIAL_DELAY == 1.0
    assert DEFAULT_BACKOFF_FACTOR == 2.0
    assert DEFAULT_MAX_DELAY == 30.0
    assert DEFAULT_JITTER_RATIO == 0.5


def test_transient_retry_count_per_pair():
    """Retry at most 2 times per (model, key) pair on transient errors, then succeed."""
    pool = ApiKeyPool(["key-1"])
    calls = []
    sleeps = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if len(calls) < 3:
            raise SyntheticSDKError(code=503, status="UNAVAILABLE", message="Service Unavailable")
        return "success"

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        operation_label="translation",
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=1.0,
        jitter=0.0,
        sleep_fn=fake_sleep,
    )
    result = loop.run(fake_call)

    assert result == "success"
    # Initial attempt + 2 retries = 3 calls
    assert calls == [("model-a", "key-1"), ("model-a", "key-1"), ("model-a", "key-1")]
    assert len(sleeps) == 2


def test_fall_through_to_next_model_after_pair_retries_exhausted():
    """When per-pair retries are exhausted (2 retries done), fall through to next model."""
    pool = ApiKeyPool(["key-1"])
    calls = []
    sleeps = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if model == "model-a":
            raise SyntheticSDKError(code=503, status="UNAVAILABLE", message="Overloaded")
        return "fallback-success"

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=["model-b"],
        operation_label="TTS",
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=1.0,
        jitter=0.0,
        sleep_fn=lambda s: sleeps.append(s),
    )
    result = loop.run(fake_call)

    assert result == "fallback-success"
    # model-a tried 3 times (1 initial + 2 retries), then gave up and tried model-b once
    assert calls == [
        ("model-a", "key-1"),
        ("model-a", "key-1"),
        ("model-a", "key-1"),
        ("model-b", "key-1"),
    ]
    assert len(sleeps) == 2


def test_total_cap_of_5_across_models_and_zero_retries_once_reached():
    """At most 5 transient retries total across all models; subsequent models get 0 retries."""
    pool = ApiKeyPool(["key-1"])
    calls = []
    sleeps = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        raise SyntheticSDKError(code=500, status="INTERNAL", message="Internal error")

    loop = RetryLoop(
        key_pool=pool,
        model="model-1",
        fallback_models=["model-2", "model-3", "model-4"],
        operation_label="translation",
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=0.1,
        jitter=0.0,
        sleep_fn=lambda s: sleeps.append(s),
    )

    with pytest.raises(GeminiError, match="All translation models failed"):
        loop.run(fake_call)

    # model-1: attempt 1 + 2 retries = 3 calls (2 retries used, total 2)
    # model-2: attempt 1 + 2 retries = 3 calls (2 retries used, total 4)
    # model-3: attempt 1 + 1 retry = 2 calls (1 retry used, total 5 cap reached)
    # model-4: attempt 1 + 0 retries = 1 call (total cap 5 reached, zero further retries)
    assert calls == [
        ("model-1", "key-1"),
        ("model-1", "key-1"),
        ("model-1", "key-1"),
        ("model-2", "key-1"),
        ("model-2", "key-1"),
        ("model-2", "key-1"),
        ("model-3", "key-1"),
        ("model-3", "key-1"),
        ("model-4", "key-1"),
    ]
    assert len(sleeps) == 5


def test_backoff_delays_exponential_capped_and_jitter_bounds():
    """Verify exponential backoff, max delay clamping, and jitter bounds."""
    pool = ApiKeyPool(["key-1"])

    # 1. Deterministic backoff without jitter
    delays_no_jitter = []
    loop_no_jitter = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=1.0,
        backoff_factor=2.0,
        max_delay=30.0,
        jitter=0.0,
        sleep_fn=lambda s: delays_no_jitter.append(s),
    )
    calls = []

    def fail_twice(m, k):
        calls.append(m)
        if len(calls) < 3:
            raise SyntheticSDKError(code=503, status="UNAVAILABLE")
        return "ok"

    loop_no_jitter.run(fail_twice)
    assert delays_no_jitter == [1.0, 2.0]

    # 2. Capped delay
    delays_capped = []
    loop_capped = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=20.0,
        backoff_factor=2.0,
        max_delay=30.0,
        jitter=0.0,
        sleep_fn=lambda s: delays_capped.append(s),
    )
    calls.clear()
    loop_capped.run(fail_twice)
    # Retry 1: 20.0, Retry 2: min(30.0, 40.0) = 30.0
    assert delays_capped == [20.0, 30.0]

    # 3. Jitter bounds (up to 50%)
    for _ in range(10):
        loop_jitter = RetryLoop(
            key_pool=pool,
            model="model-a",
            initial_delay=1.0,
            backoff_factor=2.0,
            max_delay=30.0,
            jitter=0.5,
        )
        jittered_1 = loop_jitter._calculate_backoff(1)
        assert 1.0 <= jittered_1 <= 1.5
        jittered_2 = loop_jitter._calculate_backoff(2)
        assert 2.0 <= jittered_2 <= 3.0


def test_counter_reset_between_calls():
    """Verify total_transient_retries resets at the start of each run() invocation."""
    pool = ApiKeyPool(["key-1"])
    sleeps = []

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        max_retries_per_pair=2,
        max_total_transient_retries=3,
        initial_delay=0.1,
        jitter=0.0,
        sleep_fn=lambda s: sleeps.append(s),
    )

    calls = []

    def fail_once(m, k):
        calls.append(m)
        if len(calls) == 1:
            raise SyntheticSDKError(code=503, status="UNAVAILABLE")
        return "success"

    # First call uses 1 retry
    res1 = loop.run(fail_once)
    assert res1 == "success"
    assert len(calls) == 2
    assert loop.total_transient_retries == 1

    # Second call resets counter to 0, does not inherit previous retries
    calls.clear()
    res2 = loop.run(fail_once)
    assert res2 == "success"
    assert len(calls) == 2
    assert loop.total_transient_retries == 1


def test_429_never_retried_as_transient():
    """429 RESOURCE_EXHAUSTED rotates API keys immediately without transient retry or sleep."""
    pool = ApiKeyPool(["key-1", "key-2"])
    calls = []
    sleeps = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if key == "key-1":
            raise SyntheticSDKError(code=429, status="RESOURCE_EXHAUSTED", message="Quota exceeded")
        return "key-2-success"

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        operation_label="translation",
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=1.0,
        jitter=0.0,
        sleep_fn=lambda s: sleeps.append(s),
    )
    result = loop.run(fake_call)

    assert result == "key-2-success"
    assert calls == [("model-a", "key-1"), ("model-a", "key-2")]
    # No transient sleeps should have occurred on 429
    assert len(sleeps) == 0


def test_invalid_key_eviction_then_continue_next_key():
    """400 with API_KEY_INVALID evicts the key from pool and continues with remaining keys."""
    pool = ApiKeyPool(["key-bad", "key-good"])
    calls = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if key == "key-bad":
            raise SyntheticSDKError(
                code=400,
                status="INVALID_ARGUMENT",
                message="API key not valid. Please pass a valid API key.",
                details={"error": {"details": [{"reason": "API_KEY_INVALID"}]}},
            )
        return "recovered-key-good"

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        operation_label="translation",
    )
    result = loop.run(fake_call)

    assert result == "recovered-key-good"
    assert calls == [("model-a", "key-bad"), ("model-a", "key-good")]
    assert "key-bad" not in pool.keys
    assert pool.keys == ("key-good",)
    assert pool.current_key == "key-good"


def test_empty_pool_raises_authentication_error():
    """When all keys in pool are evicted as invalid, raise AuthenticationError with clear text."""
    pool = ApiKeyPool(["key-1"])

    def fake_call(model: str, key: str) -> str:
        raise SyntheticSDKError(code=401, status="UNAUTHENTICATED", message="Invalid auth credentials")

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=["model-b"],
        operation_label="translation",
    )

    with pytest.raises(AuthenticationError, match="All API keys in the pool were rejected as invalid"):
        loop.run(fake_call)

    assert pool.has_keys() is False


def test_false_positive_messages_no_retry_or_eviction():
    """Messages containing '503' or '401' as text without structured codes do not retry or evict."""
    pool = ApiKeyPool(["key-1"])
    calls = []
    sleeps = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if model == "model-a":
            raise Exception("Processing segment 503 failed due to invalid token 401 in text")
        return "model-b-ok"

    loop = RetryLoop(
        key_pool=pool,
        model="model-a",
        fallback_models=["model-b"],
        operation_label="transcription",
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        sleep_fn=lambda s: sleeps.append(s),
    )
    result = loop.run(fake_call)

    assert result == "model-b-ok"
    # No retry on model-a: failed immediately and fell through to model-b
    assert calls == [("model-a", "key-1"), ("model-b", "key-1")]
    assert len(sleeps) == 0
    # Key was NOT evicted
    assert pool.keys == ("key-1",)


@pytest.mark.asyncio
async def test_async_transient_retry_and_backoff():
    """Async loop performs transient retries with exponential backoff."""
    pool = ApiKeyPool(["key-1"])
    calls = []
    async_sleeps = []

    async def fake_async_sleep(seconds: float) -> None:
        async_sleeps.append(seconds)

    async def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if len(calls) < 3:
            raise SyntheticSDKError(code=504, status="DEADLINE_EXCEEDED", message="Gateway Timeout")
        return "async-recovered"

    result = await execute_with_retry_async(
        key_pool=pool,
        model="model-primary",
        fallback_models=[],
        operation_label="Live TTS",
        fn=fake_call,
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=1.0,
        jitter=0.0,
        sleep_async_fn=fake_async_sleep,
    )

    assert result == "async-recovered"
    assert calls == [
        ("model-primary", "key-1"),
        ("model-primary", "key-1"),
        ("model-primary", "key-1"),
    ]
    assert async_sleeps == [1.0, 2.0]


@pytest.mark.asyncio
async def test_async_invalid_key_eviction_and_empty_pool():
    """Async loop evicts invalid keys and raises AuthenticationError on empty pool."""
    pool = ApiKeyPool(["key-bad"])

    async def fake_call(model: str, key: str) -> str:
        raise SyntheticSDKError(
            code=403,
            status="PERMISSION_DENIED",
            message="Your API key was reported as leaked and has been blocked.",
        )

    with pytest.raises(AuthenticationError, match="All API keys in the pool were rejected as invalid"):
        await execute_with_retry_async(
            key_pool=pool,
            model="model-primary",
            fallback_models=[],
            operation_label="TTS",
            fn=fake_call,
        )

    assert pool.has_keys() is False


@pytest.mark.asyncio
async def test_async_total_cap_and_fallback():
    """Async loop respects total cap of 5 transient retries across models."""
    pool = ApiKeyPool(["key-1"])
    calls = []
    async_sleeps = []

    async def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        raise SyntheticSDKError(code=502, status="UNAVAILABLE", message="Bad Gateway")

    async def fake_async_sleep(s: float) -> None:
        async_sleeps.append(s)

    loop = RetryLoop(
        key_pool=pool,
        model="m-1",
        fallback_models=["m-2", "m-3", "m-4"],
        operation_label="TTS",
        max_retries_per_pair=2,
        max_total_transient_retries=5,
        initial_delay=0.1,
        jitter=0.0,
        sleep_async_fn=fake_async_sleep,
    )

    with pytest.raises(GeminiError, match="All TTS models failed"):
        await loop.run_async(fake_call)

    assert len(async_sleeps) == 5
    assert len(calls) == 9  # 3 on m-1, 3 on m-2, 2 on m-3, 1 on m-4
