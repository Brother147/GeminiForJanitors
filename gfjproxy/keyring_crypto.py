"""Authenticated encryption for persistent Gemini CLI credentials.

The keyring contains OAuth refresh tokens and must never be stored as plaintext
in a persistent backend. Configure one or more Fernet keys in
GFJPROXY_KEYRING_ENCRYPTION_KEYS (comma-separated URL-safe base64 keys).
The first key encrypts new values; all configured keys can decrypt values,
which permits gradual key rotation.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from ._globals import KEYRING_ENCRYPTION_KEYS

_PREFIX = "enc:v1:"


def _build_cipher() -> MultiFernet | None:
    if not KEYRING_ENCRYPTION_KEYS:
        return None
    try:
        return MultiFernet([Fernet(key.encode("ascii")) for key in KEYRING_ENCRYPTION_KEYS])
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise RuntimeError(
            "GFJPROXY_KEYRING_ENCRYPTION_KEYS must contain valid Fernet keys; "
            "generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        ) from exc


_cipher = _build_cipher()


def keyring_encryption_configured() -> bool:
    return _cipher is not None


def encrypt_keyring_value(value: str) -> str:
    if _cipher is None:
        raise RuntimeError(
            "Persistent Gemini CLI keyring is disabled: configure "
            "GFJPROXY_KEYRING_ENCRYPTION_KEYS before saving OAuth credentials."
        )
    if not isinstance(value, str):
        raise TypeError("Keyring values must be strings")
    encrypted = _cipher.encrypt(value.encode("utf-8")).decode("ascii")
    return _PREFIX + encrypted


def decrypt_keyring_value(value: str | bytes) -> str:
    if _cipher is None:
        raise RuntimeError(
            "Persistent Gemini CLI keyring is disabled: configure "
            "GFJPROXY_KEYRING_ENCRYPTION_KEYS before reading OAuth credentials."
        )
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if not isinstance(value, str) or not value.startswith(_PREFIX):
        raise ValueError(
            "Unencrypted legacy keyring entry rejected. Re-create this Gemini CLI key."
        )
    try:
        token = value[len(_PREFIX) :].encode("ascii")
        return _cipher.decrypt(token).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Unable to decrypt stored Gemini CLI credentials") from exc
