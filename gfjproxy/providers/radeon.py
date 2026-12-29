from typing import Any

import httpx2

from .._globals import PROCESS_TIMEOUT
from ..logging import xlog
from ..models import JaiMessage, JaiResult, JaiResultMetadata, JaiResultTokenUsage
from ..statistics import track_stats
from ..streaming import openai_chat_completion
from ..xuiduser import XUID
from .openai_compat import (
    apply_openai_optional_params,
    extract_text_content,
    get_reasoning_effort,
    merge_extra_body,
    message_payloads,
    radeon_message_payloads,
    normalize_finish_reason,
)

RADEON_CHAT_COMPLETIONS_URL = (
    "https://developer.amd.com.cn/radeon/api/v1/chat/completions"
)


def _redact_api_key(value: str, api_key: str) -> str:
    return value.replace(api_key, "[REDACTED]") if api_key else value


def _log(user: XUID | str | None, message: str) -> None:
    """Log with a valid XUID while keeping provider tests/callers robust."""
    xlog(user if isinstance(user, XUID) else None, message)


def _extract_error(
    user: XUID, response: httpx2.Response, api_key: str
) -> tuple[str, str]:
    """Extract a useful AMD error message without exposing credentials."""
    message = "Error from AMD Radeon Cloud"
    extras = ""

    try:
        error = response.json()
    except Exception:  # ruff: ignore[BLE001]
        body = _redact_api_key(response.text, api_key)
        if body:
            message += f": {body}"
        return message, extras

    if isinstance(error, dict):
        detail = error.get("detail")
        if isinstance(error.get("error"), dict):
            error = error["error"]
        elif isinstance(detail, dict) and isinstance(detail.get("error"), dict):
            error = detail["error"]
        elif isinstance(detail, str):
            message += f": {_redact_api_key(detail, api_key)}"
            error = None

        if isinstance(error, dict):
            if error_code := error.get("code"):
                message += f" ({error_code})"
            if error_message := error.get("message"):
                message += f": {_redact_api_key(str(error_message), api_key)}"
            if error_type := error.get("type"):
                extras = (
                    "AMD Radeon Cloud error type: "
                    f"{_redact_api_key(str(error_type), api_key)}"
                )

    if message == "Error from AMD Radeon Cloud":
        _log(user, f"{message} (HTTP {response.status_code}; response body omitted)")

    return message, extras


def _radeon_reasoning_params(model: str, settings: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize Janitor/OpenAI reasoning controls to Radeon Chat Completions."""
    source = merge_extra_body(settings)
    effort = get_reasoning_effort(source)
    model_id = model.lower()

    # These models use the vLLM template flag rather than verified reasoning tiers.
    if any(marker in model_id for marker in ("gemma-4-31b-it", "minicpm-v-4.7")):
        template = source.get("chat_template_kwargs")
        result = dict(template) if isinstance(template, dict) else {}
        if effort is not None:
            result["enable_thinking"] = effort != "none"
        return {"chat_template_kwargs": result} if result else {}

    if effort is None:
        return {}

    full_tiers = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
    if "qwen3.8-27b" in model_id:
        allowed = {"low", "medium", "xhigh"}
    elif "glm-5.3-flash" in model_id:
        allowed = {"low", "medium", "high"}
    elif "hy4.1-flash" in model_id:
        allowed = {"none", "medium", "high", "xhigh", "max"}
    else:
        allowed = full_tiers

    aliases = {"off": "none", "extra_high": "xhigh"}
    effort = aliases.get(effort, effort)
    if effort not in allowed:
        order = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
        desired = order.index(effort) if effort in order else order.index("medium")
        lower = [level for level in order if level in allowed and order.index(level) <= desired]
        effort = lower[-1] if lower else min(allowed, key=order.index)

    return {"reasoning_effort": effort}


def radeon_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around AMD Radeon Cloud's OpenAI-compatible Chat Completions API.

    The model is supplied by JanitorAI using the normal provider/model syntax,
    e.g. ``radeon/DeepSeek-V4-Flash``. The request reaches AMD with the model
    name after the provider prefix, matching the Groq provider's architecture.
    """

    stream = bool((settings or {}).get("stream", False))

    radeon_request = {
        "model": model,
        "stream": stream,
        "messages": radeon_message_payloads(messages),
    }

    for key, value in (settings or {}).items():
        if key == "temperature":
            radeon_request["temperature"] = value
        elif key == "max_tokens":
            radeon_request["max_tokens"] = value
        elif key == "top_p":
            radeon_request["top_p"] = value
        elif key == "frequency_penalty":
            # Radeon Cloud documents frequency_penalty on /v1/chat/completions.
            radeon_request["frequency_penalty"] = value
        elif key == "presence_penalty":
            radeon_request["presence_penalty"] = value
        elif key == "repetition_penalty":
            # AMD Radeon Cloud does not document repetition_penalty.
            # Do not translate it to presence_penalty: they are not equivalent.
            continue

    apply_openai_optional_params(radeon_request, settings, provider="radeon")
    # Radeon rejects Anthropic-style `thinking` and `reasoning.enabled`. Its
    # supported control is reasoning_effort (or reasoning.effort); send only one.
    radeon_request.pop("thinking", None)
    radeon_request.pop("thinking_config", None)
    radeon_request.pop("thinkingConfig", None)
    radeon_request.pop("reasoning", None)
    radeon_request.pop("reasoning_effort", None)
    radeon_request.update(_radeon_reasoning_params(model, settings))

    headers = {
        "Authorization": f"Bearer {api_key.removeprefix('radeon/').strip()}",
        "Content-Type": "application/json",
    }

    try:
        radeon_result = openai_chat_completion(
            RADEON_CHAT_COMPLETIONS_URL,
            request=radeon_request,
            headers=headers,
            timeout=PROCESS_TIMEOUT,
        )
        if stream:
            return JaiResult(200, "", stream=radeon_result)

    except httpx2.TimeoutException:
        track_stats("radeon.time_out")
        return JaiResult(504, "Gateway Timeout")
    except httpx2.HTTPStatusError as e:
        message, extras = _extract_error(user, e.response, api_key)

        if e.response.is_client_error:
            track_stats("radeon.failed.client")
        elif e.response.is_server_error:
            track_stats("radeon.failed.server")
        else:
            track_stats("radeon.failed.unknown")

        return JaiResult(e.response.status_code, message, extras=extras)
    except ValueError as e:
        _log(user, f"AMD Radeon request failed: {type(e).__name__}")
        track_stats("radeon.failed.invalid_response")
        return JaiResult(502, "Invalid response from AMD Radeon Cloud.")
    except Exception as e:  # ruff: ignore[BLE001]
        _log(user, f"AMD Radeon request failed: {type(e).__name__}")
        track_stats("radeon.failed.exception")
        return JaiResult(502, "Unhandled exception from AMD Radeon Cloud.")

    if not isinstance(radeon_result, dict):
        _log(
            user,
            "Unexpected AMD response shape; body omitted",
        )
        track_stats("radeon.failed.invalid_response")
        return JaiResult(502, "Invalid response from AMD Radeon Cloud.")

    metadata = JaiResultMetadata(api_key_valid=True)
    usage = radeon_result.get("usage")
    if isinstance(usage, dict):
        reasoning_tokens = usage.get("reasoning_tokens")
        if reasoning_tokens is None and isinstance(
            completion_details := usage.get("completion_tokens_details"), dict
        ):
            reasoning_tokens = completion_details.get("reasoning_tokens")

        metadata.token_usage = JaiResultTokenUsage(
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            reasoning_tokens=reasoning_tokens,
            total_tokens=usage.get("total_tokens"),
        )

    choices = radeon_result.get("choices")
    if not isinstance(choices, list):
        _log(
            user,
            "Unexpected AMD response choices shape; body omitted",
        )
        track_stats("radeon.failed.invalid_response")
        return JaiResult(
            502, "Invalid response from AMD Radeon Cloud.", metadata=metadata
        )

    reasoning = None
    reasoning_details = None
    tool_calls = None
    finish_reason = None
    if not choices:
        text = ""
    else:
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            text = ""
        else:
            message = first_choice.get("message")
            finish_reason = normalize_finish_reason(first_choice.get("finish_reason"))
            if not isinstance(message, dict):
                text = ""
            else:
                text = extract_text_content(message.get("content"))
                reasoning_value = message.get("reasoning")
                if not isinstance(reasoning_value, str):
                    reasoning_value = message.get("reasoning_content")
                reasoning = reasoning_value if isinstance(reasoning_value, str) else None
                reasoning_details = message.get("reasoning_details")
                tool_calls_value = message.get("tool_calls")
                tool_calls = tool_calls_value if isinstance(tool_calls_value, list) else None

    if not text and not tool_calls and not reasoning:
        _log(user, "AMD Radeon returned no visible content, reasoning, or tool calls")
        track_stats("radeon.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("radeon.succeeded")
    return JaiResult(
        200, text, metadata=metadata,
        reasoning=reasoning, reasoning_details=reasoning_details,
        finish_reason=finish_reason, tool_calls=tool_calls,
    )
