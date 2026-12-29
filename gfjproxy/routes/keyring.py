import json
from datetime import UTC, datetime
from hmac import digest

import httpx2
from flask import Blueprint, redirect, render_template, request

from .._globals import (
    KEYRING_MAX_REQUEST_BYTES,
    KEYRING_RATE_LIMIT,
    KEYRING_RATE_WINDOW,
    MAX_ACTIVE_KEYRING,
    PROCESS_TIMEOUT,
    PROXY_NAME,
    PROXY_URL,
)
from ..http_client import http_client
from ..logging import xlog, xlogtime
from ..models import JaiMessage
from ..providers.gemini_cli import (
    CLIENT_ID,
    Credentials,
    gemini_cli_generate_content_ex,
    gemini_cli_load_project_id,
    gemini_cli_refresh_credentials,
)
from ..request_limits import allow_request
from ..storage import storage
from ..stream_capacity import acquire_capacity_slot
from ..utils import base64url_encode
from ..xuid_secret import xuid_secret
from ..xuiduser import XUID

keyring = Blueprint("keyring", __name__)


@keyring.route("/keyring", methods=["GET"])
@keyring.route("/keyring/", methods=["GET"])
@keyring.route("/keyring/index", methods=["GET"])
@keyring.route("/keyring/index.html", methods=["GET"])
def index():
    if request.path != "/keyring":
        return redirect("/keyring", code=301)

    xlog(None, "Handling keyring index")

    return render_template(
        "keyring.html",
        title=f"Keyring - {PROXY_NAME}",
        url=PROXY_URL,
        placeholder=(
            "{\n"
            + '  "access_token": "...",\n'
            + '  "scope": "...",\n'
            + '  "token_type": "...",\n'
            + '  "id_token": "...",\n'
            + '  "expiry_date": ...,\n'
            + '  "refresh_token": "..."\n'
            + "}\n"
        ),
    )


@keyring.route("/keyring/api", methods=["POST"])
def api():
    try:
        limited, retry_after = allow_request(
            "keyring", request.remote_addr, KEYRING_RATE_LIMIT, KEYRING_RATE_WINDOW
        )
    except Exception as exc:  # noqa: BLE001 - fail closed if rate-limit storage is down
        xlog(None, f"Keyring rate limiter unavailable: {type(exc).__name__}")
        return {"error": "Keyring protection is temporarily unavailable."}, 503
    if not limited:
        response = ({"error": f"Too many Keyring attempts. Retry in {retry_after} seconds."}, 429)
        return response[0], response[1], {"Retry-After": str(retry_after)}

    # Shared Redis lease keeps the Keyring concurrency cap effective across
    # all Gunicorn workers, not just within one process.
    try:
        release_slot = acquire_capacity_slot(
            "keyring", MAX_ACTIVE_KEYRING, PROCESS_TIMEOUT + 120
        )
    except Exception as exc:  # noqa: BLE001 - fail closed if shared protection is down
        xlog(None, f"Keyring capacity check unavailable: {type(exc).__name__}")
        return {"error": "Keyring protection is temporarily unavailable."}, 503
    if release_slot is None:
        return {"error": "Keyring is busy. Please retry shortly."}, 429
    try:
        request.max_content_length = KEYRING_MAX_REQUEST_BYTES
        if request.content_length is not None and request.content_length > KEYRING_MAX_REQUEST_BYTES:
            return {"error": "Keyring request body is too large."}, 413
        body = request.get_data(cache=True)
        if len(body) > KEYRING_MAX_REQUEST_BYTES:
            return {"error": "Keyring request body is too large."}, 413
        return _process_api_request()
    finally:
        try:
            release_slot()
        except Exception as exc:  # noqa: BLE001 - the lease expires automatically
            xlog(None, f"Keyring capacity release failed: {type(exc).__name__}")


def _verified_google_subject(id_token: str) -> str:
    """Validate Google-issued ID token signature and claims via tokeninfo."""
    if not isinstance(id_token, str) or not id_token or len(id_token) > 16_384:
        raise ValueError("Invalid Google ID token")
    response = http_client.get(
        "https://oauth2.googleapis.com/tokeninfo",
        params={"id_token": id_token},
        timeout=10,
    )
    response.raise_for_status()
    claims = response.json()
    if not isinstance(claims, dict):
        raise TypeError("Invalid Google ID token response")

    issuer = claims.get("iss")
    if issuer not in {"accounts.google.com", "https://accounts.google.com"}:
        raise ValueError("Invalid Google ID token issuer")
    if claims.get("aud") != CLIENT_ID:
        raise ValueError("Google ID token was issued to a different OAuth client")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 256:
        raise ValueError("Google ID token has an invalid subject")
    try:
        expiry = int(claims.get("exp", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("Google ID token has an invalid expiry") from exc
    if expiry <= int(datetime.now(UTC).timestamp()):
        raise ValueError("Google ID token has expired")
    return subject


def _verify_credentials_identity(credentials: Credentials) -> str | tuple[dict, int]:
    try:
        return _verified_google_subject(credentials.id_token)
    except httpx2.TimeoutException:
        return {"error": "Google ID token verification timed out. Please retry."}, 504
    except httpx2.HTTPError:
        xlog(None, "Keyring rejected credentials: Google ID token verification failed")
        return {"error": "Google ID token could not be verified. Re-authenticate and retry."}, 400
    except (ValueError, TypeError, KeyError):
        xlog(None, "Keyring rejected credentials: Google ID token claims were invalid")
        return {"error": "Google ID token is invalid or expired. Re-authenticate and retry."}, 400


@keyring.route("/keyring/revoke", methods=["POST"])
def revoke():
    """Remove a Gemini CLI credential by possession of its proxy API key."""
    try:
        limited, retry_after = allow_request(
            "keyring-revoke", request.remote_addr, KEYRING_RATE_LIMIT, KEYRING_RATE_WINDOW
        )
    except Exception as exc:  # noqa: BLE001
        xlog(None, f"Keyring revocation limiter unavailable: {type(exc).__name__}")
        return {"error": "Keyring protection is temporarily unavailable."}, 503
    if not limited:
        return {"error": "Too many Keyring attempts."}, 429, {"Retry-After": str(retry_after)}
    if storage is None:
        return {"error": "Keyring storage is unavailable."}, 503
    scheme, separator, api_key = request.headers.get("Authorization", "").partition(" ")
    if not separator or scheme.lower() != "bearer" or not api_key.startswith("gfjproxy.gemini_cli."):
        return {"error": "A Gemini CLI proxy API key is required."}, 401
    if len(api_key) > 2048 or any(char in api_key for char in "\r\n\x00"):
        return {"error": "Invalid API key."}, 400

    # Use the same per-user lock as normal generation. Otherwise an in-flight
    # request could refresh credentials and write them back after revocation.
    xuid = XUID(api_key, xuid_secret)
    try:
        locked = storage.lock(xuid)
    except Exception as exc:  # noqa: BLE001
        xlog(None, f"Keyring revocation lock unavailable: {type(exc).__name__}")
        return {"error": "Keyring storage is unavailable."}, 503
    if not locked:
        return {"error": "This Gemini CLI key is currently in use. Retry shortly."}, 409

    raw_credentials = None
    try:
        try:
            raw_credentials = storage.keyring_get(api_key)
        except (ValueError, RuntimeError):
            # A corrupt/undecryptable value is still removable by its owner.
            raw_credentials = None
        try:
            storage.keyring_rem(api_key)
        except KeyError:
            return {"error": "Key not found or already revoked."}, 404

        # Clear the cached Cloud Code project alongside the encrypted credentials.
        from hashlib import sha256
        try:
            storage.keyring_rem("project:" + sha256(api_key.encode("utf-8")).hexdigest())
        except KeyError:
            pass
        except Exception as exc:  # noqa: BLE001
            xlog(None, f"Keyring project cache removal failed: {type(exc).__name__}")
    except Exception as exc:  # noqa: BLE001
        xlog(None, f"Keyring revocation failed: {type(exc).__name__}")
        return {"error": "Keyring storage is unavailable."}, 503
    finally:
        try:
            storage.unlock(xuid)
        except Exception as exc:  # noqa: BLE001 - lock expires automatically
            xlog(None, f"Keyring revocation unlock failed: {type(exc).__name__}")

    # Best-effort Google token revocation. Local credentials are deleted even
    # when Google's revocation endpoint is unavailable.
    if raw_credentials:
        try:
            credentials = Credentials.parse(json.loads(raw_credentials))
            token = credentials.refresh_token or credentials.access_token
            if token:
                http_client.post(
                    "https://oauth2.googleapis.com/revoke",
                    data={"token": token},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=5,
                )
        except Exception as exc:  # noqa: BLE001 - local deletion already succeeded
            xlog(None, f"Google token revocation unavailable: {type(exc).__name__}")
    return {"status": "revoked"}, 200


def _process_api_request():
    assert storage is not None  # Make type checkers happy

    request_json = request.get_json(silent=True)
    if not isinstance(request_json, dict) or not request_json:
        return {"error": "Missing/invalid JSON in API call."}, 400

    type = request_json.get("credsType")
    if type not in ["gemini_cli"]:
        return {
            "error": f'Missing/invalid credentials type in API call: "{type}".'
        }, 400

    model = request_json.get("model")
    if not isinstance(model, str) or not model.strip() or len(model) > 256:
        return {"error": "Missing/invalid model in API call."}, 400
    model = model.strip()

    try:
        credentials = request_json.get("creds")
        if not isinstance(credentials, dict):
            return {"error": "Missing/invalid credentials in API call."}, 400
        credentials = Credentials.parse(credentials)
    except (TypeError, ValueError) as e:
        return {"error": str(e)}, 400

    ref_time = xlogtime(None, "Keyring processing")

    ################################################################################
    # Refresh with Google's token endpoint first, then validate the freshly
    # issued ID token. This permits expired ID tokens paired with a valid refresh
    # token while still verifying identity before any Cloud Code project access.

    rcr = gemini_cli_refresh_credentials(None, credentials)
    if not rcr.success:
        error_code, error_message = rcr.error
        xlog(None, f"Keyring processing failed: {error_code} ({str(error_message)[:160]})")
        return {"error": error_message}, error_code
    credentials = rcr.value

    subject = _verify_credentials_identity(credentials)
    if isinstance(subject, tuple):
        return subject

    lpidr = gemini_cli_load_project_id(None, credentials)
    if not lpidr.success:
        error_code, error_message = lpidr.error
        xlog(None, f"Keyring processing failed: {error_code} ({str(error_message)[:160]})")
        return {"error": error_message}, error_code
    project_id = lpidr.value

    gcexr = gemini_cli_generate_content_ex(
        None,
        credentials.access_token,
        project_id,
        model,
        [JaiMessage(content="Just say HELLO")],
        {"temperature": 0, "max_tokens": 16},
    )
    if not gcexr.success:
        error_code, error_message, error_extra = gcexr.error
        xlog(None, f"Keyring processing failed: {error_code} ({str(error_message)[:160]})")
        return {"error": error_message, "extra": error_extra}, error_code

    response_json = gcexr.value.get("response", {})
    candidates = response_json.get("candidates", []) if isinstance(response_json, dict) else []
    candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
    content = candidate.get("content", {}) if isinstance(candidate, dict) else {}
    parts = content.get("parts", []) if isinstance(content, dict) else []
    text = "".join(
        part.get("text", "")
        for part in parts
        if isinstance(part, dict)
        and not part.get("thought", False)
        and isinstance(part.get("text"), str)
    ) if isinstance(parts, list) else ""

    if not text.strip().upper().startswith("HELLO"):
        error_code = 502
        error_message = "Gemini CLI returned an unexpected validation response."
        xlog(None, f"Keyring processing failed: {error_code}: validation response mismatch")
        return {"error": error_message}, error_code

    ################################################################################
    # Step 2: Generate an API key for the user.
    # Now that we have valid credentials that work, we can give the user a key.
    # The key is based on the proxy's URL and the credentials' subject field.
    # Both values are (hopefully) unique and stable so the key can be as well.

    subject_digest = digest(xuid_secret, subject.encode("utf-8"), "sha256")

    api_key = ".".join(
        [
            "gfjproxy.gemini_cli",
            base64url_encode(PROXY_URL),
            base64url_encode(subject_digest),
        ]
    )

    storage.keyring_put(api_key, json.dumps(credentials.json()))

    xlogtime(None, "Keyring processing done", ref_time)

    return {"value": api_key}, 200
