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


def cerebras_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around Cerebras' Chat Completions API.

    User paramater is only used for logging."""

    stream = bool((settings or {}).get("stream", False))

    cerebras_request = {
        "model": model,
        "stream": stream,
        "messages": message_payloads(messages),
    }

    # As of April 6, 2026, Cerebras does not support top_k
    # Pass the value(s) anyway and let the user get a relevant error

    for key, value in (settings or {}).items():
        if key == "temperature":
            cerebras_request["temperature"] = value
        elif key == "max_tokens":
            cerebras_request["max_completion_tokens"] = value
        elif key == "top_k":
            cerebras_request["top_k"] = value
        elif key == "top_p":
            cerebras_request["top_p"] = value
        elif key == "frequency_penalty":
            cerebras_request["frequency_penalty"] = value
        elif key == "repetition_penalty":
            # Preserve JanitorAI's historical setting mapping.
            cerebras_request["presence_penalty"] = value

    apply_openai_optional_params(cerebras_request, settings, provider="cerebras")

    try:
        cerebras_result = openai_chat_completion(
            "https://api.cerebras.ai/v1/chat/completions",
            request=cerebras_request,
            headers={"Authorization": f"Bearer {api_key.removeprefix('cerebras/')}"},
            timeout=PROCESS_TIMEOUT,
        )
        if stream:
            return JaiResult(200, "", stream=cerebras_result)

    except httpx2.TimeoutException:
        track_stats("cerebras.time_out")
        return JaiResult(504, "Gateway Timeout")
    except httpx2.HTTPStatusError as e:
        message = "Error from Cerebras"

        error = safe_response_json(e.response)
        if isinstance(error, dict) and error:
            if isinstance(error.get("error"), dict):
                error = error["error"]

            if error_code := error.get("code"):
                message += f" ({error_code})"
            if error_message := error.get("message"):
                message += f": {error_message}"
        else:
            xlog(user, f"{message} (HTTP {e.response.status_code}; response body omitted)")

        if e.response.is_client_error:
            track_stats("cerebras.failed.client")
        elif e.response.is_server_error:
            track_stats("cerebras.failed.server")
        else:
            track_stats("cerebras.failed.unknown")

        message = redact_secret_text(message, api_key)
        return JaiResult(e.response.status_code, message, metadata=JaiResultMetadata(api_key_valid=False if e.response.status_code == 401 else None))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Provider request failed: {type(e).__name__}")
        track_stats("cerebras.failed.exception")
        return JaiResult(502, "Unhandled exception from Cerebras.")

    if not isinstance(cerebras_result, dict):
        xlog(user, f"Invalid response shape from Cerebras: {type(cerebras_result).__name__}")
        track_stats("cerebras.rejected")
        return JaiResult(502, "Invalid response from Cerebras.")

    fields = extract_openai_choice(cerebras_result)
    text = fields["text"]
    metadata = JaiResultMetadata(api_key_valid=True)
    if usage := extract_openai_usage(cerebras_result):
        metadata.token_usage = JaiResultTokenUsage(**usage)

    reasoning = fields["reasoning"]
    reasoning_details = fields["reasoning_details"]
    tool_calls = fields["tool_calls"]
    finish_reason = normalize_finish_reason(fields["finish_reason"])
    if not text and not tool_calls and not reasoning:
        xlog(user, "Cerebras response had no visible content, reasoning, or tool calls")
        track_stats("cerebras.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("cerebras.succeeded")
    return JaiResult(
        200,
        text,
        metadata=metadata,
        reasoning=reasoning,
        reasoning_details=reasoning_details,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
    )

