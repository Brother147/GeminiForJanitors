from typing import Any

import httpx2

from .._globals import PROCESS_TIMEOUT, PROXY_NAME, PROXY_URL
from ..logging import xlog
from ..models import JaiMessage, JaiResult, JaiResultMetadata, JaiResultTokenUsage
from ..statistics import track_stats
from ..streaming import openai_chat_completion
from ..utils import redact_secret_text, safe_response_json
from ..xuiduser import XUID
from .openai_compat import (
    apply_openai_optional_params,
    extract_text_content,
    message_payloads,
    normalize_finish_reason,
)


def openrouter_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around OpenRouter's Chat Completions API.

    User paramater is only used for logging."""

    stream = bool((settings or {}).get("stream", False))

    openrouter_request = {
        "model": model,
        "stream": stream,
        "messages": message_payloads(messages),
    }

    for key, value in (settings or {}).items():
        if key == "temperature":
            openrouter_request["temperature"] = value
        elif key == "max_tokens":
            openrouter_request["max_tokens"] = value
        elif key == "top_k":
            openrouter_request["top_k"] = value
        elif key == "top_p":
            openrouter_request["top_p"] = value
        elif key == "frequency_penalty":
            openrouter_request["frequency_penalty"] = value
        elif key == "repetition_penalty":
            # Preserve JanitorAI's historical setting mapping.
            openrouter_request["presence_penalty"] = value

    apply_openai_optional_params(openrouter_request, settings, provider="openrouter")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": PROXY_URL,
        "X-Title": PROXY_NAME,
    }

    try:
        openrouter_result = openai_chat_completion(
            "https://openrouter.ai/api/v1/chat/completions",
            request=openrouter_request,
            headers=headers,
            timeout=PROCESS_TIMEOUT,
        )
        if stream:
            return JaiResult(200, "", stream=openrouter_result)

    except httpx2.TimeoutException:
        track_stats("openrouter.time_out")
        return JaiResult(504, "Gateway Timeout")
    except httpx2.HTTPStatusError as e:
        message = "Error from OpenRouter"
        extras = ""

        response_json = safe_response_json(e.response)
        if isinstance(response_json, dict) and isinstance(
            error := response_json.get("error"), dict
        ):
            if error_code := error.get("code"):
                message += f" ({error_code})"
            if error_message := error.get("message"):
                message += f": {error_message}"
            if error_metadata := error.get("metadata"):
                if isinstance(error_metadata, dict):
                    extras = "OpenRouter returned additional error metadata."
                else:
                    extras = "OpenRouter returned additional error metadata."
        else:
            xlog(user, f"{message} (HTTP {e.response.status_code}; response body omitted)")
            extras = "Upstream response details omitted."

        if e.response.is_client_error:
            track_stats("openrouter.failed.client")
        elif e.response.is_server_error:
            track_stats("openrouter.failed.server")
        else:
            track_stats("openrouter.failed.unknown")

        message = redact_secret_text(message, api_key)
        extras = redact_secret_text(extras, api_key) if extras else ""
        return JaiResult(
            e.response.status_code,
            message,
            extras=extras,
            metadata=JaiResultMetadata(api_key_valid=False if e.response.status_code == 401 else None),
        )
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"OpenRouter request failed: {type(e).__name__}")
        track_stats("openrouter.failed.exception")
        return JaiResult(502, "Unhandled exception from OpenRouter.")

    if not isinstance(openrouter_result, dict):
        xlog(
            user,
            "Invalid response shape from OpenRouter: "
            f"{type(openrouter_result).__name__}",
        )
        track_stats("openrouter.failed.anomalous")
        return JaiResult(502, "Invalid response from OpenRouter.")

    if isinstance(error := openrouter_result.get("error"), dict) and error:
        message = "Error from OpenRouter"
        if error_code := error.get("code"):
            message += f" ({error_code})"
        if error_message := error.get("message"):
            message += f": {error_message}"
        xlog(user, "OpenRouter returned an error object with HTTP 2xx")
        track_stats("openrouter.failed.anomalous")
        return JaiResult(502, message)

    reasoning = None
    reasoning_details = None
    tool_calls = None
    finish_reason = None
    try:
        choice = openrouter_result["choices"][0]
        message = choice["message"]
        text = extract_text_content(message.get("content"))
        reasoning_value = message.get("reasoning")
        reasoning = reasoning_value if isinstance(reasoning_value, str) else None
        reasoning_details = message.get("reasoning_details")
        calls = message.get("tool_calls")
        tool_calls = calls if isinstance(calls, list) else None
        finish_reason = normalize_finish_reason(choice.get("finish_reason"))
    except (KeyError, IndexError, TypeError):
        text = ""

    metadata = JaiResultMetadata(api_key_valid=True)
    if usage := openrouter_result.get("usage"):
        metadata.token_usage = JaiResultTokenUsage(
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            total_tokens=usage.get("total_tokens"),
        )

    if not text and not tool_calls and not reasoning:
        # Rejection?
        xlog(user, "OpenRouter returned no visible text or tool call")
        track_stats("openrouter.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("openrouter.succeeded")
    return JaiResult(
        200, text, metadata=metadata,
        reasoning=reasoning, reasoning_details=reasoning_details,
        finish_reason=finish_reason, tool_calls=tool_calls,
    )
