"""Shared JSON TTL cache: Redis when REDIS_URL is set, else process memory.

Fail-open on Redis errors (same policy as ai_quota / wallet_auth). Local
dev without Redis shares cache only within the process — enough for credit
savings during a session.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger("cryptelix")

_memory: dict[str, tuple[float, str]] = {}
_memory_lock = threading.Lock()
_redis_client: Any = None
_redis_failed = False


def _redis() -> Any:
    """Shared client, or None when Redis is unset or unreachable."""
    global _redis_client, _redis_failed
    if _redis_failed:
        return None
    if _redis_client is not None:
        return _redis_client
    url = (os.getenv("REDIS_URL") or "").strip()
    if not url:
        return None
    try:
        import redis as redis_lib

        client = redis_lib.from_url(url, decode_responses=True)
        client.ping()
        _redis_client = client
        return client
    except Exception:
        logger.warning("TTL cache Redis unavailable; using memory")
        _redis_failed = True
        return None


def get_json(key: str) -> dict[str, Any] | None:
    """Return a cached dict, or None on miss / bad payload."""
    client = _redis()
    if client is not None:
        try:
            raw = client.get(key)
            if raw is None:
                return None
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:
            logger.warning("TTL cache Redis get failed; trying memory")

    now = time.monotonic()
    with _memory_lock:
        hit = _memory.get(key)
        if not hit:
            return None
        expires, raw = hit
        if expires <= now:
            _memory.pop(key, None)
            return None
        try:
            data = json.loads(raw)
        except Exception:
            _memory.pop(key, None)
            return None
        return data if isinstance(data, dict) else None


def set_json(key: str, value: dict[str, Any], ttl_sec: float) -> None:
    """Store a dict with TTL (seconds)."""
    ttl = max(1, int(ttl_sec))
    raw = json.dumps(value, separators=(",", ":"), default=str)

    client = _redis()
    if client is not None:
        try:
            client.setex(key, ttl, raw)
            return
        except Exception:
            logger.warning("TTL cache Redis set failed; using memory")

    with _memory_lock:
        _memory[key] = (time.monotonic() + float(ttl), raw)


def clear_memory_for_tests() -> None:
    """Drop in-process entries (unit tests only)."""
    with _memory_lock:
        _memory.clear()
    with _inflight_lock:
        _inflight.clear()


# Single-flight: concurrent miss for the same key shares one loader call.
_inflight: dict[str, tuple[threading.Event, list[dict[str, Any]], list[BaseException]]] = {}
_inflight_lock = threading.Lock()


def get_or_load_json(
    key: str,
    ttl_sec: float,
    loader: Any,
) -> tuple[dict[str, Any], bool]:
    """Return (payload, cached). Concurrent callers wait on the first loader."""
    hit = get_json(key)
    if hit is not None:
        return hit, True

    leader = False
    event: threading.Event
    box: list[dict[str, Any]]
    err_box: list[BaseException]
    with _inflight_lock:
        existing = _inflight.get(key)
        if existing is not None:
            event, box, err_box = existing
        else:
            event = threading.Event()
            box = []
            err_box = []
            _inflight[key] = (event, box, err_box)
            leader = True

    if not leader:
        event.wait(timeout=45.0)
        if box:
            return box[0], True
        if err_box:
            raise err_box[0]
        hit = get_json(key)
        if hit is not None:
            return hit, True
        raise RuntimeError(f"inflight load failed for {key}")

    try:
        value = loader()
        if not isinstance(value, dict):
            raise TypeError("loader must return dict")
        set_json(key, value, ttl_sec)
        box.append(value)
        return value, False
    except BaseException as exc:
        err_box.append(exc)
        raise
    finally:
        event.set()
        with _inflight_lock:
            _inflight.pop(key, None)
