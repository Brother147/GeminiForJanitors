"""Proxy Statistics"""

from collections import defaultdict
from time import gmtime, strftime, time

from ._globals import STATS_DURATION
from .logging import xlog
from .storage import get_redis_client

BUCKET_COUNT = STATS_DURATION * 2  # Number of buckets to keep in storage
BUCKET_INTERVAL = 30 * 60  # Half an hour in seconds
BUCKET_LIFESPAN = 25 * 60 * 60  # Bucket expiry in seconds (25 hours)


type Statistics = list[tuple[str, dict[str, int]]]


def make_stats_bucket(timestamp: float) -> str:
    return strftime(":stats:%Y-%m-%dT%H:%M", gmtime(timestamp))


def make_timestamp() -> float:
    return float(int(time() // BUCKET_INTERVAL) * BUCKET_INTERVAL)


def track_stats(full_key: str, timestamp: float | None = None):
    client = get_redis_client()
    if not client:
        return

    if timestamp is None:
        timestamp = make_timestamp()

    bucket = make_stats_bucket(timestamp)
    sub_keys = full_key.split(".")

    try:
        pipeline = client.pipeline()
        for i in range(1, len(sub_keys) + 1):
            key = ".".join(sub_keys[:i])
            pipeline.hincrby(bucket, key, 1)
        pipeline.expire(bucket, BUCKET_LIFESPAN)
        pipeline.execute()
    except Exception as exc:  # noqa: BLE001 - metrics must never break generation
        xlog(None, f"Statistics write failed: {type(exc).__name__}")


def query_stats(timestamp: float | None = None) -> Statistics:
    client = get_redis_client()
    if not client:
        return []

    if timestamp is None:
        timestamp = make_timestamp()

    buckets = [
        make_stats_bucket(timestamp - delta * BUCKET_INTERVAL)
        for delta in range(BUCKET_COUNT)
    ]

    try:
        pipeline = client.pipeline()
        for key in buckets:
            pipeline.hgetall(key)
        statistics = pipeline.execute()

        result: Statistics = []
        for bucket, bucket_stats in zip(buckets, statistics):
            if not isinstance(bucket_stats, dict) or not bucket_stats:
                continue
            dd = defaultdict(int)
            for key, value in bucket_stats.items():
                key_text = key.decode("utf-8", errors="replace") if isinstance(key, bytes) else str(key)
                value_text = value.decode("ascii", errors="replace") if isinstance(value, bytes) else str(value)
                try:
                    dd[key_text] = int(value_text)
                except ValueError:
                    continue
            if dd:
                result.append((bucket, dd))
    except Exception as exc:  # noqa: BLE001 - stats are not on the request critical path
        xlog(None, f"Statistics read failed: {type(exc).__name__}")
        return []

    result.reverse()

    return result


def clear_stats(statistics: Statistics):
    """For testing only: ensure that stats data don't persist across tests."""

    client = get_redis_client()
    if not client:
        return

    try:
        pipeline = client.pipeline()
        for bucket, stats in statistics:
            for key in stats:
                pipeline.hdel(bucket, key)
        pipeline.execute()
    except Exception as exc:  # noqa: BLE001 - test cleanup only
        xlog(None, f"Statistics cleanup failed: {type(exc).__name__}")
