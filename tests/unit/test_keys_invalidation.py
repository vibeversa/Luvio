import concurrent.futures

import pytest

from app.errors import AuthenticationError
from app.keys import ApiKeyPool


def test_invalidate_key_unknown_noop():
    pool = ApiKeyPool(["k1", "k2"])
    assert pool.invalidate_key("unknown") is False
    assert pool.keys == ("k1", "k2")
    assert pool.has_keys() is True


def test_invalidate_key_after_current_index():
    pool = ApiKeyPool(["k0", "k1", "k2"])
    pool.set_current_key("k1")
    assert pool.current_key == "k1"
    assert pool.current_index == 1

    # Invalidate k2 (after index 1)
    assert pool.invalidate_key("k2") is True
    assert pool.keys == ("k0", "k1")
    assert pool.current_key == "k1"
    assert pool.current_index == 1


def test_invalidate_key_before_current_index():
    pool = ApiKeyPool(["k0", "k1", "k2"])
    pool.set_current_key("k1")
    assert pool.current_key == "k1"
    assert pool.current_index == 1

    # Invalidate k0 (before index 1)
    assert pool.invalidate_key("k0") is True
    assert pool.keys == ("k1", "k2")
    assert pool.current_key == "k1"
    assert pool.current_index == 0


def test_invalidate_key_at_current_index():
    pool = ApiKeyPool(["k0", "k1", "k2"])
    pool.set_current_key("k1")
    assert pool.current_key == "k1"
    assert pool.current_index == 1

    # Invalidate k1 (at index 1)
    assert pool.invalidate_key("k1") is True
    assert pool.keys == ("k0", "k2")
    # New element at index 1 is k2
    assert pool.current_key == "k2"
    assert pool.current_index == 1


def test_invalidate_key_at_end_wraps_index():
    pool = ApiKeyPool(["k0", "k1"])
    pool.set_current_key("k1")
    assert pool.current_index == 1

    # Invalidate k1 (at end)
    assert pool.invalidate_key("k1") is True
    assert pool.keys == ("k0",)
    assert pool.current_index == 0
    assert pool.current_key == "k0"


def test_invalidate_last_key_empty_pool():
    pool = ApiKeyPool(["k0"])
    assert pool.has_keys() is True

    assert pool.invalidate_key("k0") is True
    assert pool.has_keys() is False
    assert len(pool) == 0
    assert pool.keys == ()
    assert pool.keys_starting_from_current() == []
    assert pool.mask_key() == "<empty-pool>"
    assert repr(pool) == "<ApiKeyPool keys=[] active_idx=0>"

    with pytest.raises(AuthenticationError, match="rejected as invalid"):
        _ = pool.current_key

    with pytest.raises(AuthenticationError, match="rejected as invalid"):
        pool.next_key()


def test_keys_starting_from_current_after_eviction():
    pool = ApiKeyPool(["k0", "k1", "k2", "k3"])
    pool.set_current_key("k2")
    pool.invalidate_key("k1")  # k0, k2, k3; active is k2 (index 1)

    assert pool.keys_starting_from_current() == ["k2", "k3", "k0"]


def test_concurrent_invalidation_and_rotation():
    initial_keys = [f"key-{i:03d}" for i in range(50)]
    pool = ApiKeyPool(initial_keys)

    def rotater():
        for _ in range(100):
            try:
                pool.next_key()
            except AuthenticationError:
                break

    def evicter(keys_subset):
        for k in keys_subset:
            pool.invalidate_key(k)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        f_rot1 = executor.submit(rotater)
        f_rot2 = executor.submit(rotater)
        f_ev1 = executor.submit(evicter, initial_keys[:20])
        f_ev2 = executor.submit(evicter, initial_keys[20:40])

        concurrent.futures.wait([f_rot1, f_rot2, f_ev1, f_ev2])

    assert len(pool) == 10
    assert pool.has_keys() is True
    assert pool.current_key in pool.keys
    assert pool.current_index < len(pool)
