"""Unit tests for shared provider retry and model fallback loop."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from app.errors import GeminiError
from app.keys import ApiKeyPool
from app.providers.retry import execute_with_retry, execute_with_retry_async


class DummyTarget:
    def __init__(self, model: str = "primary-model") -> None:
        self.model = model
        self.model_used = model
        self.requests_made = 0
        self.exhausted_models: set[str] = set()
        self._state_lock = threading.Lock()


def test_execute_with_retry_success_first_attempt():
    pool = ApiKeyPool(["key-1"])
    exhausted: set[str] = set()
    calls = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        return "success"

    result = execute_with_retry(
        key_pool=pool,
        model="model-a",
        fallback_models=["model-b"],
        exhausted_models=exhausted,
        operation_label="translation",
        fn=fake_call,
    )

    assert result == "success"
    assert calls == [("model-a", "key-1")]
    assert len(exhausted) == 0


def test_execute_with_retry_key_rotation_on_429():
    pool = ApiKeyPool(["key-1", "key-2"])
    exhausted: set[str] = set()
    calls = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if key == "key-1":
            raise Exception("429 RESOURCE_EXHAUSTED. Quota exceeded.")
        return "success-key-2"

    result = execute_with_retry(
        key_pool=pool,
        model="model-a",
        fallback_models=["model-b"],
        exhausted_models=exhausted,
        operation_label="translation",
        fn=fake_call,
    )

    assert result == "success-key-2"
    assert calls == [("model-a", "key-1"), ("model-a", "key-2")]
    assert pool.current_key == "key-2"
    assert "model-a" not in exhausted


def test_execute_with_retry_model_fallback_on_all_keys_429():
    pool = ApiKeyPool(["key-1", "key-2"])
    calls = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if model == "model-a":
            raise Exception(f"429 RESOURCE_EXHAUSTED on {key}")
        return "success-model-b"

    target = DummyTarget("model-a")
    result = execute_with_retry(
        key_pool=pool,
        model=target.model,
        fallback_models=["model-b"],
        exhausted_models=target.exhausted_models,
        operation_label="translation",
        fn=fake_call,
        state_target=target,
    )

    assert result == "success-model-b"
    assert ("model-a", "key-1") in calls
    assert ("model-a", "key-2") in calls
    assert ("model-b", "key-2") in calls
    assert "model-a" in target.exhausted_models
    assert target.model == "model-b"
    assert target.model_used == "model-b"
    assert target.requests_made == 1


def test_execute_with_retry_immediate_model_fallback_on_non_429():
    pool = ApiKeyPool(["key-1", "key-2"])
    exhausted: set[str] = set()
    calls = []

    def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if model == "model-a":
            raise Exception("503 UNAVAILABLE")
        return "success-model-b"

    result = execute_with_retry(
        key_pool=pool,
        model="model-a",
        fallback_models=["model-b"],
        exhausted_models=exhausted,
        operation_label="TTS",
        fn=fake_call,
    )

    assert result == "success-model-b"
    # Should NOT have tried key-2 on model-a
    assert calls == [("model-a", "key-1"), ("model-b", "key-1")]
    # Non-429 does NOT mark model exhausted
    assert "model-a" not in exhausted


def test_execute_with_retry_all_models_fail():
    pool = ApiKeyPool(["key-1"])
    exhausted: set[str] = set()

    def fake_call(model: str, key: str) -> str:
        raise Exception(f"500 Internal error on {model}")

    with pytest.raises(GeminiError, match="All translation models failed"):
        execute_with_retry(
            key_pool=pool,
            model="model-a",
            fallback_models=["model-b"],
            exhausted_models=exhausted,
            operation_label="translation",
            fn=fake_call,
        )


def test_execute_with_retry_all_models_already_exhausted():
    pool = ApiKeyPool(["key-1"])
    exhausted = {"model-a", "model-b"}
    mock_fn = MagicMock()

    with pytest.raises(GeminiError, match="have exhausted quota for this session"):
        execute_with_retry(
            key_pool=pool,
            model="model-a",
            fallback_models=["model-b"],
            exhausted_models=exhausted,
            operation_label="repair",
            fn=mock_fn,
        )

    mock_fn.assert_not_called()


@pytest.mark.asyncio
async def test_execute_with_retry_async_behavior():
    pool = ApiKeyPool(["key-1", "key-2"])
    target = DummyTarget("model-a")
    calls = []

    async def fake_call(model: str, key: str) -> str:
        calls.append((model, key))
        if model == "model-a":
            raise Exception("429 RESOURCE_EXHAUSTED")
        return "async-success"

    result = await execute_with_retry_async(
        key_pool=pool,
        model=target.model,
        fallback_models=["model-b"],
        exhausted_models=target.exhausted_models,
        operation_label="Live TTS",
        fn=fake_call,
        state_target=target,
    )

    assert result == "async-success"
    assert ("model-a", "key-1") in calls
    assert ("model-a", "key-2") in calls
    assert ("model-b", "key-2") in calls
    assert "model-a" in target.exhausted_models
    assert target.model == "model-b"


def test_on_success_callback_called():
    pool = ApiKeyPool(["key-1"])
    success_record = []

    def on_success(model: str, key: str) -> None:
        success_record.append((model, key))

    execute_with_retry(
        key_pool=pool,
        model="model-a",
        fallback_models=[],
        exhausted_models=set(),
        operation_label="transcription",
        fn=lambda m, k: 42,
        on_success=on_success,
    )

    assert success_record == [("model-a", "key-1")]
