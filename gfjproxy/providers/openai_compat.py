"""Shared helpers for preserving OpenAI-compatible JanitorAI parameters."""

from typing import Any

from ..models import JaiMessage

# Common Chat Completions request options that can legitimately be supplied by
# JanitorAI or a compatible frontend. Provider adapters may still reject options
# not supported by their upstream model; this list prevents internal proxy state
# and arbitrary unknown keys from being leaked to external APIs.
OPENAI_OPTIONAL_PARAMS = frozenset(
    {
        "stop",
        "n",
        "seed",
        "presence_penalty",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "response_format",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "stream_options",
        "user",
        "service_tier",
        "metadata",
        "verbosity",
        "prediction",
        "modalities",
        "audio",
        "web_search_options",
        "top_a",
        "max_completion_tokens",
        "max_output_tokens",
        "typical_p",
        "min_p",
        "min_tokens",
        "reasoning_effort",
        "reasoningEffort",
        "reasoning_budget",
        "reasoning_summary",
        "reasoningLevel",
        "thinking_level",
        "thinkingLevel",
        "thinking_mode",
        "thinking_budget_tokens",
        "thinkingBudget",
        "enable_thinking",
        "reasoning",
        "thinking",
        "thinking_config",
        "thinkingConfig",
        "include_reasoning",
        "include_thoughts",
        "chat_template_kwargs",
    }
)

RADEON_OPTIONAL_PARAMS = frozenset(
    {
        "response_format",
        "presence_penalty",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "reasoning_effort",
        "reasoning",
        "chat_template_kwargs",
    }
)

PROVIDER_OPTIONAL_PARAMS = {
    # Keep these lists conservative: an OpenAI-compatible endpoint can still
    # reject options that its own model/backend does not implement.
    "deepseek": frozenset({
        "stop", "response_format", "tools", "tool_choice", "parallel_tool_calls",
        "reasoning_effort", "thinking", "thinking_config", "thinkingConfig",
    }),
    "groq": frozenset({
        "stop", "seed", "response_format", "tools", "tool_choice",
        "parallel_tool_calls", "reasoning_effort", "reasoning_format",
        "include_reasoning", "stream_options",
    }),
    "cerebras": frozenset({
        "stop", "seed", "response_format", "tools", "tool_choice",
        "parallel_tool_calls", "stream_options",
    }),
    "nvidia": frozenset({
        "stop", "seed", "response_format", "tools", "tool_choice",
        "parallel_tool_calls", "stream_options", "chat_template_kwargs",
        "reasoning_effort", "reasoning", "top_k", "repetition_penalty",
    }),
    "z_ai": frozenset({
        "stop", "seed", "response_format", "tools", "tool_choice",
        "parallel_tool_calls", "stream_options", "thinking",
        "thinking_config", "thinkingConfig", "reasoning_effort",
        "reasoning", "top_k",
    }),
}

OPENROUTER_OPTIONAL_PARAMS = frozenset(
    {
        "provider",
        "route",
        "transforms",
        "models",
        "plugins",
        "session_id",
        "prompt_cache_key",
        "prompt_cache_options",
    }
)


def merge_extra_body(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Flatten raw-HTTP ``extra_body`` parameters into a shallow settings copy."""
    if not settings:
        return {}
    source = dict(settings)
    extra_body = source.pop("extra_body", None)
    if isinstance(extra_body, dict):
        for key, value in extra_body.items():
            source.setdefault(key, value)
    return source


def message_payloads(messages: list[JaiMessage]) -> list[dict[str, Any]]:
    """Serialize messages without dropping tool, name, image, or other fields."""
    return [message.to_payload() for message in messages]


def apply_openai_optional_params(
    payload: dict[str, Any],
    settings: dict[str, Any] | None,
    *,
    provider: str = "openai",
) -> dict[str, Any]:
    """Copy standard/provider-specific options into a raw HTTP chat request.

    Some OpenAI SDK clients express non-standard request fields through
    ``extra_body``. JanitorAI talks to this proxy over raw HTTP, so flatten that
    object instead of sending the SDK-only wrapper upstream. Unknown fields are
    retained at the intake layer but only provider-recognized options are sent
    to built-in providers, avoiding avoidable upstream 400 responses.
    """
    if not settings:
        return payload

    allowed = PROVIDER_OPTIONAL_PARAMS.get(provider, OPENAI_OPTIONAL_PARAMS)
    if provider == "openrouter":
        allowed = OPENAI_OPTIONAL_PARAMS | OPENROUTER_OPTIONAL_PARAMS
    elif provider == "radeon":
        allowed = RADEON_OPTIONAL_PARAMS

    source = merge_extra_body(settings)

    for key in allowed:
        if key in source and key not in payload:
            payload[key] = source[key]

    # NVIDIA's GLM adapter sets a safe default for this object. Merge caller
    # values instead of silently discarding them or replacing that default.
    caller_template = source.get("chat_template_kwargs")
    if isinstance(caller_template, dict) and isinstance(
        payload.get("chat_template_kwargs"), dict
    ):
        payload["chat_template_kwargs"] = {
            **payload["chat_template_kwargs"],
            **caller_template,
        }

    # JanitorAI's OpenRouter mode uses ``thinking`` to toggle reasoning and
    # ``reasoning_effort`` / ``reasoning`` to select a level. Normalize to one
    # canonical OpenRouter field and never send conflicting aliases together.
    if provider == "openrouter":
        thinking = payload.pop("thinking", None)
        if isinstance(thinking, dict) and thinking.get("type") in {"enabled", "disabled"}:
            explicit_effort = payload.pop("reasoning_effort", None)
            current = payload.get("reasoning")
            current_options = dict(current) if isinstance(current, dict) else {}
            if thinking.get("type") == "disabled":
                current_options["effort"] = "none"
                payload["reasoning"] = current_options
            else:
                if isinstance(current, dict):
                    explicit_effort = current.get("effort", explicit_effort)
                if not isinstance(explicit_effort, str):
                    explicit_effort = "high"
                normalized = explicit_effort.strip().lower().replace(" ", "_").replace("-", "_")
                current_options["effort"] = {
                    "off": "none", "extra_high": "xhigh"
                }.get(normalized, normalized)
                payload["reasoning"] = current_options
        else:
            reasoning = payload.get("reasoning")
            if isinstance(reasoning, str):
                effort = reasoning.strip().lower().replace(" ", "_").replace("-", "_")
                payload["reasoning"] = {
                    "effort": {"off": "none", "extra_high": "xhigh"}.get(effort, effort)
                }
                reasoning = payload["reasoning"]
            if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
                effort = reasoning["effort"].strip().lower().replace(" ", "_").replace("-", "_")
                reasoning["effort"] = {"off": "none", "extra_high": "xhigh"}.get(effort, effort)
                payload.pop("reasoning_effort", None)
            elif isinstance(payload.get("reasoning_effort"), str):
                effort = payload["reasoning_effort"].strip().lower().replace(" ", "_").replace("-", "_")
                payload["reasoning_effort"] = {"off": "none", "extra_high": "xhigh"}.get(effort, effort)

    return payload


def get_reasoning_effort(settings: dict[str, Any] | None) -> str | None:
    """Read reasoning effort from Janitor, OpenAI, or OpenRouter request shapes."""
    if not settings:
        return None

    source = merge_extra_body(settings)

    effort = (
        source.get("reasoning_effort")
        or source.get("reasoningEffort")
        or source.get("reasoningLevel")
        or source.get("thinking_level")
        or source.get("thinkingLevel")
    )
    if isinstance(effort, str):
        normalized = effort.strip().lower().replace(" ", "_").replace("-", "_")
        return {"off": "none", "extra_high": "xhigh"}.get(normalized, normalized)

    reasoning = source.get("reasoning")
    if reasoning is None:
        reasoning = source.get("reasoningConfig")
    if isinstance(reasoning, str):
        normalized = reasoning.strip().lower().replace(" ", "_").replace("-", "_")
        return {"off": "none", "extra_high": "xhigh"}.get(normalized, normalized)
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort") or reasoning.get("level")
        if isinstance(effort, str):
            normalized = effort.strip().lower().replace(" ", "_").replace("-", "_")
            return {"off": "none", "extra_high": "xhigh"}.get(normalized, normalized)

    thinking = source.get("thinking")
    if thinking is None:
        thinking = source.get("thinkingConfig") or source.get("thinking_config")
    if isinstance(thinking, dict):
        if thinking.get("type") == "disabled":
            return "none"
        if thinking.get("type") == "enabled":
            return "high"
        level = thinking.get("thinkingLevel") or thinking.get("level")
        if isinstance(level, str):
            normalized = level.strip().lower().replace(" ", "_").replace("-", "_")
            return {"off": "none", "extra_high": "xhigh"}.get(
                normalized, normalized
            )

    return None


def deepseek_reasoning_params(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Translate Janitor reasoning controls to DeepSeek's Chat Completions API."""
    if not settings:
        return {}

    source = merge_extra_body(settings)

    result: dict[str, Any] = {}
    thinking = source.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") in {"enabled", "disabled"}:
        thinking_type = thinking["type"]
        result["thinking"] = {"type": thinking_type}

    effort = get_reasoning_effort(source)
    if effort is not None:
        effort_map = {
            "none": "none",
            "minimal": "low",
            "low": "low",
            "medium": "high",
            "high": "high",
            "xhigh": "high",
            "max": "max",
        }
        mapped_effort = effort_map.get(effort, effort)
        thinking_type = result.get("thinking", {}).get("type")
        if thinking_type == "disabled":
            mapped_effort = "none"
        elif thinking_type == "enabled" and mapped_effort == "none":
            mapped_effort = "high"
        result["reasoning_effort"] = mapped_effort
        if "thinking" not in result:
            result["thinking"] = {
                "type": "disabled" if mapped_effort == "none" else "enabled"
            }

    return result


def gemini_thinking_config(
    model: str, settings: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Translate Janitor's levels to model-valid Gemini thinking settings.

    Gemini 2.5 uses a numeric thinking budget; Gemini 3+ uses discrete levels.
    Gemini 3+ cannot turn thinking fully off. Unsupported levels are clamped to
    the closest supported level for the specific model family.
    """
    effort = get_reasoning_effort(settings)
    if effort is None:
        return None

    model_id = model.lower()
    if "gemini-2.5" in model_id:
        if "pro" in model_id:
            # Gemini 2.5 Pro cannot disable thinking; its minimum budget is 128.
            budget_map = {
                "none": 128,
                "minimal": 128,
                "low": 2048,
                "medium": 8192,
                "high": 16384,
                "xhigh": 32768,
                "max": 32768,
            }
        elif "flash-lite" in model_id:
            budget_map = {
                "none": 0,
                "minimal": 512,
                "low": 2048,
                "medium": 8192,
                "high": 16384,
                "xhigh": 24576,
                "max": 24576,
            }
        else:
            budget_map = {
                "none": 0,
                "minimal": 1,
                "low": 2048,
                "medium": 8192,
                "high": 16384,
                "xhigh": 24576,
                "max": 24576,
            }
        return {"thinkingBudget": budget_map.get(effort, 8192)}

    if any(marker in model_id for marker in ("gemini-3", "gemini-4")):
        # Model families have different supported levels. In particular, Gemini
        # 4 does not support MINIMAL; only Neon and Hydrogen accept XHIGH.
        if "gemini-4" in model_id:
            supported = ["LOW", "MEDIUM", "HIGH"]
            if "neon" in model_id or "hydrogen" in model_id:
                supported.append("XHIGH")
        elif (
            "gemini-3.8" in model_id
            or "gemini-3.7" in model_id
            or "gemini-3.1-pro" in model_id
        ):
            supported = ["LOW", "MEDIUM", "HIGH"]
        elif any(
            marker in model_id
            for marker in ("gemini-3.1-flash-lite-image", "gemini-3.1-flash-image")
        ):
            supported = ["MINIMAL", "HIGH"]
        elif "gemini-3-pro-image" in model_id:
            supported = ["HIGH"]
        else:
            supported = ["MINIMAL", "LOW", "MEDIUM", "HIGH"]

        desired = {
            "none": "MINIMAL",
            "minimal": "MINIMAL",
            "low": "LOW",
            "medium": "MEDIUM",
            "high": "HIGH",
            "xhigh": "XHIGH",
            "max": "XHIGH",
        }.get(effort, "HIGH")

        order = ["MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"]
        if desired not in supported:
            # Clamp an unsupported level down to the nearest supported level.
            desired_index = order.index(desired)
            lower = [
                level for level in supported if order.index(level) <= desired_index
            ]
            desired = lower[-1] if lower else supported[0]
        return {"thinkingLevel": desired}

    return None


def gemini_parts(content: Any) -> list[dict[str, Any]]:
    """Convert text/base64-image content to Gemini Part objects.

    Unsupported multimodal parts fail explicitly instead of disappearing from
    the prompt. Remote URLs are never fetched by this proxy (avoids SSRF).
    """
    import base64
    import binascii
    import re

    if isinstance(content, str):
        return [{"text": content}] if content else []
    if content is None:
        return []
    if not isinstance(content, list):
        raise ValueError("Gemini accepts text or an array of supported content parts.")

    parts: list[dict[str, Any]] = []
    allowed_image_mimes = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    for index, item in enumerate(content):
        if not isinstance(item, dict):
            raise ValueError(f"Unsupported Gemini content part at index {index}.")
        item_type = item.get("type")
        if item_type == "text":
            text = item.get("text")
            if not isinstance(text, str):
                raise ValueError(f"Invalid text content part at index {index}.")
            parts.append({"text": text})
            continue
        if item_type == "image_url":
            image = item.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str):
                raise ValueError(f"Invalid image URL content part at index {index}.")
            if not url.startswith("data:"):
                raise ValueError(
                    "Gemini through this proxy accepts uploaded base64 images, not remote image URLs. "
                    "Upload the image through JanitorAI instead."
                )
            match = re.fullmatch(r"data:([^;,]+);base64,([A-Za-z0-9+/=]+)", url, re.DOTALL)
            if not match:
                raise ValueError(f"Invalid base64 image data at index {index}.")
            mime_type, encoded = match.groups()
            if mime_type.lower() not in allowed_image_mimes:
                raise ValueError(f"Unsupported image MIME type: {mime_type}.")
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ValueError(f"Invalid base64 image data at index {index}.") from exc
            if not decoded or len(decoded) > 20 * 1024 * 1024:
                raise ValueError("Gemini image uploads must be between 1 byte and 20 MiB.")
            parts.append({"inlineData": {"mimeType": mime_type.lower(), "data": encoded}})
            continue

        native_keys = {"text", "inlineData", "fileData", "functionCall", "functionResponse"}
        if any(key in item for key in native_keys):
            parts.append(item)
            continue
        raise ValueError(f"Unsupported Gemini content part type at index {index}: {item_type!r}.")

    return parts


def radeon_message_payloads(messages: list[JaiMessage]) -> list[dict[str, Any]]:
    """Use a portable Radeon message layout: one leading system message."""
    payloads = message_payloads(messages)
    system_contents: list[Any] = []
    other_messages: list[dict[str, Any]] = []
    for payload in payloads:
        role = payload.get("role")
        if role in {"system", "developer"}:
            content = payload.get("content", "")
            if isinstance(content, list):
                system_contents.extend(content)
            elif isinstance(content, str) and content:
                system_contents.append({"type": "text", "text": content})
        else:
            if role == "function":
                payload["role"] = "tool"
            other_messages.append(payload)

    if system_contents:
        if all(isinstance(part, dict) and part.get("type") == "text" for part in system_contents):
            system_content: Any = "\n\n".join(part["text"] for part in system_contents)
        else:
            system_content = system_contents
        other_messages.insert(0, {"role": "system", "content": system_content})
    return other_messages


def extract_text_content(value: Any) -> str:
    """Extract text-only output from OpenAI-compatible content values."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        chunks: list[str] = []
        for part in value:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return "".join(chunks)
    return ""




def normalize_finish_reason(value: Any) -> str | None:
    """Map provider finish reasons to the common OpenAI-compatible vocabulary."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return {
        "stop": "stop", "end_turn": "stop", "stop_sequence": "stop",
        "completed": "stop", "length": "length", "max_tokens": "length",
        "max_token": "length", "max_tokens_reached": "length",
        "content_filter": "content_filter", "safety": "content_filter",
        "recitation": "content_filter", "blocked": "content_filter",
        "tool_calls": "tool_calls", "function_call": "tool_calls",
    }.get(normalized, normalized)


def extract_openai_choice(result: dict[str, Any]) -> dict[str, Any]:
    """Extract the first OpenAI-compatible choice without merging channels."""
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return {
            "text": "", "reasoning": None, "reasoning_details": None,
            "tool_calls": None, "finish_reason": None,
        }
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        message = {}
    reasoning = message.get("reasoning")
    if not isinstance(reasoning, str):
        reasoning = message.get("reasoning_content")
    tool_calls = message.get("tool_calls")
    return {
        "text": extract_text_content(message.get("content")),
        "reasoning": reasoning if isinstance(reasoning, str) else None,
        "reasoning_details": message.get("reasoning_details"),
        "tool_calls": tool_calls if isinstance(tool_calls, list) else None,
        "finish_reason": normalize_finish_reason(choice.get("finish_reason")),
    }


def extract_openai_usage(result: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize usage while retaining provider-specific reasoning token data."""
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None
    completion_details = usage.get("completion_tokens_details")
    if not isinstance(completion_details, dict):
        completion_details = {}
    return {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": usage.get("reasoning_tokens", completion_details.get("reasoning_tokens")),
        "total_tokens": usage.get("total_tokens"),
    }


def gemini_conversation(messages: list[JaiMessage]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Convert OpenAI/Janitor message roles to Gemini Content + systemInstruction.

    ``system`` and ``developer`` never become model turns. Tool messages are
    converted to functionResponse parts; assistant tool calls become
    functionCall parts so the provider can round-trip tool state.
    """
    import json

    contents: list[dict[str, Any]] = []
    system_parts: list[dict[str, Any]] = []

    for message in messages:
        role = message.role.lower()
        parts = gemini_parts(message.content)
        if role in {"system", "developer"}:
            system_parts.extend(parts)
            continue

        if role in {"tool", "function"}:
            tool_name = message.extra_fields.get("name")
            tool_result: Any = message.content
            if isinstance(tool_result, list):
                tool_result = extract_text_content(tool_result)
            if isinstance(tool_name, str) and tool_name:
                parts = [{"functionResponse": {"name": tool_name, "response": {"result": tool_result}}}]
            else:
                parts = [{"text": f"[Tool result] {tool_result}"}]
            contents.append({"role": "user", "parts": parts})
            continue

        gemini_role = "model" if role == "assistant" else "user"
        tool_calls = message.extra_fields.get("tool_calls")
        if role == "assistant" and isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                name = function.get("name")
                if not isinstance(name, str) or not name:
                    continue
                arguments = function.get("arguments", "{}")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError:
                        arguments = {"raw": arguments}
                if not isinstance(arguments, dict):
                    arguments = {"value": arguments}
                parts.append({"functionCall": {"name": name, "args": arguments}})
        contents.append({"role": gemini_role, "parts": parts or [{"text": ""}]})

    system_instruction = {"parts": system_parts} if system_parts else None
    return contents, system_instruction


def gemini_tool_config(settings: dict[str, Any] | None) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    """Convert supported OpenAI function declarations and tool choice to Gemini."""
    if not settings:
        return None, None
    source = merge_extra_body(settings)
    raw_tools = source.get("tools")
    declarations: list[dict[str, Any]] = []
    if isinstance(raw_tools, list):
        for item in raw_tools:
            if not isinstance(item, dict) or item.get("type") != "function":
                continue
            function = item.get("function")
            if not isinstance(function, dict):
                continue
            name = function.get("name")
            if not isinstance(name, str) or not name:
                continue
            declaration: dict[str, Any] = {"name": name}
            description = function.get("description")
            if isinstance(description, str):
                declaration["description"] = description
            parameters = function.get("parameters")
            if isinstance(parameters, dict):
                declaration["parameters"] = parameters
            declarations.append(declaration)
    gemini_tools = [{"functionDeclarations": declarations}] if declarations else None

    choice = source.get("tool_choice", "auto")
    mode = "AUTO"
    allowed: list[str] | None = None
    if choice == "none":
        mode = "NONE"
    elif choice == "required":
        mode = "ANY"
    elif isinstance(choice, dict):
        function = choice.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and name:
            mode = "ANY"
            allowed = [name]
    tool_config = None
    if gemini_tools is not None:
        function_config: dict[str, Any] = {"mode": mode}
        if allowed:
            function_config["allowedFunctionNames"] = allowed
        tool_config = {"functionCallingConfig": function_config}
    return gemini_tools, tool_config


def gemini_function_calls_to_openai(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Gemini functionCall parts into OpenAI tool_calls."""
    import json
    from uuid import uuid4

    tool_calls: list[dict[str, Any]] = []
    for part in parts:
        function_call = part.get("functionCall") if isinstance(part, dict) else None
        if not isinstance(function_call, dict):
            continue
        name = function_call.get("name")
        if not isinstance(name, str) or not name:
            continue
        arguments = function_call.get("args", {})
        tool_calls.append({
            "id": f"call_{uuid4().hex[:24]}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(arguments, ensure_ascii=False),
            },
        })
    return tool_calls

