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
