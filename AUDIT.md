# Streaming and request-lifecycle audit

This revision fixes the request lifecycle for the whole proxy, not only the Radeon provider.

## Root cause of the Render traceback

Render/Gunicorn reported `BrokenPipeError` while writing a streaming response, followed by:

`RuntimeError: generator ignored GeneratorExit`

The critical application bug was a streaming generator that yielded a `[DONE]` frame from a `finally` block. When the downstream client disconnected, Flask/Gunicorn closed the generator with `GeneratorExit`. A generator must not yield after `GeneratorExit`; doing so produces the exact `generator ignored GeneratorExit` failure.

`BrokenPipeError` itself means the downstream socket was already closed while Gunicorn was writing. The proxy now treats that lifecycle as a normal disconnect path: it closes the upstream HTTP stream and never yields from the `GeneratorExit` path.

## Global fixes

- OpenAI-compatible streaming is now lazy: the Flask/SSE response is returned before the upstream model connection is opened. This prevents long first-token latency from blocking the downstream client.
- Gemini SSE uses the same managed streaming lifecycle.
- Upstream streaming contexts are explicitly closed even when the downstream iterator is closed before its first `next()` call.
- No streaming `finally` block yields data.
- Provider errors that happen after streaming starts are converted to a safe SSE error message instead of an unhandled generator exception.
- The stream sends an SSE heartbeat before opening the upstream model connection, so downstream clients receive bytes immediately even when first-token latency is long.
- Empty upstream events become SSE heartbeats.
- Streaming responses disable proxy buffering with `Cache-Control: no-cache, no-transform` and `X-Accel-Buffering: no`.
- User locks are held until the streaming response actually closes instead of being released when the route merely constructs the response.
- Redis locks now outlive the configured internal process timeout.
- Per-request full `gc.collect()` was removed from Flask teardown to avoid unnecessary CPU pauses.
- Malformed JSON/request payloads and empty message lists are rejected cleanly.
- The optional test-proxy provider validates HTTPS URLs against an explicit host allowlist, rejects private/reserved DNS results and non-standard ports, and is disabled by default.
- Provider error JSON parsing is hardened where non-JSON upstream responses were able to trigger secondary exceptions.
- `ResponseHelper` preserves the original non-200 status for a single error, while multiple queued error/proxy messages are intentionally rendered as a normal 200 chat response as required by the existing API contract.
- Gemini CLI credential parsing is hardened against malformed token data.

## Provider chain coverage

The following providers use the shared OpenAI-compatible stream path:

- Cerebras
- DeepSeek
- Groq
- Nvidia NIM
- OpenRouter
- Radeon Cloud
- Z.AI

The following providers use the shared Gemini SSE stream path:

- Google Gemini
- Gemini CLI

The optional generic `proxy` test provider uses the shared OpenAI-compatible streaming path and remains disabled unless an operator enables it and configures an exact hostname allowlist.

## Validation performed

- All Python files under `gfjproxy/` and `tests/` compile successfully with Python 3.13.
- AST audit found no `try/finally` block containing a `yield` anywhere under `gfjproxy/`.
- Dispatch audit confirms all nine standard provider entries resolve to their provider functions; the generic test proxy is separately gated.
- Isolated runtime tests passed for OpenAI and Gemini stream opening, early HTTP status failure, pre-first-next close, SSE parsing, thought filtering, upstream cleanup, and ResponseHelper disconnect/error behavior.
- Isolated model parsing checks passed for Radeon case preservation and malformed request-type rejection.

The full development test suite and Ruff were not executable in the offline analysis environment because the required third-party packages were unavailable and the package index could not be resolved. This is an environment limitation, not a reported project-test failure.
## Streaming HTTP error-body fix

Streaming HTTP status validation is performed when the lazy upstream stream is
first consumed. If the provider returns a non-2xx response, the error body is
read while the HTTP context is still open, then converted to a safe streaming
error. This avoids `ResponseNotRead` and prevents a provider 429/5xx from being
silently converted into an internal proxy failure.

## GLM-5.3 / NVIDIA NIM compatibility

NVIDIA currently documents `z-ai/glm-5.3` and `z-ai/glm-5.3-flash` as reasoning
models whose reasoning content is returned separately from the answer. The NVIDIA
provider now explicitly sends `chat_template_kwargs.clear_thinking=true` for those
two model IDs, avoiding accidental replay of hidden reasoning in chat history.
The shared OpenAI parser also accepts `delta.content`, `message.content`, and
legacy `choice.text` forms.


## JanitorAI endpoint and deployment hardening (November 24, 2026)

- Added aliases for `/v1/chat/completions` and quiet-mode equivalents while preserving the existing root and `/chat/completions` paths.
- Added bounded request sizes, message/model/token limits, finite-number validation, and a configurable cap on multi-key Authorization headers.
- Restricted browser CORS to JanitorAI origins by default; trusted deployments can extend the allowlist with `GFJPROXY_CORS_ORIGINS`.
- Required a strong persistent XUID secret in production and generated a fresh random secret in the Colab launcher instead of using a public constant.
- Added no-store cache headers for keyring responses, body-size and concurrency limits for credential validation, and more defensive OAuth credential parsing.
- Moved user-storage initialization inside the lock cleanup scope so a storage exception cannot leave a request lock stranded.
- Added Docker build-context exclusions and a bounded local health check; Docker installs locked dependencies before copying application source (`--no-install-project`) to keep the dependency layer cacheable, and Docker, CI, and Render use uv 0.13.9.
- Added targeted tests for malformed numeric settings, SSRF/allowlist checks, and lock cleanup after storage initialization failure.

Validation in this environment: Python byte-compilation, notebook JSON parsing, GitHub Actions YAML parsing, and `uv lock --check` pass. The full pytest and Ruff runs remain unverified because this sandbox has no installed project dependencies and cannot resolve the package index; install dependencies and run `uv sync --locked --all-extras --dev`, `uv run ruff check`, and `uv run pytest` in CI or locally before merging.


## Dependency security refresh (November 24, 2026)

- Updated `httpx2` and its paired `httpcore2` to `2.16.2`. The current PyPI metadata lists no outstanding advisories for `httpx2 2.16.2`; this is newer than the affected `2.9.1` versions in the original lockfile and includes fixes for the 2026 multipart-header, request-smuggling, and decompression-amplification advisories.
- Updated Gunicorn from `26.0.0` to `27.0.1`. The service uses Flask's WSGI interface with the gevent worker, not Gunicorn's ASGI worker path.
- Retained Brotli and HTTP/2 support. The optional HTTPX2 zstd extra was intentionally not enabled because its current dependency chain adds a separate backport package; this avoids introducing an unverified dependency while preserving ordinary JSON and SSE transport.
- Updated the lockfile using the exact current PyPI artifact URLs and SHA-256 metadata, then verified dependency consistency with `uv lock --check`. Artifact downloads and a full clean install could not be tested in this network-restricted environment.


## JanitorAI Thinking menu and reasoning passthrough (November 24, 2026)

- Added request intake support for JanitorAI's seven proxy thinking levels: Off, Minimal, Low, Medium, High, Extra high, and Max. JanitorAI exposes these checkboxes in its own proxy configuration; all-off hides the chat-level control.
- Added OpenAI-compatible `reasoning_effort` and OpenRouter `reasoning: {"effort": ...}` support, including `extra_high` → `xhigh` and `off` → `none` normalization. OpenRouter structured reasoning is authoritative if both forms arrive.
- Flattened SDK-style `extra_body` into raw HTTP parameters rather than incorrectly forwarding an SDK-only wrapper.
- DeepSeek receives its documented `thinking: {"type": "enabled|disabled"}` toggle and its supported `reasoning_effort` values. Janitor levels are mapped as `minimal` → `low`, `medium`/`high`/`xhigh` → `high`, and `max` → `max`.
- Gemini 2.5 receives a numeric `thinkingBudget`; Gemini 3+ receives `thinkingLevel`. Unsupported tiers are clamped to a model-supported level; Gemini 3+ and Gemini 2.5 Pro cannot truly disable thinking, so Off selects the lowest available level instead.
- Message objects retain provider-specific fields such as `tool_calls`, `tool_call_id`, `reasoning_content`, `name`, and multimodal content arrays. OpenAI-compatible providers forward these fields unchanged. Gemini's native adapter converts inline base64 images and text parts; arbitrary remote image URLs are not fetched.
- Added unit tests for both Janitor payload shapes, alias normalization, DeepSeek mappings, Gemini model-specific restrictions, `extra_body` flattening, and preservation of DeepSeek reasoning state across assistant/tool turns.

Sources checked on November 24, 2026: JanitorAI community reports for the new Thinking selector (seven proxy levels and OpenAI-compatible/OpenRouter modes); OpenRouter Chat Completions reference for supported reasoning values; DeepSeek Thinking Mode and Chat Completions references for `thinking`/`reasoning_effort`; Google Cloud Gemini thinking documentation for model-specific `thinkingLevel` and `thinkingBudget` constraints. The full pytest suite is still blocked in this sandbox because Flask and other project dependencies are not installed and the package index is unreachable; compilation and static checks are performed on this revised archive.

Final validation for the thinking-menu revision (November 24, 2026): Python `compileall`, AST parsing of all 52 Python files, notebook JSON parsing, TOML/YAML parsing, and `uv lock --check` pass. Twenty-two isolated assertions passed, covering request parsing, unknown-field retention, tool/multimodal message round-trips, OpenRouter and DeepSeek reasoning conversion, Gemini model-specific levels, `extra_body`, and image-part conversion. Full pytest collection still stops before tests run because Flask is unavailable in this environment; Ruff is also not installed.


## GitHub Actions correction (2026-11-24)

- Fixed `astral-sh/setup-uv@v10`: this action intentionally publishes immutable full-version tags from v8 onward, not a floating major tag.
- Pinned the verified v10.3.3 commit `68559e99cc807c1eb7e9238fd43a15bba460eec2`.
- The workflow still installs uv `0.13.9` explicitly; only the action reference changed.

# Full-codebase remediation (December 28, 2026)

This section records the remediation applied after a broader security, correctness,
reliability, and maintainability review. It complements the earlier streaming and
Thinking notes above; it does not claim a live penetration test or provider E2E test.

## Security and data protection

- Verify Google-issued Gemini CLI ID tokens through Google's tokeninfo endpoint before
  requesting Cloud Code project information or issuing a proxy key. Check issuer,
  OAuth audience, subject, and expiry.
- Encrypt persistent Gemini CLI credentials with Fernet/MultiFernet. Production
  startup requires `GFJPROXY_KEYRING_ENCRYPTION_KEYS`. Multiple keys support controlled
  key rotation.
- HMAC-hash Keyring Redis key names instead of embedding proxy API keys in Redis key
  names. Existing legacy Keyring entries are migrated lazily when accessed; legacy
  project-ID cache strings and credential JSON are handled separately.
- Expire user profiles and Keyring records. Keyring records default to 90 days and
  can be removed with `POST /keyring/revoke`; Google-side token revocation is best-effort.
- Require Redis, a persistent 32-byte-or-longer XUID secret, a configured HTTPS public
  URL, and an encryption key in production.
- Add shared Redis-backed IP/account rate limits and cross-worker capacity leases for
  streams and Keyring operations. Limiter windows use Redis server time.
- Validate Authorization before parsing proxy request JSON; enforce body, message,
  model, token, API-key count, and field-size limits.
- Disable the generic outbound test-proxy feature in production. In development it
  remains opt-in and requires an exact HTTPS hostname allowlist and public DNS results.
- Restrict CORS by default, add standard security headers, and protect detailed
  diagnostics/statistics with an administrator bearer token.
- Avoid logging raw upstream payloads and redact credentials from surfaced provider
  errors. Keep provider exceptions diagnostic by type/status rather than body.

## Request and provider correctness

- Preserve system/developer/assistant prompt text without whitespace normalization.
- Parse proxy commands only from user text at the beginning of a message; bound command
  inputs and dice parameters.
- Keep API-key validity tri-state so transient provider errors and non-authentication
  failures do not mark a key invalid. Do not persist newly seen identities until a
  provider confirms a successful interaction.
- Preserve `reasoning`, `reasoning_details`, `tool_calls`, `finish_reason`, and token
  usage in the common result model and response formatting.
- Normalize OpenRouter and Radeon reasoning controls without forwarding conflicting
  aliases or Radeon-incompatible `thinking` parameters. Preserve model-specific
  `chat_template_kwargs` for supported Radeon models.
- Correct Gemini system/developer role mapping, convert supported tool/function message
  shapes, and retain thought parts separately from visible content. Gemini CLI now
  considers all response parts instead of blindly taking the first.
- Do not substitute internal reasoning for an absent user-visible answer.
- Preserve provider finish reasons; reject `n != 1` rather than merging multiple
  completions into a single response.
- Retain zero-valued settings when explicitly supplied and bound `max_tokens`.
- Unsupported multimodal parts are surfaced as explicit errors rather than silently
  discarded. Remote image URLs are not fetched by the proxy.

## Streaming, persistence, and operations

- Improve SSE framing for multi-line data events, heartbeats, errors, and end markers.
- Keep streaming content and reasoning separate. Keep upstream cleanup and user/stream
  lock release on normal completion and client disconnect.
- Mark streamed requests successful only after successful completion; isolate statistics
  failures from the user's generation response.
- Ensure Redis lock release and bandwidth monitoring cleanup run through `finally`.
- Separate liveness, readiness, and private diagnostics routes.
- Run Docker as a non-root user, use a bounded healthcheck, reduce default Gunicorn
  worker count, and separate Cloudflared convenience startup from production workers.
- Run CI on both pushes and pull requests; enable Dependabot for Python, Docker, and
  GitHub Actions updates.

## Known limitations and rollout requirements

- `uv.lock` could not be regenerated in this network-restricted environment. The
  `pyproject.toml` now declares `cryptography`, and Docker/Render/CI refresh the lock
  with `uv lock --upgrade-package cryptography` before installing. A clean local
  `uv sync --locked` requires regenerating and committing `uv.lock` with registry access.
- Existing plaintext legacy Keyring records are not all migrated in a bulk operation.
  Each is migrated the first time it is accessed. Unused old records can remain until
  their previous Redis expiration or manual cleanup. Back up Redis before rollout.
- Full tool execution / tool-result round trips are not implemented. Tool-call fields
  are preserved, but actual tool dispatch depends on provider and JanitorAI support.
- Whether JanitorAI renders separate `reasoning` / `reasoning_details` for a custom
  proxy must be confirmed against its live frontend. The proxy keeps these fields
  separate and does not inject them into ordinary answer text.
- The optional test-proxy DNS check is still subject to DNS rebinding between validation
  and connection. It is disabled in production; do not enable it on an untrusted shared
  development host.
- The statistics page is now private and requires a bearer token, so ordinary browser
  navigation without an authorization-capable client will not display it.
- CI action references are not all pinned to immutable commit SHAs; pinning the
  remaining third-party actions is a separate supply-chain hardening task.
- No live provider credentials, production Redis, real JanitorAI frontend, load test,
  or external penetration test were available in this environment.

## Validation performed for this revision

- `python -m compileall -q gfjproxy tests` passed after the Ruff-report fixes.
- AST parsing passed for 60 Python source/test files.
- TOML parsing passed for `pyproject.toml`.
- YAML parsing passed for `render.yaml`, both GitHub workflow files, and Dependabot config.
- `tests/test_keyring_crypto.py`: 3 passed.
- The supplied Ruff report was addressed: the missing `PROXY_URL` import was added,
  all listed import-order findings were corrected, unused imports were removed,
  invalid-type exceptions were changed to `TypeError`, and local streaming imports
  were moved to module scope. Ruff itself could not be rerun because it is not
  installed and package-index DNS resolution failed in this environment.
- Full pytest collection could not run because Flask, Redis, HTTPX2, Flask-CORS, and
  pytest-mock are not installed in the execution environment; package-index DNS
  resolution failed when trying to resolve/install them.
- `uv lock --check` and lock refresh could not complete because PyPI DNS resolution
  failed. This is why the lockfile remains to be regenerated before a strict local
  `uv sync --locked`.

## Regression report follow-up (2026-12-29)

A CI run collected 233 tests and reported 34 failures (199 passed). The failures
were traced to a small set of regressions/test-environment mismatches and have
been addressed in this source revision:

- Added an isolated test-only Fernet key in `tests/conftest.py`; production still
  requires an operator-managed `GFJPROXY_KEYRING_ENCRYPTION_KEYS` value.
- Generation settings now forward non-default values from programmatically
  constructed `JaiRequest` instances while preserving explicit-zero handling
  through `provided_fields` for parsed JanitorAI requests.
- The request-size guard now tolerates Flask test contexts where no
  `MAX_CONTENT_LENGTH` is configured; production app instances still configure
  the global limit.
- Legacy `//context` / `//status` suffixes are stripped only from leading
  slash-command sequences; obsolete commands are not re-enabled.
- The SSE parser accepts line-oriented providers that omit blank event
  separators when each data line is already a complete JSON event, while
  retaining standard multi-line SSE data handling.
- Gemini thought streaming tests now assert the separate `reasoning` channel
  rather than expecting thoughts to be discarded.
- Non-stream JSON responses preserve escaped U+200B proxy markers for backwards
  compatibility with the existing response format tests.

The uploaded CI report's 34 failures have been mapped to these causes. This
container does not have the project's runtime/test dependencies cached and
network package installation is unavailable, so a fresh full pytest/Ruff run
could not be performed here. Run `uv run ruff check` and `uv run pytest` in the
project environment after unpacking this revision.
