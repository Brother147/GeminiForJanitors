from hmac import compare_digest
from pathlib import Path
from time import perf_counter

from flask import Blueprint, redirect, render_template, request, send_from_directory

from .._globals import (
    BANDWIDTH_WARNING,
    PROXY_ADMIN,
    PROXY_BRANCH,
    PROXY_NAME,
    PROXY_URL,
    PROXY_VERSION,
    STATS_TOKEN,
)
from ..bandwidth import bandwidth_usage
from ..cooldown import cooldown_policy, get_cooldown
from ..logging import xlog
from ..start_time import START_TIME
from ..statistics import make_timestamp, query_stats
from ..storage import get_redis_client, storage

system = Blueprint("system", __name__)


@system.route("/", methods=["GET"])
@system.route("/index", methods=["GET"])
@system.route("/index.html", methods=["GET"])
def index():
    assert storage is not None  # Make type checkers happy

    if request.path != "/":
        return redirect("/", code=301)

    xlog(None, "Handling index")

    return render_template(
        "index.html",
        admin=PROXY_ADMIN,
        announcement=storage.announcement,
        title=PROXY_NAME,
        version=PROXY_VERSION,
    )


@system.route("/favicon.ico")
def favicon():
    return send_from_directory(str(Path(system.root_path).parent / "static"), "favicon.ico")


def _admin_authorized() -> bool:
    if not STATS_TOKEN:
        return False
    scheme, separator, token = request.headers.get("Authorization", "").partition(" ")
    return bool(separator and scheme.lower() == "bearer" and compare_digest(token, STATS_TOKEN))


@system.route("/live")
def live():
    return {"status": "ok"}, 200


@system.route("/health")
@system.route("/healthz")
def health():
    # Keep platform healthchecks useful without exposing deployment details.
    return {"status": "ok", "uptime_seconds": int(perf_counter() - START_TIME)}, 200


@system.route("/ready")
def ready():
    try:
        client = get_redis_client()
        if client is not None:
            client.ping()
    except Exception:  # noqa: BLE001 - readiness must fail closed
        return {"status": "not_ready"}, 503
    return {"status": "ready"}, 200


@system.route("/diagnostics")
def diagnostics():
    if not _admin_authorized():
        return {"error": "Not found"}, 404

    keyspace = -1
    try:
        if (client := get_redis_client()) and (keyspace_info := client.info("keyspace")):
            assert isinstance(keyspace_info, dict)
            keyspace = int(keyspace_info.get("db0", {}).get("keys", -1))
    except Exception as exc:  # noqa: BLE001 - diagnostics should remain useful
        xlog(None, f"Diagnostics Redis query failed: {type(exc).__name__}")
    usage = bandwidth_usage()
    return {
        "admin": PROXY_ADMIN,
        "bandwidth_mib": usage.total,
        "branch": PROXY_BRANCH,
        "bandwidth_warning_mib": BANDWIDTH_WARNING,
        "cooldown_seconds": get_cooldown(usage),
        "cooldown_policy": str(cooldown_policy),
        "redis_keyspace": keyspace,
        "uptime_seconds": int(perf_counter() - START_TIME),
        "version": PROXY_VERSION,
    }, 200


@system.route("/stats")
def stats():
    # Aggregate traffic and provider usage are operational data, not public
    # health information. Keep the endpoint hidden unless an admin token exists.
    if not STATS_TOKEN:
        return {"error": "Not found"}, 404
    if not _admin_authorized():
        return {"error": "Unauthorized"}, 401
    xlog(None, "Handling stats")

    timestamp = make_timestamp()
    statistics = query_stats(timestamp)

    statistics_json = {}
    for bucket, stats in statistics:
        statistics_json[bucket] = dict(stats)

    if request.headers.get("accept", "").split(",")[0] == "text/html":
        latest_stats = {}
        stats_begin = "N/A"
        stats_end = "N/A"

        if statistics:
            latest_stats = statistics[-1][1]
            stats_begin = statistics[0][0].removeprefix(":stats:")
            stats_end = statistics[-1][0].removeprefix(":stats:")

        return render_template(
            "stats.html",
            title=f"Statistics - {PROXY_NAME}",
            url=PROXY_URL,
            statistics=statistics_json,
            stats_begin=stats_begin.replace("T", " "),
            stats_end=stats_end.replace("T", " "),
            latest_stats=latest_stats,
        )

    # Return statistics data as JSON
    return statistics_json, 200
