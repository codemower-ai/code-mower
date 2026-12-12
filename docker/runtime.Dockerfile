# syntax=docker/dockerfile:1.7
# Minimal, non-root Linux runtime container for the single-tenant
# Code Mower Operator pilot (Issue #1086).
#
# Security, pinning & privacy boundary:
# - Non-root execution with fixed UID/GID (default 10001:10001).
# - Read-only-filesystem compatible; durable state lives in /var/lib/code-mower.
# - Python build and runtime dependencies are explicitly version-pinned and
#   installed with --no-build-isolation --no-deps so rebuilds do not drift on
#   floating PyPI ranges.
# - For strict reproducible or air-gapped production rebuilds, override
#   PYTHON_IMAGE with an immutable @sha256:... digest and use a snapshot-backed
#   or internal Debian apt mirror (or promote a pre-built digest-pinned image).
# - Runtime credentials and optional provider CLIs are injected at runtime via
#   environment variables, secret file mounts, or /opt/code-mower/providers/bin.
# - Package-name-independent python -m code_mower.container_entrypoint entrypoint
#   and healthcheck (hydrating *_FILE runtime secrets in memory before exec).
# - No personal paths, tokens, or OAuth state are copied or baked into layers.
# - Contains no active mutation loop.

ARG PYTHON_IMAGE=python:3.12.10-slim-bookworm

FROM ${PYTHON_IMAGE} AS builder

ARG SETUPTOOLS_VERSION=80.9.0
ARG PYYAML_VERSION=6.0.3
ARG PACKAGING_VERSION=26.3

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
COPY docs ./docs
COPY integrations ./integrations

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir \
        "setuptools==${SETUPTOOLS_VERSION}" \
        "PyYAML==${PYYAML_VERSION}" \
        "packaging==${PACKAGING_VERSION}" \
    && /opt/venv/bin/pip install --no-cache-dir --no-build-isolation --no-deps .

FROM ${PYTHON_IMAGE} AS runtime

ARG CODE_MOWER_UID=10001
ARG CODE_MOWER_GID=10001

LABEL org.opencontainers.image.title="code-mower-runtime" \
      org.opencontainers.image.description="Non-root Linux runtime container for the Code Mower Operator pilot" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/codemower-ai/code-mower"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/codemower \
    PATH="/opt/code-mower/providers/bin:/opt/venv/bin:/usr/local/bin:/usr/bin:/bin" \
    CODE_MOWER_DATA_DIR=/var/lib/code-mower \
    CODE_MOWER_STATE_DIR=/var/lib/code-mower \
    CODE_MOWER_POSTURE=demonstrator \
    CODE_MOWER_CONTAINER_PROFILE=metadata-only \
    CODE_MOWER_WRITES_ENABLED=false

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        gh \
        git \
        ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${CODE_MOWER_GID}" --system codemower \
    && useradd \
        --uid "${CODE_MOWER_UID}" \
        --gid "${CODE_MOWER_GID}" \
        --system \
        --home-dir /home/codemower \
        --create-home \
        --shell /bin/sh \
        codemower \
    && mkdir -p \
        /var/lib/code-mower \
        /opt/code-mower/providers/bin \
        /run/code-mower \
    && chown -R "${CODE_MOWER_UID}:${CODE_MOWER_GID}" \
        /var/lib/code-mower \
        /home/codemower \
        /run/code-mower \
    && chmod 0750 /var/lib/code-mower /home/codemower /run/code-mower

COPY --from=builder --chown=root:root /opt/venv /opt/venv

USER ${CODE_MOWER_UID}:${CODE_MOWER_GID}
WORKDIR /var/lib/code-mower
VOLUME ["/var/lib/code-mower"]

STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD ["python", "-m", "code_mower.container_entrypoint", "doctor", "--container", "--healthcheck"]

ENTRYPOINT ["python", "-m", "code_mower.container_entrypoint"]
CMD ["doctor", "--container"]
