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
    message_payloads,
    normalize_finish_reason,
)


def _simplify_error_message(message: str) -> str:
    if not message:
        return "[empty error message]"
    # Nvidia sometimes seems to send duplicated error messages in the same string
    # I.e. the first half of the string is equal to the second half, separated by a space
    half_len = len(message) // 2
    if message[half_len] == " " and message[:half_len] == message[half_len + 1 :]:
        return message[:half_len]

    # No simplifications done
    return message


def nvidia_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around Nvidia NIM API.

    User paramater is only used for logging.
    """

    if len(messages) == 1 and messages[0].role == "assistant":
        # For some models, "conversation roles must alternate user/assistant/user/assistant/"
        messages.insert(0, JaiMessage(content=".", role="user"))

    stream = bool((settings or {}).get("stream", False))

    nvidia_request = {
        "model": model,
        "stream": stream,
        "messages": message_payloads(messages),
    }

    if model.lower() in {"z-ai/glm-5.3", "z-ai/glm-5.3-flash"}:
        # NVIDIA documents GLM-5.3/5.3-Flash as reasoning models with a
        # separate reasoning_content channel. clear_thinking is recommended
        # explicitly for chat requests so prior hidden reasoning is not replayed
        # as ordinary assistant context.
        nvidia_request["chat_template_kwargs"] = {"clear_thinking": True}

    for key, value in (settings or {}).items():
        if key == "temperature":
            nvidia_request["temperature"] = value
        elif key == "max_tokens":
            nvidia_request["max_tokens"] = value
        elif key == "top_k":
            nvidia_request["top_k"] = value
        elif key == "top_p":
            nvidia_request["top_p"] = value
        elif key == "frequency_penalty":
            nvidia_request["frequency_penalty"] = value
        elif key == "repetition_penalty":
            # Preserve JanitorAI's historical setting mapping.
            nvidia_request["presence_penalty"] = value

    apply_openai_optional_params(nvidia_request, settings, provider="nvidia")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "text/event-stream",
    }

    try:
        nvidia_result = openai_chat_completion(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            request=nvidia_request,
            headers=headers,
            timeout=PROCESS_TIMEOUT,
        )
        if stream:
            return JaiResult(200, "", stream=nvidia_result)

    except httpx2.TimeoutException:
        track_stats("nvidia.time_out")
        return JaiResult(504, "Gateway Timeout")
    except httpx2.HTTPStatusError as e:
        message = "Error from Nvidia NIM"
        extras = ""
        content_type: str | None
        if content_type := e.response.headers.get("content-type"):
            if content_type.startswith("text/plain"):
                message += " (upstream response details omitted)"
            elif content_type.startswith("application/json"):
                response_json = safe_response_json(e.response)
                if isinstance(response_json, dict) and isinstance(
                    (error := response_json.get("error")), dict
                ):
                    if error_code := error.get("code"):
                        message += f" ({error_code})"
                    if error_message := error.get("message"):
                        message += f": {_simplify_error_message(str(error_message))[:2000]}"
            elif content_type.startswith("application/problem+json"):
                response_json = safe_response_json(e.response)
                if isinstance(response_json, dict) and (title := response_json.get("title")):
                    message += f" ({str(title)[:256]})"
                if detail := response_json.get("detail"):
                    message += f": {str(detail)[:2000]}"
            else:
                xlog(user, f"{message} (HTTP {e.response.status_code}; response body omitted)")
        if e.response.is_client_error:
            track_stats("nvidia.failed.client")
        elif e.response.is_server_error:
            track_stats("nvidia.failed.server")
        else:
            track_stats("nvidia.failed.unknown")

        message = redact_secret_text(message, api_key)
        extras = redact_secret_text(extras, api_key) if extras else ""
        return JaiResult(e.response.status_code, message, extras=extras, metadata=JaiResultMetadata(api_key_valid=False if e.response.status_code == 401 else None))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Provider request failed: {type(e).__name__}")
        track_stats("nvidia.failed.exception")
        return JaiResult(502, "Unhandled exception from Nvidia NIM.")

    if not isinstance(nvidia_result, dict):
        xlog(user, f"Invalid response shape from Nvidia NIM: {type(nvidia_result).__name__}")
        track_stats("nvidia.rejected")
        return JaiResult(502, "Invalid response from Nvidia NIM.")

    fields = extract_openai_choice(nvidia_result)
    text = fields["text"]
    metadata = JaiResultMetadata(api_key_valid=True)
    if usage := extract_openai_usage(nvidia_result):
        metadata.token_usage = JaiResultTokenUsage(**usage)

    reasoning = fields["reasoning"]
    reasoning_details = fields["reasoning_details"]
    tool_calls = fields["tool_calls"]
    finish_reason = normalize_finish_reason(fields["finish_reason"])
    if not text and not tool_calls and not reasoning:
        xlog(user, "Nvidia NIM response had no visible content, reasoning, or tool calls")
        track_stats("nvidia.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("nvidia.succeeded")
    return JaiResult(
        200,
        text,
        metadata=metadata,
        reasoning=reasoning,
        reasoning_details=reasoning_details,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
    )

