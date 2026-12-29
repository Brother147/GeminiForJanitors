"""Global/per-process limit for concurrent streaming responses."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from secrets import token_hex
from threading import BoundedSemaphore, Lock

from ._globals import MAX_ACTIVE_STREAMS, PROCESS_TIMEOUT
from .storage import get_redis_client

_LOCAL_SEMAPHORES: dict[str, BoundedSemaphore] = {}
_LOCAL_LOCK = Lock()


def acquire_capacity_slot(
    name: str, maximum: int, lease_seconds: int
) -> Callable[[], None] | None:
    """Acquire a named shared capacity lease and return an idempotent release.

    Redis sorted-set leases are shared by all Gunicorn workers. Expired leases
    are pruned atomically when acquiring; each request has a unique member, so
    one stream cannot accidentally decrement another request's capacity.
    """
    if not name or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for char in name):
        raise ValueError("Capacity slot name must be a simple identifier")
    if maximum < 1 or lease_seconds < 1:
        raise ValueError("Capacity and lease duration must be positive")

    client = get_redis_client()
    if client is None:
        with _LOCAL_LOCK:
            semaphore = _LOCAL_SEMAPHORES.get(name)
            if semaphore is None:
                semaphore = BoundedSemaphore(maximum)
                _LOCAL_SEMAPHORES[name] = semaphore
        if not semaphore.acquire(blocking=False):
            return None
        released = False

        def release_local() -> None:
            nonlocal released
            with _LOCAL_LOCK:
                if not released:
                    released = True
                    semaphore.release()

        return release_local

    lease_id = token_hex(16)
    redis_key = f":active-leases:{name}"
    script = """
    local key = KEYS[1]
    local server_time = redis.call('TIME')
    local now = tonumber(server_time[1])
    local lease_seconds = tonumber(ARGV[1])
    local expiry = now + lease_seconds
    local maximum = tonumber(ARGV[2])
    local member = ARGV[3]
    redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
    if redis.call('ZCARD', key) >= maximum then return 0 end
    redis.call('ZADD', key, expiry, member)
    redis.call('EXPIRE', key, lease_seconds + 60)
    return 1
    """
    acquired = int(
        client.eval(script, 1, redis_key, lease_seconds, maximum, lease_id)
    )
    if not acquired:
        return None

    released = False
    release_lock = Lock()

    def release_redis() -> None:
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        with suppress(Exception):  # the lease has a bounded expiry regardless
            client.zrem(redis_key, lease_id)

    return release_redis


def acquire_stream_slot() -> Callable[[], None] | None:
    """Acquire the globally configured concurrent-stream capacity."""
    return acquire_capacity_slot(
        "streams", MAX_ACTIVE_STREAMS, PROCESS_TIMEOUT + 120
    )
