"""Proxy global variables."""

import subprocess
from datetime import UTC, datetime, timedelta
from os import environ as _env
from os.path import dirname as _dirname
from urllib.parse import urlsplit

################################################################################


CWD = _dirname(__file__)


def _fallback_env(*names) -> str | None:
    for name in names:
        value = _env.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = _env.get(name)
    try:
        value = default if raw is None or not raw.strip() else int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    value = _env.get(name)
    if value is None:
        return default
    value = value.strip().lower()
    if value in {"1", "true", "yes", "on", "y"}:
        return True
    if value in {"0", "false", "no", "off", "n", ""}:
        return False
    raise RuntimeError(f"{name} must be one of: 1/0, true/false, yes/no, on/off")


def _get_proxy_branch() -> str:
    branch = (
        _fallback_env(
            "GFJPROXY_BRANCH",
            "RAILWAY_GIT_BRANCH",
            "RENDER_GIT_BRANCH",
        )
        or "unknown"
    )

    try:
        res = subprocess.run(
            ["git", "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            cwd=CWD,
            text=True,
            check=True,
        )
        if resstr := res.stdout.strip():
            branch = resstr
    except (FileNotFoundError, subprocess.SubprocessError):
        pass

    return branch


def _get_proxy_version() -> str:
    version = (
        _fallback_env(
            "GFJPROXY_VERSION",
            "RAILWAY_GIT_COMMIT_SHA",
            "RENDER_GIT_COMMIT",
        )
        or "unknown"
    )

    try:
        res = subprocess.run(
            ["git", "log", "-1", "--format=%ct-%h"],
            capture_output=True,
            cwd=CWD,
            text=True,
            check=True,
        )
        if resstr := res.stdout.strip():
            timestamp, commit = resstr.split("-", maxsplit=1)

            # The previous code used "--date=format:%Y.%m.%d --format=%ad-%h" to format
            # the version string, leading to it being implicitly dependent on the timezone
            # of the committer. Since up to the time of writing, the only author has been
            # from the UTC-4 timezone, it is possible to maintain backwards compat with old
            # deployments by making the versioning scheme officially based on UTC-4 and
            # independent of the committer's timezone. This makes it possible to always
            # reliably derive a version from a commit hash and its UTC timestamp alone, such
            # as those provided from the GitHub APIs.

            dt = datetime.fromtimestamp(int(timestamp), tz=UTC) - timedelta(hours=4)

            version = f"{dt:%Y.%m.%d}-{commit}"
    except (FileNotFoundError, subprocess.SubprocessError):
        pass

    return version


################################################################################

DEVELOPMENT = _env_bool("GFJPROXY_DEVELOPMENT", False)
PRODUCTION = not DEVELOPMENT

################################################################################

CLOUDFLARED = _env.get("GFJPROXY_CLOUDFLARED")

PROXY_AUTHORS = [
    "@undefinedundefined (@undefined_anon on Discord, vu5eruz on GitHub)",
]

PROXY_ADMIN = _env.get("GFJPROXY_ADMIN", "Anonymous")

PROXY_NAME = "GeminiForJanitors"

PROXY_BRANCH = _get_proxy_branch()

PROXY_VERSION = _get_proxy_version()

_raw_proxy_url = _fallback_env(
    "GFJPROXY_EXTERNAL_URL",
    "RENDER_EXTERNAL_URL",
    "RAILWAY_PUBLIC_DOMAIN",
)
if _raw_proxy_url and "://" not in _raw_proxy_url:
    _raw_proxy_url = "https://" + _raw_proxy_url
PROXY_URL = (
    _raw_proxy_url
    or ("https://geminiforjanitors.onrender.com" if PRODUCTION else "http://127.0.0.1:5000")
).rstrip("/")
if PRODUCTION and urlsplit(PROXY_URL).scheme != "https":
    raise RuntimeError("Production GFJPROXY_EXTERNAL_URL must use HTTPS")

COOLDOWN = _env.get("GFJPROXY_COOLDOWN", "0")

BANDWIDTH_WARNING = _env_int(
    "GFJPROXY_BANDWIDTH_WARNING", 2560, minimum=0, maximum=1_000_000
)  # MiB

RENDER_API_KEY = _env.get("GFJPROXY_RENDER_API_KEY")

RENDER_SERVICE_ID = _env.get("RENDER_SERVICE_ID")

REDIS_URL = _env.get("GFJPROXY_REDIS_URL")

XUID_SECRET = _env.get("GFJPROXY_XUID_SECRET")

# The generic proxy provider is a test-only feature because it can make outbound
# requests to an administrator-selected endpoint. Keep it disabled by default.
ENABLE_TEST_PROXY = DEVELOPMENT and _env_bool("GFJPROXY_ENABLE_TEST_PROXY", False)
TEST_PROXY_ALLOWED_HOSTS = frozenset(
    host.strip().lower().rstrip(".")
    for host in _env.get("GFJPROXY_TEST_PROXY_ALLOWED_HOSTS", "").split(",")
    if host.strip()
)

# Protect JSON parsing and upstream providers from unexpectedly large payloads.
MAX_REQUEST_BYTES = _env_int(
    "GFJPROXY_MAX_REQUEST_BYTES",
    32 * 1024 * 1024,
    minimum=1024,
    maximum=128 * 1024 * 1024,
)
KEYRING_MAX_REQUEST_BYTES = _env_int(
    "GFJPROXY_KEYRING_MAX_REQUEST_BYTES",
    128 * 1024,
    minimum=1024,
    maximum=1024 * 1024,
)
MAX_API_KEYS = _env_int("GFJPROXY_MAX_API_KEYS", 10, minimum=1, maximum=50)

STATS_DURATION = _env_int("GFJPROXY_STATS_DURATION", 24, minimum=1, maximum=168)

# Request protection is enforced before JSON parsing and shared across workers
# when Redis is configured.
# JanitorAI may send traffic from a small pool of shared egress IPs. Keep the
# coarse IP guard generous and apply the stricter quota to the stable API-key XUID.
PROXY_RATE_LIMIT = _env_int("GFJPROXY_RATE_LIMIT", 3000, minimum=1, maximum=100000)
PROXY_RATE_WINDOW = _env_int("GFJPROXY_RATE_WINDOW", 60, minimum=1, maximum=3600)
PROXY_USER_RATE_LIMIT = _env_int("GFJPROXY_USER_RATE_LIMIT", 120, minimum=1, maximum=10000)
PROXY_USER_RATE_WINDOW = _env_int("GFJPROXY_USER_RATE_WINDOW", 60, minimum=1, maximum=3600)
KEYRING_RATE_LIMIT = _env_int("GFJPROXY_KEYRING_RATE_LIMIT", 6, minimum=1, maximum=1000)
KEYRING_RATE_WINDOW = _env_int("GFJPROXY_KEYRING_RATE_WINDOW", 300, minimum=1, maximum=86400)
MAX_ACTIVE_STREAMS = _env_int("GFJPROXY_MAX_ACTIVE_STREAMS", 32, minimum=1, maximum=1000)
MAX_ACTIVE_KEYRING = _env_int("GFJPROXY_MAX_ACTIVE_KEYRING", 2, minimum=1, maximum=100)
KEYRING_TTL_SECONDS = _env_int("GFJPROXY_KEYRING_TTL_SECONDS", 90 * 24 * 60 * 60, minimum=3600, maximum=365 * 24 * 60 * 60)
TRUSTED_PROXY_HOPS = _env_int("GFJPROXY_TRUSTED_PROXY_HOPS", 0, minimum=0, maximum=5)
GEMINI_DISABLE_SAFETY_FILTERS = _env_bool("GFJPROXY_GEMINI_DISABLE_SAFETY_FILTERS", False)
GUNICORN_WORKERS = _env_int("GFJPROXY_GUNICORN_WORKERS", 2, minimum=1, maximum=16)

KEYRING_ENCRYPTION_KEYS = tuple(
    value.strip() for value in _env.get("GFJPROXY_KEYRING_ENCRYPTION_KEYS", "").split(",") if value.strip()
)
STATS_TOKEN = _env.get("GFJPROXY_STATS_TOKEN")
PROXY_URL_CONFIGURED = bool(_fallback_env("GFJPROXY_EXTERNAL_URL", "RAILWAY_PUBLIC_DOMAIN", "RENDER_EXTERNAL_URL"))

################################################################################

# Changing this has an impact on whether the runner (specifically gunicorn) will
# forcefully reset a worker after taking too long to answer a request. When
# deploying using gunicorn, make sure to provide a -t value larger than the one
# in here, to prevent issues from arising at run-time.
PROCESS_TIMEOUT: int = max(_env_int("GFJPROXY_PROCESS_TIMEOUT", 300, minimum=70, maximum=3600) - 10, 60)

################################################################################

BANNER_VERSION = 38

BANNER = rf"""***
# **{PROXY_NAME}** ({PROXY_VERSION} {PROXY_BRANCH})
*Hosted by {PROXY_ADMIN}*

This proxy is hosted by volunteers, bound to Render's monthly 100 GB bandwidth quota.
Go to `https://gfjproxies.vu5eruz.workers.dev/` for a list of URLs you can use.
Make sure to use URLs with low `bandwidth` usage!

***

## **Features**

You can use commands and set jailbreaks in your chat. Send a message with `//help commands` for more info.

You can use multiple API keys and automatically switch between them. Send a message with `//help multikey` for more info.

You can use models from different companies: AMD Radeon Cloud, Cerebras, DeepSeek, Google, Nvidia NIM, OpenRouter, and Z.AI. Send a message with `//help providers` for more info.

Proxy statistics are private operational data and are available only when the host administrator configures an access token.

You should only see this banner if you are a new user or if there is an update. Send a message with `//banner` to see this banner again. Change your proxy URL to `{PROXY_URL}/quiet/` to disable it.

***

## **Notice**

This proxy is hosted by volunteers. Availability, quotas, and provider policies may change without notice.
Pull requests are welcome at `https://github.com/vu5eruz/GeminiForJanitors` for contributions.

***

## **Updates**

- Thinking / reasoning controls are normalized for supported provider APIs.
- Common message roles and provider response metadata are preserved more carefully.
- Security hardening now includes encrypted Gemini CLI credentials, request limits, and revocation support.

● Hardened request validation, keyring limits, and the optional test-proxy host allowlist.

"""

################################################################################
