"""Bandwidth management."""

import datetime
import threading
from dataclasses import dataclass
from time import perf_counter

import httpx2
import redis
import redis.exceptions
import redis.lock

from ._globals import BANDWIDTH_WARNING, PRODUCTION, RENDER_API_KEY, RENDER_SERVICE_ID
from .http_client import http_client
from .logging import xlog
from .start_time import START_TIME
from .storage import get_redis_client, storage


@dataclass(frozen=True, kw_only=True)
class BandwidthUsage:
    total: int = -1
    "Total bandwidth usage in MiB."

    def __bool__(self):
        return self.total >= 0



def _safe_render_json(response):
    try:
        return response.json()
    except (ValueError, TypeError):
        return {}

def _query_bandwidth_usage() -> BandwidthUsage | None:
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        total = perf_counter() - START_TIME
        xlog(None, f"Bandwidth: using mock total {total:.2f} MiB")
        return BandwidthUsage(total=int(total))

    xlog(None, "Bandwidth: querying ...")

    end_time = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

    start_time = end_time.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )

    try:
        response = http_client.get(
            "https://api.render.com/v1/metrics/bandwidth",
            params={
                "resource": RENDER_SERVICE_ID,
                "endTime": end_time.isoformat() + "Z",
                "startTime": start_time.isoformat() + "Z",
            },
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {RENDER_API_KEY}",
            },
        )
    except httpx2.HTTPError as e:
        xlog(None, f"Bandwidth query failed: {type(e).__name__}")
        return None

    xlog(
        None,
        f"Bandwidth: {response.status_code} {response.reason_phrase}",
    )

    if (
        response.status_code == 200
        and isinstance((response_json := _safe_render_json(response)), list)
        and len(response_json) == 1
        and isinstance((usage := response_json[0]), dict)
        and usage.get("unit") == "mb"  # Render seems to always returns MiB
        and isinstance((values := usage.get("values")), list)
    ):
        total = sum(float(value.get("value", 0.0)) for value in values)

        xlog(None, f"Bandwidth: query succeeded: {total:.2f} MiB")

        return BandwidthUsage(total=int(total))

    xlog(None, "Bandwidth: query failed")

    return BandwidthUsage()


def _update_bandwidth_usage(client: redis.Redis, lock: redis.lock.Lock) -> None:
    try:
        result = _query_bandwidth_usage()
        if result is None:
            return
        # Cache updates are best-effort; monitor failures must not leave a lock
        # held or affect the primary chat request path.
        client.set(":bandwidth-cache", result.total)
        client.set(":bandwidth-cache-fresh", "<3", ex=300)

        if 0 < BANDWIDTH_WARNING <= result.total:
            xlog(None, "Bandwidth: announcement set")
            storage.announcement = "\n".join(
                (
                    f"Bandwidth quota is above {BANDWIDTH_WARNING / 1024:.1f} GiB.",
                    "Please consider using another URL.",
                )
            )
        else:
            xlog(None, "Bandwidth: announcement clear")
            storage.announcement = ""
    except Exception as exc:  # noqa: BLE001 - monitoring is non-critical
        xlog(None, f"Bandwidth update failed: {type(exc).__name__}")
    finally:
        try:
            lock.release()
        except redis.exceptions.LockNotOwnedError:
            pass
        except Exception as exc:  # noqa: BLE001
            xlog(None, f"Bandwidth lock release failed: {type(exc).__name__}")


def bandwidth_usage() -> BandwidthUsage:
    client = get_redis_client()

    # Redis storage is always required while an Render API is only required on production
    if client is None or (PRODUCTION and not RENDER_API_KEY):
        return BandwidthUsage()

    try:
        if not client.get(":bandwidth-cache-fresh"):
            lock = client.lock(
                name=":bandwidth-cache-lock",
                timeout=30,
                thread_local=False,
            )
            if lock.acquire(blocking=False):
                threading.Thread(
                    target=_update_bandwidth_usage,
                    args=(client, lock),
                    daemon=True,
                ).start()

        cache = client.get(":bandwidth-cache")
        if isinstance(cache, bytes):
            return BandwidthUsage(total=int(cache))
        if isinstance(cache, str):
            return BandwidthUsage(total=int(cache))
    except Exception as exc:  # noqa: BLE001 - monitoring must not break requests
        xlog(None, f"Bandwidth cache unavailable: {type(exc).__name__}")
    return BandwidthUsage()
