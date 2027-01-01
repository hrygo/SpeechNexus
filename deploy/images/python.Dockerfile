# syntax=docker/dockerfile:1.18
FROM ghcr.io/astral-sh/uv:0.13.6 AS uv

FROM python:3.14.9-slim-bookworm AS workspace-base
COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY backend/README.md backend/pyproject.toml backend/
COPY execution-gateway/README.md execution-gateway/pyproject.toml execution-gateway/
COPY node-controller/README.md node-controller/pyproject.toml node-controller/
COPY packages/contracts/pyproject.toml packages/contracts/
COPY packages/media/README.md packages/media/pyproject.toml packages/media/source-inventory.json packages/media/
COPY packages/portable-sql/README.md packages/portable-sql/pyproject.toml packages/portable-sql/
COPY asset-inspector/README.md asset-inspector/pyproject.toml asset-inspector/
COPY backend/src backend/src
COPY execution-gateway/src execution-gateway/src
COPY node-controller/src node-controller/src
COPY packages/contracts/src packages/contracts/src
COPY packages/media/src packages/media/src
COPY packages/portable-sql/src packages/portable-sql/src
COPY packages/portable-sql/schema packages/portable-sql/schema
COPY packages/portable-sql/statements packages/portable-sql/statements
COPY asset-inspector/src asset-inspector/src

FROM python:3.14.9-slim-bookworm AS runtime-base
RUN groupadd --gid 10001 speechnexus \
    && useradd --uid 10001 --gid speechnexus --no-create-home --shell /usr/sbin/nologin speechnexus

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Target 1: Pure control/coordination/realtime-gateway/migrations runtime (zero PyAV / cpu-vad)
FROM workspace-base AS builder-control
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi; \
    uv sync --frozen --package speechnexus-backend --extra migrations --no-dev --no-editable

FROM runtime-base AS runtime-control
COPY --from=builder-control --chown=speechnexus:speechnexus /app/.venv /app/.venv
USER 10001:10001

# Target 2: Synchronous media probe, workbench export validation & asset inspection runtime
FROM workspace-base AS builder-workbench-media
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi; \
    uv sync --frozen --package speechnexus-backend --extra media --extra migrations \
    --package speechnexus-asset-inspector --no-dev --no-editable

FROM runtime-base AS runtime-workbench-media
COPY --from=builder-workbench-media --chown=speechnexus:speechnexus /app/.venv /app/.venv
USER 10001:10001

# Target 3: Compute-plane execution gateway + hash-pinned CPU VAD engine dependencies
FROM workspace-base AS builder-gateway
COPY deploy/engines/cpu-vad/requirements.txt /tmp/cpu-vad-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi; \
    uv sync --frozen --package speechnexus-gateway --all-extras --no-dev --no-editable \
    && uv pip install --python /app/.venv/bin/python --require-hashes \
       -r /tmp/cpu-vad-requirements.txt

FROM runtime-base AS runtime-gateway
COPY --from=builder-gateway --chown=speechnexus:speechnexus /app/.venv /app/.venv
USER 10001:10001

# Target 4 (default final stage when --target is omitted): backward-compatible all-in-one image
FROM workspace-base AS builder-all-in-one
COPY deploy/engines/cpu-vad/requirements.txt /tmp/cpu-vad-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi; \
    uv sync --frozen --all-packages --all-extras --no-dev --no-editable \
    && uv pip install --python /app/.venv/bin/python --require-hashes \
       -r /tmp/cpu-vad-requirements.txt

FROM runtime-base AS all-in-one
COPY --from=builder-all-in-one --chown=speechnexus:speechnexus /app/.venv /app/.venv
USER 10001:10001
