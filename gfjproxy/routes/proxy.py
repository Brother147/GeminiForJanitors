from flask import Blueprint, request

from .._globals import (
    MAX_API_KEYS,
    PROXY_RATE_LIMIT,
    PROXY_RATE_WINDOW,
    PROXY_USER_RATE_LIMIT,
    PROXY_USER_RATE_WINDOW,
)
from ..cooldown import get_cooldown
from ..handlers import handle_chat_message, handle_proxy_test
from ..logging import xlog, xlogtime
from ..models import JaiRequest
from ..request_limits import allow_request
from ..storage import storage
from ..stream_capacity import acquire_stream_slot
from ..utils import ResponseHelper, comma_split, is_proxy_test
from ..xuid_secret import xuid_secret
from ..xuiduser import XUID, UserSettings

proxy = Blueprint("proxy", __name__)


@proxy.route("/", methods=["POST"])
@proxy.route("/chat/completions", methods=["POST"])
@proxy.route("/v1/", methods=["POST"])
@proxy.route("/v1/chat/completions", methods=["POST"])
@proxy.route("/quiet/", methods=["POST"])
@proxy.route("/quiet/chat/completions", methods=["POST"])
@proxy.route("/quiet/v1/chat/completions", methods=["POST"])
@proxy.route("/v1/quiet/chat/completions", methods=["POST"])
def handle():
    assert storage is not None  # Make type checkers happy

    request_path = request.path

    # Apply a coarse IP limit before potentially expensive body parsing. The IP
    # comes from the immediate peer only; X-Forwarded-For is intentionally not
    # trusted unless a deployment configures trusted-proxy handling.
    try:
        limited, retry_after = allow_request(
            "proxy", request.remote_addr, PROXY_RATE_LIMIT, PROXY_RATE_WINDOW
        )
    except Exception as exc:  # noqa: BLE001 - fail closed if shared protection is down
        xlog(None, f"Rate limiter unavailable: {type(exc).__name__}")
        return ResponseHelper().build_error("Proxy protection is temporarily unavailable.", 503)
    if not limited:
        result = ResponseHelper().build_error(
            f"Rate limit reached. Retry in {retry_after} seconds.", 429
        )
        result.headers["Retry-After"] = str(retry_after)
        return result

    # Reject unauthenticated requests before reading or parsing their body.
    auth_header = request.headers.get("Authorization", "")
    scheme, separator, credentials = auth_header.partition(" ")
    if not separator or scheme.lower() != "bearer" or not credentials.strip():
        return ResponseHelper().build_error("Unauthorized. API key required.", 401)

    raw_api_key_list = credentials.strip()
    if not raw_api_key_list or len(raw_api_key_list) > 8192 or any(
        char in raw_api_key_list for char in "\r\n\x00"
    ):
        return ResponseHelper().build_error("Unauthorized. Invalid API key header.", 401)

    api_keys = comma_split(raw_api_key_list)
    if (
        not api_keys
        or len(api_keys) > MAX_API_KEYS
        or any(not key or len(key) > 4096 for key in api_keys)
    ):
        return ResponseHelper().build_error(
            f"Invalid API key list. Use between 1 and {MAX_API_KEYS} keys.", 400
        )

    max_content_length = request.max_content_length
    if (
        max_content_length is not None
        and request.content_length is not None
        and request.content_length > max_content_length
    ):
        return ResponseHelper().build_error("Request body is too large.", 413)

    request_json = request.get_json(silent=True)
    if not isinstance(request_json, dict) or not request_json:
        return ResponseHelper().build_error("Bad Request. Missing or invalid JSON.", 400)

    try:
        jai_req = JaiRequest.parse(request_json)
    except (TypeError, ValueError) as exc:
        return ResponseHelper().build_error(f"Bad Request. {exc}", 400)

    jai_req.quiet = "/quiet/" in request_path
    proxy_test = is_proxy_test(request_json)
    response = ResponseHelper(use_stream=jai_req.stream, wrap_errors=proxy_test)

    xuid = XUID(api_keys[0], xuid_secret)
    # JanitorAI can multiplex many users through a small shared egress-IP pool.
    # Apply the meaningful per-account quota to the stable HMAC-derived XUID,
    # while retaining a generous IP-level guard against unauthenticated floods.
    try:
        user_limited, user_retry_after = allow_request(
            "proxy-user", repr(xuid), PROXY_USER_RATE_LIMIT, PROXY_USER_RATE_WINDOW
        )
    except Exception as exc:  # noqa: BLE001
        xlog(xuid, f"User rate limiter unavailable: {type(exc).__name__}")
        return ResponseHelper().build_error("Proxy protection is temporarily unavailable.", 503)
    if not user_limited:
        result = ResponseHelper().build_error(
            f"User rate limit reached. Retry in {user_retry_after} seconds.", 429
        )
        result.headers["Retry-After"] = str(user_retry_after)
        return result

    release_stream_slot = None
    if jai_req.stream:
        try:
            release_stream_slot = acquire_stream_slot()
        except Exception as exc:  # noqa: BLE001
            xlog(xuid, f"Streaming capacity check failed: {type(exc).__name__}")
            return response.build_error("Streaming capacity is temporarily unavailable.", 503)
        if release_stream_slot is None:
            result = ResponseHelper().build_error(
                "The proxy has reached its concurrent streaming limit. Please retry shortly.",
                429,
            )
            result.headers["Retry-After"] = "5"
            return result

    try:
        locked = storage.lock(xuid)
    except Exception as exc:  # noqa: BLE001
        if release_stream_slot is not None:
            release_stream_slot()
        xlog(xuid, f"User lock unavailable: {type(exc).__name__}")
        return response.build_error("User storage is temporarily unavailable.", 503)

    if not locked:
        if release_stream_slot is not None:
            release_stream_slot()
        xlog(xuid, "User attempted concurrent use")
        return response.build_error(
            "Concurrent use is not allowed. Please wait a moment.", 429
        )

    user = None
    stream_cleanup_registered = False
    lock_released = False
    slot_released = False

    def unlock() -> None:
        nonlocal lock_released
        if lock_released:
            return
        lock_released = True
        try:
            storage.unlock(xuid)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask response
            xlog(user or xuid, f"Failed to unlock user storage: {type(exc).__name__}")

    def release_slot() -> None:
        nonlocal slot_released
        if slot_released:
            return
        slot_released = True
        if release_stream_slot is not None:
            try:
                release_stream_slot()
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask response
                xlog(user or xuid, f"Failed to release stream capacity: {type(exc).__name__}")

    try:
        user = UserSettings(storage, xuid)
        if (
            (seconds := user.last_seen())
            and (cooldown := get_cooldown())
            and (delay := cooldown - seconds) > 0
        ):
            xlog(user, f"User told to wait {delay} seconds")
            return response.build_error(f"Please wait {delay} seconds.", 429)

        rcounter = user.get_rcounter()
        api_key_index = rcounter % len(api_keys)
        user.inc_rcounter()
        jai_req.api_key = api_keys[api_key_index]
        jai_req.api_key_index = api_key_index
        jai_req.api_key_count = len(api_keys)

        log_details = [f"User {user.last_seen_msg()}", f"Request #{user.get_rcounter()}"]
        if len(api_keys) > 1:
            log_details.append(f"Key {api_key_index + 1}/{len(api_keys)}")

        ref_time = xlogtime(
            user,
            f"Processing {'stream ' if jai_req.stream else ''}{request_path} ({', '.join(log_details)})",
        )

        try:
            if not jai_req.models:
                response.add_error("Please specify a model.", 400)
            elif unknown := jai_req.models.get("unknown"):
                response.add_error(
                    "Unknown model(s): " + unknown + "\n"
                    "Make sure to use provider/model syntax, for example "
                    "`google/gemini-2.5-flash` or `openrouter/vendor/model`.",
                    400,
                )
            elif proxy_test:
                response = handle_proxy_test(user, jai_req, response)
            else:
                response = handle_chat_message(user, jai_req, response)
        except Exception as exc:  # noqa: BLE001 - convert unexpected route errors
            xlog(user, f"Unexpected request handler error: {type(exc).__name__}")
            response.add_error("Internal Proxy Error", 500)

        if 200 <= response.status <= 299:
            xlogtime(
                user,
                "Streaming response prepared" if jai_req.stream else "Processing succeeded",
                ref_time,
            )
            if not proxy_test and (announcement := storage.announcement):
                response.add_proxy_message(f"***\n{announcement}\n***")
        else:
            first_line = response.message.split("\n", maxsplit=1)[0]
            xlogtime(user, f"Processing failed: {first_line}", ref_time)

        # Never persist a newly-created user profile solely because someone
        # supplied a random Authorization string. The provider test/response
        # handler sets user.valid from the provider's authentication outcome.
        if user.valid:
            user.save()

        built_response = response.build()
        if jai_req.stream and response.status == 200:
            stream = iter(built_response.response)

            def stream_with_cleanup():
                try:
                    yield from stream
                finally:
                    unlock()
                    release_slot()

            built_response.response = stream_with_cleanup()
            built_response.call_on_close(unlock)
            built_response.call_on_close(release_slot)
            stream_cleanup_registered = True

        return built_response
    finally:
        if not stream_cleanup_registered:
            unlock()
            release_slot()
