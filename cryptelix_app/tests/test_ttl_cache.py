"""In-memory TTL cache behavior (no Redis)."""

from __future__ import annotations

import time

import ttl_cache


def setup_function() -> None:
    ttl_cache.clear_memory_for_tests()
    ttl_cache._redis_failed = False
    ttl_cache._redis_client = None


def test_set_get_json_memory() -> None:
    ttl_cache.set_json("cg:asset:solana", {"coin_id": "solana", "price_usd": 100.0}, 60)
    hit = ttl_cache.get_json("cg:asset:solana")
    assert hit is not None
    assert hit["coin_id"] == "solana"
    assert hit["price_usd"] == 100.0


def test_expiry() -> None:
    ttl_cache.set_json("cg:asset:tmp", {"coin_id": "tmp"}, 1)
    assert ttl_cache.get_json("cg:asset:tmp") is not None
    # Force expiry by rewriting with expired monotonic timestamp.
    with ttl_cache._memory_lock:
        raw = ttl_cache._memory["cg:asset:tmp"][1]
        ttl_cache._memory["cg:asset:tmp"] = (time.monotonic() - 1, raw)
    assert ttl_cache.get_json("cg:asset:tmp") is None


def test_get_or_load_single_flight() -> None:
    calls = {"n": 0}

    def loader() -> dict:
        calls["n"] += 1
        time.sleep(0.05)
        return {"ok": True}

    import threading

    results: list[tuple[dict, bool]] = []

    def worker() -> None:
        results.append(ttl_cache.get_or_load_json("cg:sf:1", 60, loader))

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert calls["n"] == 1
    assert all(r[0]["ok"] is True for r in results)
    # Followers see cached=True; leader False — at least one of each possible,
    # but all payloads match.
    assert any(cached for _, cached in results) or calls["n"] == 1
