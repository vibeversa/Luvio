"""Async helpers for offloading blocking CPU and subprocess operations."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")


async def run_blocking(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Execute a blocking function in a worker thread so the event loop stays responsive."""
    return await asyncio.to_thread(fn, *args, **kwargs)
