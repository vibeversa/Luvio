"""Google API Key pool management with thread-safe rotation and rate-limit support."""

from __future__ import annotations

import threading
from collections.abc import Sequence

from app.errors import AuthenticationError


class ApiKeyPool:
    """Manages a pool of Google API keys with thread-safe rotation.

    Supports rotation across keys when rate limits (429 / RESOURCE_EXHAUSTED)
    occur, maintaining the newly active key across subsequent requests.
    """

    def __init__(self, keys: Sequence[str] | str) -> None:
        raw_list: list[str] = []
        if isinstance(keys, str):
            raw_list = [keys]
        else:
            raw_list = list(keys)

        parsed: list[str] = []
        for item in raw_list:
            if not isinstance(item, str):
                continue
            # Handle comma-separated tokens
            tokens = [t.strip() for t in item.split(",") if t.strip()]
            for token in tokens:
                if token and token not in parsed:
                    parsed.append(token)

        if not parsed:
            raise AuthenticationError("GOOGLE_API_KEY is required but not set")

        self._keys: tuple[str, ...] = tuple(parsed)
        self._index: int = 0
        self._lock = threading.Lock()

    @property
    def keys(self) -> tuple[str, ...]:
        """Return all keys in the pool in configured order."""
        return self._keys

    @property
    def current_key(self) -> str:
        """Return the currently active key."""
        with self._lock:
            return self._keys[self._index]

    @property
    def current_index(self) -> int:
        """Return the current active index."""
        with self._lock:
            return self._index

    def next_key(self) -> str:
        """Advance to the next key in the pool and return it."""
        with self._lock:
            self._index = (self._index + 1) % len(self._keys)
            return self._keys[self._index]

    def set_current_key(self, key: str) -> None:
        """Set the active key if present in the pool."""
        with self._lock:
            if key in self._keys:
                self._index = self._keys.index(key)

    def keys_starting_from_current(self) -> list[str]:
        """Return all keys in rotation order starting from the active key."""
        with self._lock:
            idx = self._index
            n = len(self._keys)
            return [self._keys[(idx + i) % n] for i in range(n)]

    def mask_key(self, key: str | None = None) -> str:
        """Return a masked representation of the key for safe logging."""
        target = key if key is not None else self.current_key
        if not target or len(target) <= 8:
            return "***"
        return f"{target[:4]}...{target[-4:]}"

    def __len__(self) -> int:
        return len(self._keys)

    def __iter__(self):
        return iter(self._keys)

    def __repr__(self) -> str:
        with self._lock:
            masked = [self.mask_key(k) for k in self._keys]
            return f"<ApiKeyPool keys={masked} active_idx={self._index}>"

    @classmethod
    def ensure(cls, value: str | Sequence[str] | ApiKeyPool) -> ApiKeyPool:
        """Normalize an input into an ApiKeyPool instance."""
        if isinstance(value, ApiKeyPool):
            return value
        return cls(value)
