"""Small fixed-window rate limiter shared by Gunicorn workers through Redis.

The limiter deliberately keys on ``request.remote_addr`` only. Forwarded IP
headers are attacker-controlled unless the deployment explicitly configures a
trusted reverse-proxy middleware, so they are not accepted here.
"""

from __future__ import annotations

from hashlib import sha256
from hmac import digest
from threading import Lock
from time import monotonic, time

from .storage import get_redis_client
from .xuid_secret import xuid_secret

_LOCAL_LOCK = Lock()
_LOCAL_BUCKETS: dict[str, tuple[int, float]] = {}


def _opaque_client_id(client_ip: str) -> str:
    # HMAC prevents offline guessing of low-entropy client addresses if Redis
    # keys are exposed. In development xuid_secret is ephemeral by design.
    return digest(xuid_secret, client_ip.encode("utf-8", errors="replace"), sha256).hex()[:24]


def allow_request(scope: str, client_ip: str | None, limit: int, window: int) -> tuple[bool, int]:
    """Return ``(allowed, retry_after_seconds)`` for a fixed time window."""
    if not client_ip:
        client_ip = "unknown"
    client_id = _opaque_client_id(client_ip)
    key_prefix = f":ratelimit:{scope}:{client_id}:"

    client = get_redis_client()
    if client is not None:
        script = """
        local server_time = redis.call('TIME')
        local now = tonumber(server_time[1])
        local window = tonumber(ARGV[1])
        local window_start = now - (now % window)
        local key = KEYS[1] .. window_start
        local count = redis.call('INCR', key)
        if count == 1 then redis.call('EXPIRE', key, window + 2) end
        local retry_after = math.max(1, window - (now - window_start))
        return {count, retry_after}
        """
        result = client.eval(script, 1, key_prefix, window)
        count = int(result[0])
        retry_after = int(result[1])
    else:
        now = int(time())
        window_start = now - now % window
        key_suffix = f"{scope}:{client_id}:{window_start}"
        # Development-only fallback. Production requires Redis in create_app().
        expires_at = monotonic() + window + 2
        with _LOCAL_LOCK:
            stale = [key for key, (_, expiry) in _LOCAL_BUCKETS.items() if expiry <= monotonic()]
            for key in stale:
                _LOCAL_BUCKETS.pop(key, None)
            current, expiry = _LOCAL_BUCKETS.get(key_suffix, (0, expires_at))
            count = current + 1
            _LOCAL_BUCKETS[key_suffix] = (count, max(expiry, expires_at))
            # Keep the development fallback bounded even if a test harness
            # supplies many synthetic client addresses.
            if len(_LOCAL_BUCKETS) > 4096:
                for stale_key in list(_LOCAL_BUCKETS)[:2048]:
                    _LOCAL_BUCKETS.pop(stale_key, None)

        retry_after = max(1, window - (now - window_start))
    return count <= limit, retry_after
