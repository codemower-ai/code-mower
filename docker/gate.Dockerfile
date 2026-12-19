# syntax=docker/dockerfile:1.7
# Portable, non-root, DB-free Code Mower GitHub App merge-bar container.
# Runs with zero disk persistence (compatible with --read-only rootfs) and
# supports both resident webhook+polling (`serve`) and single-shot (`reconcile --once`).

FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
COPY docs ./docs
COPY integrations ./integrations

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir ".[github-app]"

FROM python:3.12-slim AS runtime

LABEL org.opencontainers.image.title="code-mower-github-app" \
      org.opencontainers.image.description="DB-free GitHub App service credentials and deterministic event reconciliation for Code Mower" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/codemower-ai/code-mower"

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT="8080" \
    CODE_MOWER_GITHUB_APP_PROFILE="shadow" \
    CODE_MOWER_GITHUB_APP_POLL_INTERVAL_SECONDS="120"

RUN groupadd --gid 10001 --system codemower \
    && useradd --uid 10001 --gid 10001 --system --no-create-home --shell /usr/sbin/nologin codemower \
    && mkdir -p /data \
    && chown 10001:10001 /data \
    && chmod 0700 /data

COPY --from=builder --chown=root:root /opt/venv /opt/venv

USER 10001:10001
WORKDIR /

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "code_mower.github_app", "healthcheck", "--endpoint", "/livez"]

ENTRYPOINT ["python", "-m", "code_mower.github_app"]
CMD ["serve"]
