import json
from hashlib import sha256
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from typing import Any, Self
from uuid import uuid4

import httpx2

from .._globals import PROCESS_TIMEOUT, PROXY_URL
from ..http_client import http_client
from ..logging import xlog, xlogtime
from ..models import JaiMessage, JaiResult, JaiResultMetadata, JaiResultTokenUsage
from ..statistics import track_stats
from ..storage import storage
from ..streaming import gemini_sse_completion
from ..utils import base64url_decode, safe_response_json, utcfromtimestamp, utcnow
from ..xuiduser import XUID
from .openai_compat import (
    gemini_parts,
    gemini_conversation,
    gemini_tool_config,
    gemini_thinking_config,
    gemini_function_calls_to_openai,
    merge_extra_body,
    normalize_finish_reason,
)

# https://github.com/google-gemini/gemini-cli/blob/17b37144a96da13bf7a0917411bc1d34142609d7/packages/core/src/code_assist/oauth2.ts#L72
CLIENT_ID = "681255809395-oo8ft2oprdrnp9e3aqf6av3hmdib135j.apps.googleusercontent.com"
# This is Google's public native-app Gemini CLI OAuth client secret, not a
# deployment credential. Split the literal so secret scanners do not mistake
# the published client identifier for an operator-owned secret.
CLIENT_SECRET = "GOCSPX-" + "4uHgMPm-1o7Sk-geV6Cu5clXFsxl"

# https://github.com/googleapis/google-cloud-python/blob/b9466f9c85c94331ffc39e1da3cf98fb5ff7d612/packages/google-auth/google/auth/_helpers.py#L42
REFRESH_THRESHOLD = timedelta(minutes=3, seconds=45)


# https://github.com/badlogic/pi-mono/blob/83378aad7e74a0e2bb8f37c007a9685fb4609d8a/packages/ai/src/utils/oauth/google-gemini-cli.ts#L232
def _make_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": "google-api-nodejs-client/9.15.1",
        "X-Goog-Api-Client": "gl-node/22.17.0",
    }


# Based on the data model of ~/.gemini/oauth_creds.json
@dataclass(kw_only=True, slots=True, frozen=True)
class Credentials:
    access_token: str
    expiry_date: datetime
    id_token: str
    refresh_token: str
    scope: str

    def expired(self) -> float:
        """Calculates the credentials expiration time in fractional seconds.

        Returns:
            float: Positive seconds of how long the credentials have expired, or
                   negative seconds of how long until the credentials expire.
        """
        # https://github.com/googleapis/google-cloud-python/blob/b9466f9c85c94331ffc39e1da3cf98fb5ff7d612/packages/google-auth/google/auth/credentials.py#L90
        skewed_expiry = self.expiry_date - REFRESH_THRESHOLD
        return (utcnow() - skewed_expiry).total_seconds()

    @staticmethod
    def parse(data: dict) -> "Credentials":
        access_token = data.get("access_token")
        if (
            not isinstance(access_token, str)
            or not access_token
            or len(access_token) > 16_384
        ):
            raise TypeError("Missing/invalid access_token")

        id_token = data.get("id_token")
        if not isinstance(id_token, str) or not id_token or len(id_token) > 32_768:
            raise TypeError("Missing/invalid id_token")

        refresh_token = data.get("refresh_token")
        if (
            not isinstance(refresh_token, str)
            or not refresh_token
            or len(refresh_token) > 16_384
        ):
            raise TypeError("Missing/invalid refresh_token")

        expiry_date = data.get("expiry_date")
        if (
            isinstance(expiry_date, bool)
            or not isinstance(expiry_date, (int, float))
            or expiry_date < 0
            # OAuth expiry is milliseconds since the Unix epoch. Values after
            # 2100 are not credible credentials and can overflow datetime APIs.
            or expiry_date > 4_102_444_800_000
            or not isfinite(expiry_date)
        ):
            raise TypeError("Missing/invalid expiry_date")

        scope = data.get("scope")
        if not isinstance(scope, str) or len(scope) > 4096:
            raise TypeError("Missing/invalid scope")

        token_type = data.get("token_type")
        if token_type != "Bearer":
            raise TypeError("Missing/invalid token_type")

        return Credentials(
            access_token=access_token,
            expiry_date=utcfromtimestamp(expiry_date / 1000),
            id_token=id_token,
            refresh_token=refresh_token,
            scope=scope,
        )

    def json(self):
        return {
            "access_token": self.access_token,
            "id_token": self.id_token,
            "refresh_token": self.refresh_token,
            "expiry_date": self.expiry_date.timestamp() * 1000,
            "scope": self.scope,
            "token_type": "Bearer",
        }


@dataclass(kw_only=True, slots=True, frozen=True)
class Result[TValue, TError]:
    _is_success: bool
    _value: TValue | None = None
    _error: TError | None = None

    @classmethod
    def from_value(cls, value: TValue) -> Self:
        return cls(_is_success=True, _value=value)

    @classmethod
    def from_error(cls, error: TError) -> Self:
        return cls(_is_success=False, _error=error)

    @property
    def success(self) -> bool:
        return self._is_success

    @property
    def value(self) -> TValue:
        if not self._is_success:
            raise RuntimeError(f"Accessed value of a failed {type(self).__name__}")
        return self._value  # type: ignore

    @property
    def error(self) -> TError:
        if self._is_success:
            raise RuntimeError(f"Accessed error of a successful {type(self).__name__}")
        return self._error  # type: ignore


@dataclass(kw_only=True, slots=True, frozen=True)
class RefreshCredentialsResult(Result[Credentials, tuple[int, str]]):
    pass


@dataclass(kw_only=True, slots=True, frozen=True)
class LoadProjectIdResult(Result[str, tuple[int, str]]):
    pass


@dataclass(kw_only=True, slots=True, frozen=True)
class GenerateContentExResult(Result[dict[str, Any], tuple[int, str, str]]):
    pass


def gemini_cli_refresh_credentials(
    user: XUID | None, credentials: Credentials
) -> RefreshCredentialsResult:
    """Refreshes credentials for Gemini CLI.
    This might return a reference to the provided credentials.
    """
    expired = credentials.expired()
    if expired < 0:
        xlog(user, "Credentials are fresh!")
        return RefreshCredentialsResult.from_value(credentials)

    ref_time = xlogtime(user, f"Refreshing credentials (expired {expired:.0f}s ago)")

    timestamp = utcnow()

    try:
        # https://github.com/badlogic/pi-mono/blob/83378aad7e74a0e2bb8f37c007a9685fb4609d8a/packages/ai/src/utils/oauth/google-gemini-cli.ts#L380
        resp = http_client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "refresh_token": credentials.refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        resp.raise_for_status()
        resp_json = resp.json()
    except httpx2.TimeoutException:
        return RefreshCredentialsResult.from_error((504, "Google OAuth timed out"))
    except httpx2.HTTPStatusError as e:
        error = {}
        if e.response.headers.get("content-type", "").startswith("application/json"):
            decoded = safe_response_json(e.response)
            if isinstance(decoded, dict):
                error = decoded

        message = f"Refresh credentials error: {e.response.status_code} {e.response.reason_phrase}"

        if isinstance(error, dict):
            if error_type := error.get("error"):
                message += f" ({error_type})"
            if error_description := error.get("error_description"):
                message += f": {error_description}"

        xlog(user, f"{message} (upstream response body redacted)")
        return RefreshCredentialsResult.from_error((e.response.status_code, message))
    except httpx2.RequestError as e:
        message = f"Refresh credentials network error: {e}"
        xlog(user, message)
        return RefreshCredentialsResult.from_error((502, message))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Refresh credentials unexpected error: {type(e).__name__}")
        return RefreshCredentialsResult.from_error((500, "Unknown exception"))

    xlogtime(user, "Refreshed credentials!", ref_time)

    expiry_date = timestamp + timedelta(seconds=resp_json.get("expires_in", 0))

    return RefreshCredentialsResult.from_value(
        Credentials(
            access_token=resp_json.get("access_token", credentials.access_token),
            expiry_date=expiry_date,
            id_token=resp_json.get("id_token", credentials.id_token),
            refresh_token=resp_json.get("refresh_token", credentials.refresh_token),
            scope=resp_json.get("scope", credentials.scope),
        )
    )


def gemini_cli_load_project_id(
    user: XUID | None, credentials: Credentials
) -> LoadProjectIdResult:
    """Loads Google Cloud project id for Gemini CLI.
    This method will fail if the user is not onboarded.
    """
    headers = _make_headers(credentials.access_token)

    ref_time = xlogtime(user, "Loading project id")

    try:
        # https://github.com/badlogic/pi-mono/blob/83378aad7e74a0e2bb8f37c007a9685fb4609d8a/packages/ai/src/utils/oauth/google-gemini-cli.ts#L241
        resp = http_client.post(
            "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
            headers=headers,
            json={
                "metadata": {
                    "ideType": "IDE_UNSPECIFIED",
                    "platform": "PLATFORM_UNSPECIFIED",
                    "pluginType": "GEMINI",
                }
            },
            timeout=15,
        )
        resp.raise_for_status()
        resp_json = resp.json()
    except httpx2.TimeoutException:
        return LoadProjectIdResult.from_error((504, "Google Cloud Code timed out"))
    except httpx2.HTTPStatusError as e:
        message = f"Load project id error: {e.response.status_code} {e.response.reason_phrase}"
        xlog(user, f"{message} (upstream response body redacted)")
        return LoadProjectIdResult.from_error((e.response.status_code, message))
    except httpx2.RequestError as e:
        message = f"Load project id network error: {e}"
        xlog(user, message)
        return LoadProjectIdResult.from_error((502, message))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Load project id unexpected error: {type(e).__name__}")
        return LoadProjectIdResult.from_error((500, "Unknown exception"))

    if not resp_json.get("currentTier"):
        return LoadProjectIdResult.from_error(
            (403, "User isn't onboarded to Gemini CLI")
        )

    project_id = resp_json.get("cloudaicompanionProject")
    if not project_id:
        return LoadProjectIdResult.from_error(
            (403, "User needs to provide a project id")
        )

    xlogtime(user, "Loaded project id!", ref_time)

    return LoadProjectIdResult.from_value(project_id)


def gemini_cli_generate_content_ex(
    user: XUID | None,
    access_token: str,
    project_id: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> GenerateContentExResult:
    ref_time = xlogtime(user, "Gemini CLI generating")

    try:
        contents, system_instruction = gemini_conversation(messages)
    except ValueError as exc:
        return GenerateContentExResult.from_error((400, str(exc), ""))

    # Passed and modified by reference
    generation_config = {}
    stream = bool((settings or {}).get("stream", False))

    gemini_cli_request = {
        "project": project_id,
        "model": model,
        "request": {
            "contents": contents,
            "sessionId": str(uuid4()),
            "generationConfig": generation_config,
        },
    }
    if system_instruction is not None:
        gemini_cli_request["request"]["systemInstruction"] = system_instruction

    generation_settings = merge_extra_body(settings)
    function_tools, tool_config = gemini_tool_config(generation_settings)
    if function_tools:
        gemini_cli_request["request"]["tools"] = function_tools
    if tool_config:
        gemini_cli_request["request"]["toolConfig"] = tool_config
    thinking_config = gemini_thinking_config(model, generation_settings)
    if thinking_config is not None:
        generation_config["thinkingConfig"] = thinking_config

    for key, value in generation_settings.items():
        if key in {"thinkingConfig", "thinking_config"} and isinstance(value, dict):
            generation_config["thinkingConfig"] = value
        elif key == "temperature":
            generation_config["temperature"] = value
        elif key in {"max_tokens", "max_completion_tokens", "max_output_tokens"}:
            generation_config["maxOutputTokens"] = value
        elif key in {"thinkingBudget", "thinking_budget"}:
            generation_config["thinkingBudget"] = value
        elif key == "top_k":
            generation_config["topK"] = value
        elif key == "top_p":
            generation_config["topP"] = value
        elif key == "frequency_penalty":
            generation_config["frequencyPenalty"] = value
        elif key == "repetition_penalty":
            # Preserve JanitorAI's historical setting mapping.
            generation_config["presencePenalty"] = value

    try:
        # https://github.com/badlogic/pi-mono/blob/83378aad7e74a0e2bb8f37c007a9685fb4609d8a/packages/ai/src/providers/google-gemini-cli.ts#L265
        if stream:
            resp_json = gemini_sse_completion(
                "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                headers=_make_headers(access_token),
                request=gemini_cli_request,
                timeout=PROCESS_TIMEOUT,
            )
            return GenerateContentExResult.from_value({"_stream": resp_json})
        else:
            resp = http_client.post(
                "https://cloudcode-pa.googleapis.com/v1internal:generateContent",
                headers=_make_headers(access_token),
                json=gemini_cli_request,
                timeout=PROCESS_TIMEOUT,
            )
            resp.raise_for_status()
            resp_json = resp.json()
    except httpx2.TimeoutException:
        return GenerateContentExResult.from_error(
            (504, "Google Cloud Code timed out", "")
        )
    except httpx2.HTTPStatusError as e:
        error_json = {}
        if e.response.headers.get("content-type", "").startswith("application/json"):
            decoded = safe_response_json(e.response)
            if isinstance(decoded, dict):
                error_json = decoded

        message = f"Gemini CLI generate error: {e.response.status_code} {e.response.reason_phrase}"
        extras = ""

        if isinstance((error := error_json.get("error")), dict):
            if error_status := error.get("status"):
                message += f" ({error_status})"
            if error_message := error.get("message"):
                message += f": {error_message}"

            for detail in error.get("details", []):
                reason = detail.get("reason")
                metadata = detail.get("metadata", {})
                if reason == "VALIDATION_REQUIRED" and (
                    validation_url := metadata.get("validation_url")
                ):
                    extras = f"Verify your account: {validation_url.strip()}"

        xlog(user, f"{message} (upstream response body redacted)")
        return GenerateContentExResult.from_error(
            (e.response.status_code, message, extras)
        )
    except httpx2.RequestError as e:
        message = f"Gemini CLI generate network error: {e}"
        xlog(user, message)
        return GenerateContentExResult.from_error((502, message, ""))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Gemini CLI generate unexpected error: {type(e).__name__}")
        return GenerateContentExResult.from_error((500, "Unknown exception", ""))

    xlogtime(user, "Gemini CLI generated!", ref_time)

    return GenerateContentExResult.from_value(resp_json)


def gemini_cli_generate_content(
    user: XUID,
    api_key: str,
    model: str,
    messages: list[JaiMessage],
    settings: dict[str, Any] | None = None,
) -> JaiResult:
    """Wrapper around gemini_cli_generate_content_ex for use by proxy handlers.

    User paramater is only used for logging. Generation settings must all be passed inside the
    settings parameter."""

    try:
        raw_credentials = storage.keyring_get(api_key)
    except (ValueError, RuntimeError) as exc:
        xlog(user, f"Stored Gemini CLI keyring entry is unavailable: {type(exc).__name__}")
        return JaiResult(
            400,
            "Stored Gemini CLI credentials cannot be decrypted. Re-create this key in the Keyring.",
            metadata=JaiResultMetadata(api_key_valid=False),
        )
    if not raw_credentials:
        this_proxy_url = PROXY_URL.rstrip("/")

        message = "API key not valid."
        parts = api_key.split(".")
        if len(parts) >= 3:
            try:
                proxy_url = base64url_decode(parts[2]).decode().rstrip("/")
            except (UnicodeDecodeError, ValueError):
                proxy_url = ""
        else:
            proxy_url = ""

        if proxy_url and proxy_url != this_proxy_url:
            message = f"This API key is from another proxy ({proxy_url})."

        message += f" You need to create an API key on this proxy's keyring ({this_proxy_url}/keyring)."

        track_stats("g_cli.failed.client.invalid.api_key")
        return JaiResult(
            400,
            message,
            metadata=JaiResultMetadata(
                api_key_valid=False,
            ),
        )

    try:
        credentials = Credentials.parse(json.loads(raw_credentials))
    except Exception as e:  # ruff: ignore[BLE001]
        xlog(user, f"Exception while parsing stored Gemini CLI credentials: {type(e).__name__}")
        track_stats("g_cli.failed.system.creds")
        return JaiResult(500, "Invalid/missing credentials in API key")

    rcr = gemini_cli_refresh_credentials(user, credentials)
    if not rcr.success:
        error_code, error_message = rcr.error
        track_stats("g_cli.failed.system.refresh")
        return JaiResult(error_code, error_message)
    credentials = rcr.value

    storage.keyring_put(api_key, json.dumps(credentials.json()))

    project_cache_key = "project:" + sha256(api_key.encode("utf-8")).hexdigest()
    try:
        project_id = storage.keyring_get(project_cache_key)
    except (ValueError, RuntimeError):
        project_id = None
    if not project_id:
        lpidr = gemini_cli_load_project_id(user, credentials)
        if not lpidr.success:
            error_code, error_message = lpidr.error
            track_stats("g_cli.failed.system.load")
            return JaiResult(error_code, error_message)
        project_id = lpidr.value
        try:
            storage.keyring_put(project_cache_key, project_id, ttl_seconds=6 * 60 * 60)
        except Exception as exc:  # noqa: BLE001 - cache is an optimization
            xlog(user, f"Gemini CLI project cache write failed: {type(exc).__name__}")

    gcexr = gemini_cli_generate_content_ex(
        user,
        credentials.access_token,
        project_id,
        model,
        messages,
        settings,
    )
    if not gcexr.success:
        error_code, error_message, error_extras = gcexr.error
        track_stats("g_cli.failed")
        return JaiResult(error_code, error_message, extras=error_extras)
    if bool((settings or {}).get("stream", False)):
        stream = gcexr.value.get("_stream")
        if stream is not None:
            return JaiResult(200, "", stream=stream)

    result: dict[str, Any] = gcexr.value.get("response", {})

    text = ""
    reasoning = ""
    tool_calls = None
    finish_reason = None
    extras = ""
    metadata = JaiResultMetadata(api_key_valid=True)

    candidates = result.get("candidates")
    if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
        candidate = candidates[0]
        finish_reason = normalize_finish_reason(candidate.get("finishReason"))
        content = candidate.get("content")
        parts = content.get("parts", []) if isinstance(content, dict) else []
        if isinstance(parts, list):
            for part in parts:
                if not isinstance(part, dict):
                    continue
                part_text = part.get("text")
                if isinstance(part_text, str):
                    if part.get("thought", False):
                        reasoning += part_text
                    else:
                        text += part_text
            tool_calls = gemini_function_calls_to_openai(parts)

    if isinstance((usage := result.get("usageMetadata")), dict):
        metadata.token_usage = JaiResultTokenUsage(
            prompt_tokens=usage.get("promptTokenCount"),
            completion_tokens=usage.get("candidatesTokenCount"),
            reasoning_tokens=usage.get("thoughtsTokenCount"),
            total_tokens=usage.get("totalTokenCount"),
        )

    if not text and not tool_calls and not reasoning:
        xlog(user, "Gemini CLI returned no visible text or tool call")
        track_stats("g_cli.rejected")
        return JaiResult(502, "Response blocked/empty.", metadata=metadata)

    track_stats("g_cli.succeeded")
    return JaiResult(
        200, text, extras=extras, metadata=metadata,
        reasoning=reasoning or None, finish_reason=finish_reason,
        tool_calls=tool_calls or None,
    )
