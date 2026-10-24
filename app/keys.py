"""Google API Key pool management with thread-safe rotation, rate-limit support, and key invalidation."""

from __future__ import annotations

import threading
from collections.abc import Sequence

from app.errors import AuthenticationError


class ApiKeyPool:
    """Manages a pool of Google API keys with thread-safe rotation and eviction.

    Supports rotation across keys when rate limits (429 / RESOURCE_EXHAUSTED)
    occur, and permanent invalidation/eviction when keys are rejected by authentication.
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

        self._keys: list[str] = list(parsed)
        self._index: int = 0
        self._lock = threading.Lock()

    @property
    def keys(self) -> tuple[str, ...]:
        """Return all keys in the pool in configured order."""
        with self._lock:
            return tuple(self._keys)

    @property
    def current_key(self) -> str:
        """Return the currently active key."""
        with self._lock:
            if not self._keys:
                raise AuthenticationError("All API keys in the pool were rejected as invalid")
            return self._keys[self._index]

    @property
    def current_index(self) -> int:
        """Return the current active index."""
        with self._lock:
            return self._index

    def has_keys(self) -> bool:
        """Return True if at least one key remains in the pool."""
        with self._lock:
            return len(self._keys) > 0

    def next_key(self) -> str:
        """Advance to the next key in the pool and return it."""
        with self._lock:
            if not self._keys:
                raise AuthenticationError("All API keys in the pool were rejected as invalid")
            self._index = (self._index + 1) % len(self._keys)
            return self._keys[self._index]

    def set_current_key(self, key: str) -> None:
        """Set the active key if present in the pool."""
        with self._lock:
            if key in self._keys:
                self._index = self._keys.index(key)

    def invalidate_key(self, key: str) -> bool:
        """Evict an invalid or revoked key from the pool.

        Maintains valid active index positioning. Returns True if removed, False if not found.
        In-process only: never modifies .env or disk configuration.
        """
        with self._lock:
            if key not in self._keys:
                return False
            idx = self._keys.index(key)
            self._keys.pop(idx)
            if not self._keys:
                self._index = 0
            elif idx < self._index:
                self._index -= 1
            elif self._index >= len(self._keys):
                self._index = 0
            return True

    def keys_starting_from_current(self) -> list[str]:
        """Return all keys in rotation order starting from the active key."""
        with self._lock:
            if not self._keys:
                return []
            idx = self._index
            n = len(self._keys)
            return [self._keys[(idx + i) % n] for i in range(n)]

    def mask_key(self, key: str | None = None) -> str:
        """Return a masked representation of the key for safe logging. Never raises on empty pool."""
        if key is not None:
            target = key
        else:
            with self._lock:
                if not self._keys:
                    return "<empty-pool>"
                target = self._keys[self._index]
        if not target or len(target) <= 8:
            return "***"
        return f"{target[:4]}...{target[-4:]}"

    def __len__(self) -> int:
        with self._lock:
            return len(self._keys)

    def __iter__(self):
        with self._lock:
            keys_copy = list(self._keys)
        return iter(keys_copy)

    def __repr__(self) -> str:
        with self._lock:
            if not self._keys:
                return "<ApiKeyPool keys=[] active_idx=0>"
            masked = [self.mask_key(k) for k in self._keys]
            return f"<ApiKeyPool keys={masked} active_idx={self._index}>"

    @classmethod
    def ensure(cls, value: str | Sequence[str] | ApiKeyPool) -> ApiKeyPool:
        """Normalize an input into an ApiKeyPool instance."""
        if isinstance(value, ApiKeyPool):
            return value
        return cls(value)
