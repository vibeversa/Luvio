"""Pytest configuration and global fixtures for youtube-dub."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def hermetic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure a safe, deterministic environment for every test.

    Monkeypatches GOOGLE_API_KEY with a safe dummy value so tests do not
    depend on ambient environment state, and removes any ambient GOOGLE_API_KEYS
    unless explicitly set by a test.
    """
    monkeypatch.setenv("GOOGLE_API_KEY", "dummy-test-key-for-hermetic-tests")
    monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)


@pytest.fixture(autouse=True)
def zero_transient_retries_for_existing_suite(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable transient retries and sleeps by default for the existing test suite.

    This ensures legacy tests verify fallback behavior without waiting or extra retries.
    Tests asserting production default constants can opt out by function name.
    """
    if request.node.name == "test_production_default_constants":
        return

    async def _noop_async_sleep(_seconds: float) -> None:
        pass

    monkeypatch.setattr("app.providers.retry.DEFAULT_MAX_RETRIES_PER_PAIR", 0)
    monkeypatch.setattr("app.providers.retry.DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES", 0)
    monkeypatch.setattr("app.providers.retry.DEFAULT_SLEEP_FN", lambda _s: None)
    monkeypatch.setattr("app.providers.retry.DEFAULT_SLEEP_ASYNC_FN", _noop_async_sleep)
