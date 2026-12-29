<div align="center">
  <img src="gfjproxy/static/gfjproxy.png" alt="Logo" />
  <h1>GeminiForJanitors</h1>
  <p>Google AI Studio Proxy for JanitorAI</p>
</div>

<hr />

- [JanitorAI compatibility and proxy URL](#janitorai-compatibility-and-proxy-url)
- [Security and resource limits](#security-and-resource-limits)
- [Running locally](#running-locally)
- [Deploying on Railway](#deploying-on-railway)
- [Deploying on Render](#deploying-on-render)
- [Adaptive Cooldown](#adaptive-cooldown)

## JanitorAI compatibility and proxy URL

JanitorAI redesigned its API Settings page in July 2026. The labels and layout changed, but this project continues to accept the OpenAI-compatible chat-completions request format used by JanitorAI proxy configurations. In the current interface, choose **Proxy** under the provider settings, add a configuration, and enter this server's URL. The server accepts both legacy paths (`/chat/completions`) and the standard versioned path (`/v1/chat/completions`), so use the exact endpoint path shown by the client or proxy setup instructions.

Keep the API key and model ID exactly as supplied by your model provider. JanitorAI's **Instructions** section is separate from the proxy transport; custom prompts, prefills, and forbidden words are sent as part of the chat history, not as a different API protocol. Save the configuration and reload JanitorAI before testing it. Use third-party proxies only with bots whose creators permit proxy use, and remember that chat history and prompts are sent to the selected external model provider.

### Thinking / reasoning menu (November 2026)

JanitorAI now exposes a **Thinking** control for proxy configurations. In the proxy's JanitorAI settings, enable the levels the selected upstream provider/model actually supports: **Off, Minimal, Low, Medium, High, Extra high, Max**. Leaving all levels disabled hides the Thinking control in chat. These checkboxes are configured in JanitorAI itself; the proxy cannot change the saved JanitorAI UI configuration.

When JanitorAI sends a level, this proxy accepts both the OpenAI-compatible `reasoning_effort` form and OpenRouter's `reasoning: {"effort": "..."}` form. The proxy understands either request shape and translates it for the internally selected provider, so both JanitorAI request-format modes can be received. OpenRouter receives its native effort values (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Direct DeepSeek requests are translated to DeepSeek's documented `thinking` toggle and supported effort values. Gemini 2.5 uses a model-appropriate thinking budget; Gemini 3+ uses only levels supported by the specific model. Gemini 3+ cannot fully disable thinking, and Gemini 2.5 Pro also cannot disable it, so an **Off** selection is clamped to the provider's lowest available setting for those models.

The request parser retains unknown top-level fields and complete message objects, including tool metadata, reasoning history, and multimodal content arrays. Built-in provider adapters forward recognized options and avoid blindly sending unknown keys that could make an upstream reject the request; the opt-in generic test relay forwards additional fields to its explicitly allowlisted target. This means the proxy can receive newer Janitor fields without rejecting them, while a particular upstream model still determines which options it can execute.

## Security and resource limits

- Request bodies are limited to 32 MiB by default (`GFJPROXY_MAX_REQUEST_BYTES`). Increase this only when your trusted use case genuinely needs larger histories.
- Browser CORS is limited to `https://janitorai.com` and `https://www.janitorai.com` by default. Add trusted origins with the comma-separated `GFJPROXY_CORS_ORIGINS` variable; setting it to `*` deliberately reopens cross-origin access.
- Production requires Redis, a persistent XUID secret of at least 32 UTF-8 bytes (`GFJPROXY_XUID_SECRET`), a public HTTPS URL (`GFJPROXY_EXTERNAL_URL`, or a platform-provided URL), and an encryption key for the Gemini CLI Keyring. Keep all secrets private and stable across deployments.
- Generate a Fernet encryption key with `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and set it as `GFJPROXY_KEYRING_ENCRYPTION_KEYS`. For rotation, provide a comma-separated list with the new key first and old keys after it; new credentials use the first key while old entries can still be decrypted. Remove old keys only after credentials have been re-saved or expired. Legacy plaintext Keyring entries are migrated to encrypted, HMAC-named Redis entries the first time their existing proxy key is used; entries that fail JSON validation must be recreated.
- Gemini CLI Keyring credentials are encrypted before persistent Redis storage, expire after 90 days by default, and can be removed with `POST /keyring/revoke` using the proxy key in `Authorization: Bearer <key>`. Local revocation always happens; Google token revocation is best-effort.
- Proxy requests are rate-limited by client IP before JSON parsing and by a stable HMAC-derived API-key identity after authentication (`GFJPROXY_RATE_LIMIT`, `GFJPROXY_USER_RATE_LIMIT`). JanitorAI may share egress IPs, so the IP limit is intentionally generous. `GFJPROXY_TRUSTED_PROXY_HOPS` defaults to `0`; set it only to the exact number of trusted reverse-proxy hops so `X-Forwarded-For` cannot be spoofed. The Render blueprint sets this to `1` for its platform proxy.
- Active streams and Gemini CLI Keyring operations use shared Redis-backed concurrency leases (`GFJPROXY_MAX_ACTIVE_STREAMS`, default 32; `GFJPROXY_MAX_ACTIVE_KEYRING`, default 2), so limits apply across Gunicorn workers. User records expire after 30 days; Keyring credentials expire after 90 days by default (`GFJPROXY_KEYRING_TTL_SECONDS`). Aggregate statistics are best-effort and cannot fail a completed model response.
- The generic `proxy/` provider is disabled by default and is forcibly disabled in production because it can make outbound requests. For local development testing only, set `GFJPROXY_DEVELOPMENT=1`, `GFJPROXY_ENABLE_TEST_PROXY=1`, and list exact trusted HTTPS hostnames in `GFJPROXY_TEST_PROXY_ALLOWED_HOSTS` (comma-separated). Private, loopback, local, and reserved targets are rejected.
- Gemini CLI credential submissions are capped at 128 KiB (`GFJPROXY_KEYRING_MAX_REQUEST_BYTES`) and limited by a shared per-IP rate limit and a shared Redis-backed concurrency cap. Google ID tokens are verified with Google before a persistent key is issued. Credential responses are marked `Cache-Control: no-store`.
- New user profiles are persisted only after a provider returns a successful response; upstream errors other than an explicit authentication failure are treated as inconclusive and do not mark a key valid.
- API-key rotation lists accept up to 10 keys by default (`GFJPROXY_MAX_API_KEYS`, configurable up to 50). Only one completion choice (`n=1`) is supported.
- `/live` is a process liveness check, `/ready` verifies the configured storage dependency, and both `/diagnostics` and `/stats` require `Authorization: Bearer <GFJPROXY_STATS_TOKEN>`. Without a token, these operational endpoints return 404. Use a random token of at least 32 UTF-8 bytes; leave it unset to keep both endpoints private and inaccessible.
- Google Gemini uses the provider's default safety settings unless the operator explicitly enables `GFJPROXY_GEMINI_DISABLE_SAFETY_FILTERS=1`. Google may still enforce platform-level restrictions.

## Running locally

To run GeminiForJanitors on your desktop computer or on your phone, you need three things:

- `uv` with Python 3.13 or greater installed.
- A program that can generate tunnel URLs for your proxy, such as `cloudflared` or `localtunnel`.
- A copy of GeminiForJanitors' source code, which you can get through `git` or by manually downloading and unzipping the source from GitHub.

To run the proxy locally, you should know how to use the command line, such as `cmd.exe` or `powershell.exe`/`pwsh.exe` on Windows, or the terminal on Linux/MacOS, or Termux on Android.

### Installing `uv` and Python

Go to https://docs.astral.sh/uv/getting-started/installation/ and follow the guide for your operating system. In the case of Termux, you should instead run `pkg install -y uv python`. After that, you should then be able to run `uv` from the command line.

Next, run this command and take note of what Python version(s) you have installed:

```sh
uv python list
```

If you don't have any Python version installed, run this command:

```sh
uv python install 3.13
```

### Installing a Tunneling Program

To use the proxy from outside your local network, you need a program that can tunnel external connections into your device for the proxy to handle. Programs such as `cloudflared` or `localtunnel` can do this, as well as many others. GeminiForJanitors has special support for `cloudflared`, but any tunneling program that you can run on your device should work just fine.

To use `cloudflared`, go to https://github.com/cloudflare/cloudflared/releases/ and download the appropriate executable for your operating system. In the case of Termux, you should instead run `pkg install -y cloudflared`.

Take note of the location where you downloaded the executable, e.g. `C:\Users\YourName\Downloads\cloudflared-windows-amd64.exe`. To get the location on Termux, you can run `type cloudflared` which should give you something like this:

```
cloudflared is hashed (/data/data/com.termux/files/usr/bin/cloudflared)
```

In the case of other tunneling programs, you might have to open two separate command lines: one for running GeminiForJanitors, and one for running the tunnel. The exact commands depend on the program. With `localtunnel`, for example, you need to install NodeJS and `npm`, then run `npm install -g localtunnel`, then on the second command line run:

```sh
lt --port 5000
```

After starting GeminiForJanitors.

### Downloading GeminiForJanitors

If you have `git` installed on your command line, you can run the following command:

```
git clone --depth=1 https://github.com/vu5eruz/GeminiForJanitors.git
```

This will download a copy of GeminiForJanitors on your device, and you can update this copy by running `git pull` inside its folder.

Alternatively, you can open this link https://github.com/vu5eruz/GeminiForJanitors/archive/refs/heads/master.zip to download a copy. This is a zip file from which you can extract a folder with GeminiForJanitors' source code. This copy cannot be updated without downloading a new one.

### Running GeminiForJanitors

Make sure your command line's current working directory is within your copy's folder. This release adds the `cryptography` dependency for encrypted OAuth storage; refresh the dependency lock once after updating the source:

```sh
uv lock --upgrade-package cryptography
uv sync
```

By default, GeminiForJanitors expects to have a Redis database. This is not necessary for running locally, so to disable this, you need to run the following command depending on your operating system:

```sh
# if you are on Linux/MacOS/Termux
export GFJPROXY_DEVELOPMENT=y
```

```bat
:: if you are on Windows using cmd.exe
set GFJPROXY_DEVELOPMENT=y
```

```powershell
# if you are using powershell.exe/pwsh.exe
$env:GFJPROXY_DEVELOPMENT = 'y'
```

If you are using `cloudflared`, you need to set `GFJPROXY_CLOUDFLARED` to the location of the executable, as follow:

```sh
# if you are on Linux/MacOS/Termux
export GFJPROXY_CLOUDFLARED='/data/data/com.termux/files/usr/bin/cloudflared'
```

```bat
:: if you are on Windows using cmd.exe
set GFJPROXY_CLOUDFLARED=C:\Users\YourName\Downloads\cloudflared-windows-amd64.exe
```

```powershell
# if you are using powershell.exe/pwsh.exe
$env:GFJPROXY_CLOUDFLARED = 'C:\Users\YourName\Downloads\cloudflared-windows-amd64.exe'
```

After that, you are ready to run GeminiForJanitors. On Termux, you might have issues running the proxy since your installed Python version might not be 3.13; in this case, make sure to include the `--python 3.13` part, and change `3.13` to whichever version you have installed. If you have Python 3.13 installed, you can omit it.

```sh
uv run --python 3.13 --no-dev flask --app "gfjproxy.app:create_app()" run -h 127.0.0.1 -p 5000
```

## Deploying on Railway

You must first create a Railway account. On the free tier, its resource limits get reduced after one month, but it should always be capable of hosting one proxy instance. Once you are logged in, go to https://railway.com/deploy/iV1PVj and then press **Deploy Now**.

<img src="images/railway-1.jpg" width="45%" />

If you see this next screen, press **Deploy**.

<p align="center">
<img src="images/railway-2a.jpg" width="45%">
&nbsp; &nbsp;
<img src="images/railway-2b.jpg" width="45%">
</p>

With this, your proxy should be up and running shortly. Once it is done deploying, tap on the cube icon that says **vu5eruz/geminiforjanitors:master** to open your service settings.

<img src="images/railway-3.jpg" width="45%" />

In your service settings, you can copy and paste your proxy's URL. It is ready to use, however, the proxy will say it is hosted by Anonymous; if you want to change that, go to **Variables**.

<img src="images/railway-4.jpg" width="45%" />

Here, configure the proxy secrets. Keep the generated `GFJPROXY_REDIS_URL` and `GFJPROXY_XUID_SECRET` stable; changing them resets stored user identity and settings. Add `GFJPROXY_KEYRING_ENCRYPTION_KEYS` as a new variable. Generate its value locally with `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Do not share this key or commit it. Also ensure a public domain is enabled under Railway Networking; Railway exposes it as `RAILWAY_PUBLIC_DOMAIN`. If that variable is unavailable, set `GFJPROXY_EXTERNAL_URL` to the full `https://` URL of the service. Optionally set `GFJPROXY_STATS_TOKEN` to a separate random secret of at least 32 bytes to access `/stats` and `/diagnostics`.

<img src="images/railway-5.jpg" width="45%" />

Put `GFJPROXY_ADMIN` as the variable name. Then put your contacts into the value, such as Discord or JanitorAI handles or just your name, and press **Add**.

<img src="images/railway-6.jpg" width="45%" />

After you are done, press **Deploy** to commit the changes, then wait for your proxy to update.

<img src="images/railway-7.jpg" width="45%" />

## Deploying on Render

You must first create a Render account, bound to a monthly 5 GB bandwidth quota if you use the free tier, with which you will be able to host one proxy instance. If you see this screen after signing in, press **Skip**.

<img src="images/render-1.png" />

You should make it to your dashboard or workspace page, then go to the **Blueprints** tab.

<img src="images/render-2.png" />

Once you are in the New Blueprint page, copy-paste https://github.com/vu5eruz/GeminiForJanitors into the **Public Git Repository** field and press **Continue**.

<img src="images/render-3.png" />

Put "gfjproxy" (without quotes) into **Blueprint Name**.

Put your contacts into the value of **GFJPROXY_ADMIN**, such as your Discord or JanitorAI handles or just your name, otherwise your proxy will say it is hosted by Anonymous.

Put how long the cooldown time will be _in seconds_ into the value of **GFJPROXY_COOLDOWN**. This will help reduce the load on your proxy if you have a large number of users and you are bound to the 5 GB bandwidth quota.

If you have a Render API key for your account (you can get one in https://dashboard.render.com/u/settings?add-api-key), you can put it into the value of **GFJPROXY_RENDER_API_KEY** to make your proxy track its own bandwidth usage, enabling _adaptive cooldown_.

<img src="images/render-4.png" />

With this, your proxy should be up and running shortly. If you go back to your dashboard/workspace, you can click on **GeminiForJanitors** (not to be confused with _GeminiForJanitors-redis_) and see your URL, as well as have access to the proxy's Logs and Metrics tabs.

<img src="images/render-5.png" />

<img src="images/render-6.png" />

Use the **Logs** tab to see how people use your proxy and diagnose any errors. Use the **Metrics** tab to see how much bandwidth has been used.

You can change the cooldown time anytime by going into the **Environment** tab and changing the value of GFJPROXY_COOLDOWN.

## Adaptive Cooldown

It is possible to make the proxy apply a cooldown only if the bandwidth usage is above a given value by configuring the GFJPROXY_COOLDOWN value. For example, consider the following _cooldown policy_:

- Apply a 30-seconds cooldown by default.
- Apply a 60-seconds cooldown if bandwidth usage is above 70 GB.
- Apply a 90-seconds cooldown if bandwidth usage is above 80 GB.

To set up such a policy, set GFJPROXY_COOLDOWN to:

```
30, 60:70, 90:80
```

Then deploy your instance. You can read the logs for `Using cooldown policy` to see if your changes have been applied.


## Groq

Use the normal provider/model syntax:

- API key: `groq/gsk_...` (or a plain `gsk_...` key)
- Model: `groq/openai/gpt-oss-120b`

The model is **not hard-coded** in the proxy. JanitorAI's `model` value is passed through to Groq, so any compatible Groq model can be selected with `groq/<model-id>`.

## AMD Radeon Cloud

Use the normal provider/model syntax:

- API key: `radeon/rc-...` (or a plain `rc-...` key)
- Model: `radeon/DeepSeek-V4-Flash`

The model is **not hard-coded** in the proxy. JanitorAI's `model` value is passed through to AMD Radeon Cloud unchanged, so use the current model ID from AMD's `/v1/models` catalog.


## Gemini CLI Keyring maintenance

To revoke a Keyring API key, send a POST request to `/keyring/revoke` with the complete proxy API key in the Authorization header:

```sh
curl -X POST "https://YOUR-PROXY-URL/keyring/revoke" \
  -H "Authorization: Bearer gfjproxy.gemini_cli.YOUR-KEY"
```

The credentials are removed from the proxy even if Google's revocation endpoint is temporarily unavailable. Treat the generated API key as a secret: anyone possessing it can use and revoke the associated Gemini CLI credentials.
