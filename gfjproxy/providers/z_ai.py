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
    extract_openai_choice,
    extract_openai_usage,
    normalize_finish_reason,
    message_payloads,
)


def z_ai_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around Z.AI's Chat Completions API.
    API keys must be prefixed with "z_ai/" to help the handlers distinguish them,
    as official Z.AI's API keys don't have any prefix.

    User paramater is only used for logging."""

    stream = bool((settings or {}).get("stream", False))

    z_ai_request = {
        "model": model,
        "stream": stream,
        "messages": message_payloads(messages),
    }

    # Z.AI's current OpenAI-compatible API supports these sampling controls
    # for current GLM models. Parameters are forwarded unchanged below.

    for key, value in (settings or {}).items():
        if key == "temperature":
            z_ai_request["temperature"] = value
        elif key == "max_tokens":
            z_ai_request["max_tokens"] = value
        elif key == "top_k":
            z_ai_request["top_k"] = value
        elif key == "top_p":
            z_ai_request["top_p"] = value
        elif key == "frequency_penalty":
            z_ai_request["frequency_penalty"] = value
        elif key == "repetition_penalty":
            # Preserve JanitorAI's historical setting mapping.
            z_ai_request["presence_penalty"] = value

    apply_openai_optional_params(z_ai_request, settings, provider="z_ai")

    try:
        z_ai_result = openai_chat_completion(
            "https://api.z.ai/api/paas/v4/chat/completions",
            request=z_ai_request,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=PROCESS_TIMEOUT,
        )
        if stream:
            return JaiResult(200, "", stream=z_ai_result)

    except httpx2.TimeoutException:
        track_stats("z_ai.time_out")
        return JaiResult(504, "Gateway Timeout")
    except httpx2.HTTPStatusError as e:
        message = "Error from Z.AI"

        response_json = safe_response_json(e.response)
        error = response_json.get("error") if isinstance(response_json, dict) else None
        if isinstance(error, dict):
            if error_code := error.get("code"):
                message += f" ({error_code})"
            if error_message := error.get("message"):
                message += f": {error_message}"
        else:
            xlog(user, f"{message} (HTTP {e.response.status_code}; response body omitted)")

        if e.response.is_client_error:
            track_stats("z_ai.failed.client")
        elif e.response.is_server_error:
            track_stats("z_ai.failed.server")
        else:
            track_stats("z_ai.failed.unknown")

        message = redact_secret_text(message, api_key)
        return JaiResult(e.response.status_code, message, metadata=JaiResultMetadata(api_key_valid=False if e.response.status_code == 401 else None))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Provider request failed: {type(e).__name__}")
        track_stats("z_ai.failed.exception")
        return JaiResult(502, "Unhandled exception from Z.AI.")

    if not isinstance(z_ai_result, dict):
        xlog(user, f"Invalid response shape from Z.AI: {type(z_ai_result).__name__}")
        track_stats("z_ai.rejected")
        return JaiResult(502, "Invalid response from Z.AI.")

    fields = extract_openai_choice(z_ai_result)
    text = fields["text"]
    metadata = JaiResultMetadata(api_key_valid=True)
    if usage := extract_openai_usage(z_ai_result):
        metadata.token_usage = JaiResultTokenUsage(**usage)

    reasoning = fields["reasoning"]
    reasoning_details = fields["reasoning_details"]
    tool_calls = fields["tool_calls"]
    finish_reason = normalize_finish_reason(fields["finish_reason"])
    if not text and not tool_calls and not reasoning:
        xlog(user, "Z.AI response had no visible content, reasoning, or tool calls")
        track_stats("z_ai.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("z_ai.succeeded")
    return JaiResult(
        200,
        text,
        metadata=metadata,
        reasoning=reasoning,
        reasoning_details=reasoning_details,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
    )
