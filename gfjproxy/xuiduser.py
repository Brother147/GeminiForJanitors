"""X-Unique/User Identifier (XUID) and User Settings/Storage.

XUIDs are a mechanism to anonymously identify unique users from sensitive data.
The proxy has no access to any user-unique data or info except their API keys.
Hashing an API key with a secret salt gives an unique user ID for program use.
"""

import json
from hashlib import sha256
from hmac import digest
from threading import Lock

import redis
import redis.exceptions
import redis.lock
from colorama.ansi import Fore as _colorama_ansi_fore

from ._globals import KEYRING_TTL_SECONDS, PROCESS_TIMEOUT
from .keyring_crypto import decrypt_keyring_value, encrypt_keyring_value
from .utils import base64url_encode, utctimestamp
from .xuid_secret import xuid_secret

_color_palette = [
    # no black, it'd be unreadable on dark theme
    _colorama_ansi_fore.RED,
    _colorama_ansi_fore.GREEN,
    _colorama_ansi_fore.YELLOW,
    _colorama_ansi_fore.BLUE,
    _colorama_ansi_fore.MAGENTA,
    _colorama_ansi_fore.CYAN,
    # no white, it'd be unreadable on light theme
]

_color_reset = _colorama_ansi_fore.RESET

################################################################################


class XUID:
    """X-Unique/User Identifier.

    :param user: The user's API key or any sensitive unique identifier.
    :param salt: Program global secure random string.

    Usage::

      >>> import secrets
      >>> import xuiduser
      >>> XUID_SALT = secrets.token_bytes(32) # or os.environ["XUID_SALT"]
      >>> user_api_key = "..." # provided to the proxy during a request
      >>> xuid = xuiduser.XUID(user_api_key, XUID_SALT)

    Notes::

      Comparing XUIDs with other types causes an exception, which can lead to
      issues should a XUID be part of any collections with heterogeneous types.
      This is the intended behavior. XUIDs must be handled with utmost care."""

    LEN_REPR = (4 * sha256().digest_size + 2) // 3
    LEN_STR = 8
    LEN_PRETTY = LEN_STR + 2

    def __init__(self, user: str | bytes, salt: str | bytes):
        user = user.encode("utf-8") if isinstance(user, str) else user
        salt = salt.encode("utf-8") if isinstance(salt, str) else salt

        self._xuid_raw = digest(salt, user, sha256)
        self._xuid_str = base64url_encode(self._xuid_raw)

    def __hash__(self) -> int:
        return hash(self._xuid_raw)

    def __repr__(self) -> str:
        """Returns the full XUID value representation as a string.
        This is safe to handle and can be used as an alternative XUID form."""
        return self._xuid_str

    def __str__(self) -> str:
        """Returns a shortened XUID value representation as a string.
        This has a higher risk of collisions and should be handled with care."""
        return self._xuid_str[: XUID.LEN_STR]

    def __eq__(self, other) -> bool:
        """Returns true if both XUIDs represent the same user and salt.
        Raises TypeError when comparing with any type other an XUID, even None.
        Doing that is a severe program error that should not happen."""
        if not isinstance(other, XUID):
            raise TypeError(f"Can't compare a XUID with {type(other).__name__}")
        return self._xuid_raw == other._xuid_raw

    def lockid(self) -> str:
        """Returns a XUID value string that can be used to identify a lock."""
        return f"{self._xuid_str}:lock"

    def pretty(self) -> str:
        """Returns a prettified, shortened XUID value string for printing.
        This includes ANSI escape codes and is only meant for logging."""
        color = _color_palette[self._xuid_raw[-1] % len(_color_palette)]
        return f"{color}<{self}>{_color_reset}"


################################################################################


class UserStorage:
    """Abstract base class for a key-value storage.

    When a method return True, it means the given user exists in the storage.
    A method returns False to indicate that a user isn't or wasn't stored."""

    def active(self) -> bool:
        """Returns true if the storage is active and can be used.
        Using an inactive storage will most likely cause errors."""
        raise NotImplementedError("UserStorage.active")

    @property
    def announcement(self) -> str:
        """Announcement text, if any, to be included in bot responses.
        If there is no announcement text, an empty string is returned."""
        raise NotImplementedError("UserStorage.announcement")

    @announcement.setter
    def announcement(self, text):
        raise NotImplementedError("UserStorage.announcement_setter")

    def get(self, xuid: XUID) -> tuple[dict, bool]:
        """Gets the user data if they exist in the storage."""
        raise NotImplementedError("UserStorage.get")

    def put(self, xuid: XUID, data: dict) -> bool:
        """Puts the user data into the storage, overwriting any old data."""
        raise NotImplementedError("UserStorage.put")

    def rem(self, xuid: XUID):
        """Removes the user and their data from the storage.
        Raises a KeyError if the user is not present on the storage."""
        raise NotImplementedError("UserStorage.rem")

    def lock(self, xuid: XUID) -> bool:
        """Try locking the storage to prevent concurrent access.
        Returns True if the storage isn't locked, False otherwise."""
        raise NotImplementedError("UserStorage.lock")

    def unlock(self, xuid: XUID):
        """Unlocks the storage and allow future access."""
        raise NotImplementedError("UserStorage.unlock")

    def keyring_get(self, key: str) -> str | None:
        """Gets raw data from the keyring.
        Returns None if the key is not present on the keyring."""
        raise NotImplementedError("UserStorage.keyring_get")

    def keyring_put(self, key: str, data: str, *, ttl_seconds: int | None = None):
        """Puts raw data into the keyring, overwriting any old data."""
        raise NotImplementedError("UserStorage.keyring_put")

    def keyring_rem(self, key: str):
        """Removes and key and its raw data from the keyring.
        Raises a KeyError if the key is not present on the keyring."""
        raise NotImplementedError("UserStorage.keyring_rem")


class LocalUserStorage(UserStorage):
    """Implements a non-persistent in-memory user storage."""

    def __init__(self):
        self._announcement = ""
        self._storage: dict[XUID, dict] = {}
        self._keyring: dict[str, str] = {}
        self._locks: dict[str, Lock] = {}
        self._locks_guard = Lock()

    def active(self) -> bool:
        return True

    @property
    def announcement(self) -> str:
        return self._announcement

    @announcement.setter
    def announcement(self, text):
        if text:
            self._announcement = str(text)
        else:
            self._announcement = ""

    def get(self, xuid: XUID) -> tuple[dict, bool]:
        data = self._storage.get(xuid)
        if data is None:
            return {}, False
        return data, True

    def put(self, xuid: XUID, data: dict) -> bool:
        xuid_in_storage = xuid in self._storage
        self._storage[xuid] = data
        return xuid_in_storage

    def rem(self, xuid: XUID):
        del self._storage[xuid]

    def lock(self, xuid: XUID) -> bool:
        lockid = xuid.lockid()
        with self._locks_guard:
            lock = self._locks.get(lockid)
            if lock is None:
                lock = Lock()
                self._locks[lockid] = lock
            return lock.acquire(blocking=False)

    def unlock(self, xuid: XUID):
        lockid = xuid.lockid()
        with self._locks_guard:
            lock = self._locks.get(lockid)
            if lock is not None:
                lock.release()
                self._locks.pop(lockid, None)

    def keyring_get(self, key: str) -> str | None:
        return self._keyring.get(key)

    def keyring_put(self, key: str, data: str, *, ttl_seconds: int | None = None):
        self._keyring[key] = data

    def keyring_rem(self, key: str):
        del self._keyring[key]


class RedisUserStorage(UserStorage):
    """Implements an user storage backed up by a Redis server.

    :param url: redis:// URL of the Redis server. Defaults to localhost.
    :param timeout: Socket timeouts in seconds."""

    DEFAULT_URL = "redis://localhost:6379/"

    EXPIRY_TIME_IN_SECONDS = 30 * 24 * 60 * 60  # Arbitrary

    def __init__(self, url: str = DEFAULT_URL, timeout: float = 30):
        self._locks: dict[str, redis.lock.Lock] = {}
        self._locks_guard = Lock()
        self._client = redis.from_url(
            url, socket_timeout=timeout, socket_connect_timeout=timeout
        )
        self._client.ping()

    def active(self) -> bool:
        return True  # An exception will be thrown in __init__ if redis is not active

    @property
    def announcement(self) -> str:
        data = self._client.get(":announcement")
        if isinstance(data, bytes):
            return data.decode()
        return ""

    @announcement.setter
    def announcement(self, text):
        if text:
            self._client.set(":announcement", str(text))
        else:
            self._client.delete(":announcement")

    def get(self, xuid: XUID) -> tuple[dict, bool]:
        data = self._client.get(repr(xuid))
        if isinstance(data, bytes):
            return json.loads(data), True
        return {}, False

    def put(self, xuid: XUID, data: dict) -> bool:
        xuid_in_storage = self._client.exists(repr(xuid))
        self._client.set(
            repr(xuid),
            json.dumps(data),
            ex=self.EXPIRY_TIME_IN_SECONDS,
        )
        return bool(xuid_in_storage)

    def rem(self, xuid: XUID):
        if self._client.delete(repr(xuid)) == 0:
            raise KeyError(repr(xuid))

    def lock(self, xuid: XUID) -> bool:
        lockid = xuid.lockid()
        with self._locks_guard:
            lock = self._locks.get(lockid)
            if lock is None:
                lock = self._client.lock(
                    name=lockid,
                    timeout=PROCESS_TIMEOUT + 60,
                )
                self._locks[lockid] = lock
            return lock.acquire(blocking=False)

    def unlock(self, xuid: XUID):
        lockid = xuid.lockid()
        with self._locks_guard:
            lock = self._locks.get(lockid)
            if lock is None:
                return
            try:
                lock.release()
            except redis.exceptions.LockNotOwnedError:
                pass
            finally:
                self._locks.pop(lockid, None)

    @staticmethod
    def _keyring_storage_key(key: str) -> str:
        """HMAC proxy API keys before using them as Redis key names."""
        opaque = digest(xuid_secret, key.encode("utf-8"), sha256).hex()
        return f"keyring:v2:{opaque}"

    def keyring_get(self, key: str) -> str | None:
        storage_key = self._keyring_storage_key(key)
        data = self._client.get(storage_key)
        if data is not None:
            return decrypt_keyring_value(data)

        # Lazy migration for pre-hardening Redis entries. The old layout exposed
        # the proxy API key in the Redis key name and stored credential JSON in
        # plaintext. On first successful lookup, encrypt it under the new HMAC
        # key name and delete the legacy entry.
        legacy_key = f"keyring:{key}"
        legacy_data = self._client.get(legacy_key)
        if legacy_data is None:
            return None
        if isinstance(legacy_data, bytes):
            legacy_text = legacy_data.decode("utf-8")
        elif isinstance(legacy_data, str):
            legacy_text = legacy_data
        else:
            raise ValueError("Unsupported legacy Keyring entry type")
        if legacy_text.startswith("enc:v1:"):
            legacy_text = decrypt_keyring_value(legacy_text)
        # Credential entries are JSON objects. The separate project-ID cache
        # intentionally stores a plain string, so validate it independently.
        if key.startswith("project:"):
            if not legacy_text or len(legacy_text) > 4096:
                raise ValueError("Invalid legacy Gemini CLI project cache entry")
        else:
            try:
                import json

                decoded = json.loads(legacy_text)
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid legacy Keyring entry; recreate this Gemini CLI key") from exc
            if not isinstance(decoded, dict):
                raise ValueError("Invalid legacy Keyring credentials; recreate this Gemini CLI key")
        self.keyring_put(key, legacy_text)
        self._client.delete(legacy_key)
        return legacy_text

    def keyring_put(self, key: str, data: str, *, ttl_seconds: int | None = None):
        encrypted = encrypt_keyring_value(data)
        expiry = KEYRING_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        if not isinstance(expiry, int) or not 60 <= expiry <= 365 * 24 * 60 * 60:
            raise ValueError("Keyring TTL must be between 60 seconds and one year")
        self._client.set(
            self._keyring_storage_key(key), encrypted.encode("ascii"), ex=expiry
        )

    def keyring_rem(self, key: str):
        hashed_key = self._keyring_storage_key(key)
        legacy_key = f"keyring:{key}"
        removed = self._client.delete(hashed_key, legacy_key)
        if removed == 0:
            raise KeyError(hashed_key)


################################################################################


class UserSettings:
    """User Settings manager class.

    :param storage: Any UserStorage instance.
    :param xuid: XUID of the user.
    """

    def __init__(self, storage: UserStorage, xuid: XUID):
        self._storage = storage
        self._xuid = xuid

        self._data, self._exists = self._storage.get(self._xuid)

        if not self._exists:
            self._data["timestamp_first_seen"] = int(utctimestamp())

        self._data["version"] = 1

        # Existing profiles were created after a previously successful provider
        # interaction. New identities remain non-persistable until a provider
        # confirms the key, preventing arbitrary Authorization strings from
        # filling Redis with permanent records.
        self.valid = self._exists

    @property
    def exists(self):
        return self._exists

    @property
    def xuid(self):
        return self._xuid

    #########################

    def get_rcounter(self) -> int:
        """Returns the user's request counter."""
        return int(self._data.get("rcounter", 0))

    def inc_rcounter(self):
        """Increases the user's request counter by one."""
        self._data["rcounter"] = self.get_rcounter() + 1

    #########################

    @property
    def use_fixturns(self) -> bool:
        return bool(self._data.get("use_fixturns", False))

    @use_fixturns.setter
    def use_fixturns(self, value):
        self._data["use_fixturns"] = bool(value)

    #########################

    def last_seen(self) -> int | None:
        if seconds := self._data.get("timestamp_last_seen"):
            return int(utctimestamp() - seconds)
        return None

    def last_seen_msg(self) -> str:
        if seconds := self.last_seen():
            return f"last seen {seconds:,}s ago"
        return "not seen before"

    def save(self):
        self._data["timestamp_last_seen"] = int(utctimestamp())
        self._storage.put(self._xuid, self._data)

    def do_show_banner(self, banner_version):
        last_seen_banner = self._data.get("banner", 0)
        if last_seen_banner != banner_version:
            self._data["banner"] = banner_version
            return True
        return False


################################################################################
