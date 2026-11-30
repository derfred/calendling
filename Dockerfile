# syntax=docker/dockerfile:1

# ---------- builder: interpreter + venv ----------
FROM debian:trixie-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python

COPY .python-version ./
RUN uv python install

# Dependencies first so they cache independently of source changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

COPY README.md ./
COPY calendling ./calendling
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ---------- runtime ----------
FROM debian:trixie-slim

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/* && \
    groupadd -g 1001 app && useradd -u 1001 -g 1001 -M -s /usr/sbin/nologin app

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PATH=/app/.venv/bin:$PATH

# The venv's python symlinks into /opt/uv-python and script shebangs point at /app/.venv,
# so both keep the builder's paths.
COPY --from=builder /opt/uv-python /opt/uv-python
COPY --from=builder /app/.venv /app/.venv

# Numeric, for runAsNonRoot.
USER 1001:1001
EXPOSE 8000
CMD ["calendling", "serve", "--port", "8000"]
