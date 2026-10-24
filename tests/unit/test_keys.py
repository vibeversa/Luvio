"""Unit tests for ApiKeyPool rotation and management."""

from __future__ import annotations

import concurrent.futures

import pytest

from app.errors import AuthenticationError
from app.keys import ApiKeyPool


def test_api_key_pool_single_key():
    pool = ApiKeyPool("test-key-1")
    assert len(pool) == 1
    assert pool.keys == ("test-key-1",)
    assert pool.current_key == "test-key-1"
    assert pool.current_index == 0
    assert pool.keys_starting_from_current() == ["test-key-1"]


def test_api_key_pool_comma_separated_string():
    pool = ApiKeyPool("key1, key2,  key3 ")
    assert len(pool) == 3
    assert pool.keys == ("key1", "key2", "key3")
    assert pool.current_key == "key1"
    assert pool.current_index == 0


def test_api_key_pool_list_of_keys():
    pool = ApiKeyPool(["keyA", "keyB", "keyC"])
    assert len(pool) == 3
    assert pool.keys == ("keyA", "keyB", "keyC")


def test_api_key_pool_deduplication():
    pool = ApiKeyPool("key1, key2, key1, key3, key2")
    assert pool.keys == ("key1", "key2", "key3")


def test_api_key_pool_rejects_empty():
    with pytest.raises(AuthenticationError):
        ApiKeyPool("")

    with pytest.raises(AuthenticationError):
        ApiKeyPool("   ,  , ")

    with pytest.raises(AuthenticationError):
        ApiKeyPool([])


def test_api_key_pool_rotation():
    pool = ApiKeyPool("k1,k2,k3")
    assert pool.current_key == "k1"

    assert pool.next_key() == "k2"
    assert pool.current_key == "k2"
    assert pool.current_index == 1

    assert pool.next_key() == "k3"
    assert pool.current_key == "k3"
    assert pool.current_index == 2

    # Wrap around
    assert pool.next_key() == "k1"
    assert pool.current_key == "k1"
    assert pool.current_index == 0


def test_keys_starting_from_current():
    pool = ApiKeyPool("k1,k2,k3")
    assert pool.keys_starting_from_current() == ["k1", "k2", "k3"]

    pool.set_current_key("k2")
    assert pool.current_key == "k2"
    assert pool.keys_starting_from_current() == ["k2", "k3", "k1"]

    pool.set_current_key("k3")
    assert pool.keys_starting_from_current() == ["k3", "k1", "k2"]


def test_mask_key():
    pool = ApiKeyPool("short,long_api_key_123456789")
    assert pool.mask_key("short") == "***"
    assert pool.mask_key("long_api_key_123456789") == "long...6789"
    assert pool.mask_key() == "***"


def test_ensure_helper():
    p1 = ApiKeyPool("k1,k2")
    p2 = ApiKeyPool.ensure(p1)
    assert p1 is p2

    p3 = ApiKeyPool.ensure("k3,k4")
    assert isinstance(p3, ApiKeyPool)
    assert p3.keys == ("k3", "k4")


def test_thread_safe_rotation():
    pool = ApiKeyPool("k1,k2,k3,k4,k5")

    def worker():
        for _ in range(100):
            pool.next_key()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(worker) for _ in range(8)]
        for f in concurrent.futures.as_completed(futures):
            f.result()

    assert pool.current_key in ("k1", "k2", "k3", "k4", "k5")
    assert 0 <= pool.current_index < 5
