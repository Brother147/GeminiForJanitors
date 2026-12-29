FROM ghcr.io/astral-sh/uv:0.13.9-python3.13-trixie-slim

WORKDIR /app

# cryptography is used to encrypt persistent Gemini CLI OAuth credentials.
# Regenerate a stale lockfile during image build, then install from that lock.
COPY pyproject.toml uv.lock ./
RUN uv lock --upgrade-package cryptography && uv sync --locked --no-dev --no-install-project

COPY gfjproxy ./gfjproxy

ARG GFJPROXY_BRANCH
ARG GFJPROXY_VERSION

ENV GFJPROXY_BRANCH=${GFJPROXY_BRANCH} \
    GFJPROXY_VERSION=${GFJPROXY_VERSION} \
    PATH="/app/.venv/bin:$PATH" \
    PORT=5000 \
    PYTHONUNBUFFERED=1

# The application does not need root access at runtime.
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app \
    && chown -R app:app /app
USER app

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/live', timeout=4).read()"

SHELL ["/bin/sh", "-c"]

CMD exec gunicorn -b 0.0.0.0:${PORT} -k gevent -w ${GFJPROXY_GUNICORN_WORKERS:-2} -t ${GFJPROXY_PROCESS_TIMEOUT:-300} "gfjproxy.app:create_app()"
