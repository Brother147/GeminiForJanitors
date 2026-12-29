from typing import Any

import httpx2

from .._globals import PROCESS_TIMEOUT
from ..logging import xlog
from ..models import JaiMessage, JaiResult, JaiResultMetadata, JaiResultTokenUsage
from ..statistics import track_stats
from ..streaming import openai_chat_completion
from ..utils import redact_secret_text, safe_response_json
from ..xuiduser import XUID
from .openai_compat import (
    apply_openai_optional_params,
    deepseek_reasoning_params,
    extract_openai_choice,
    extract_openai_usage,
    normalize_finish_reason,
    message_payloads,
)


def deepseek_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around DeepSeek's Chat Completions API.

    User paramater is only used for logging."""

    stream = bool((settings or {}).get("stream", False))

    deepseek_request = {
        "model": model,
        "stream": stream,
        "messages": message_payloads(messages),
    }

    for key, value in (settings or {}).items():
        if key == "temperature":
            deepseek_request["temperature"] = value
        elif key == "max_tokens":
            deepseek_request["max_tokens"] = value
        elif key == "top_p":
            deepseek_request["top_p"] = value
        elif key == "frequency_penalty":
            deepseek_request["frequency_penalty"] = value
        elif key == "repetition_penalty":
            # Preserve JanitorAI's historical setting mapping.
            deepseek_request["presence_penalty"] = value

    apply_openai_optional_params(deepseek_request, settings, provider="deepseek")
    deepseek_request.pop("reasoning", None)
    deepseek_request.update(deepseek_reasoning_params(settings))

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        deepseek_result = openai_chat_completion(
            "https://api.deepseek.com/chat/completions",
            request=deepseek_request,
            headers=headers,
            timeout=PROCESS_TIMEOUT,
        )
        if stream:
            return JaiResult(200, "", stream=deepseek_result)

    except httpx2.TimeoutException:
        track_stats("deepseek.time_out")
        return JaiResult(504, "Gateway Timeout")
    except httpx2.HTTPStatusError as e:
        message = "Error from DeepSeek"
        extras = ""

        error = safe_response_json(e.response)
        if isinstance(error, dict) and error:
            if "error" in error:
                error = error["error"]
            if error_code := error.get("code"):
                message += f" ({error_code})"
            if error_message := error.get("message"):
                message += f": {error_message}"
        else:
            xlog(user, f"{message} (HTTP {e.response.status_code}; response body omitted)")

        if e.response.is_client_error:
            track_stats("deepseek.failed.client")
        elif e.response.is_server_error:
            track_stats("deepseek.failed.server")
        else:
            track_stats("deepseek.failed.unknown")

        message = redact_secret_text(message, api_key)
        extras = redact_secret_text(extras, api_key) if extras else ""
        return JaiResult(e.response.status_code, message, extras=extras, metadata=JaiResultMetadata(api_key_valid=False if e.response.status_code == 401 else None))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Provider request failed: {type(e).__name__}")
        track_stats("deepseek.failed.exception")
        return JaiResult(502, "Unhandled exception from DeepSeek.")

    if not isinstance(deepseek_result, dict):
        xlog(
            user,
            f"Invalid response shape from DeepSeek: {type(deepseek_result).__name__}",
        )
        track_stats("deepseek.rejected")
        return JaiResult(502, "Invalid response from DeepSeek.")

    fields = extract_openai_choice(deepseek_result)
    text = fields["text"]
    metadata = JaiResultMetadata(api_key_valid=True)
    if usage := extract_openai_usage(deepseek_result):
        metadata.token_usage = JaiResultTokenUsage(**usage)

    reasoning = fields["reasoning"]
    reasoning_details = fields["reasoning_details"]
    tool_calls = fields["tool_calls"]
    finish_reason = normalize_finish_reason(fields["finish_reason"])
    if not text and not tool_calls and not reasoning:
        xlog(user, "DeepSeek response had no visible content, reasoning, or tool calls")
        track_stats("deepseek.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("deepseek.succeeded")
    return JaiResult(
        200,
        text,
        metadata=metadata,
        reasoning=reasoning,
        reasoning_details=reasoning_details,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
    )

