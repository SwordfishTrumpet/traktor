# syntax=docker/dockerfile:1

# Use the official Python image with uv pre-installed.
# Pinned by digest: the tag is mutable, so a retagged base would change the
# shipped image with no commit here, while .github/dependabot.yml already says
# base images are pinned by digest (issue #150). Dependabot proposes digest bumps.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Set SSL certificates environment
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
ENV REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
ENV CERTIFI_CERTIFICATE=/etc/ssl/certs/ca-certificates.crt

# Copy project files
# uv.lock is copied too: the install step below runs `uv sync --frozen`, which
# aborts when the lock file is missing from the build context (issue #56).
COPY pyproject.toml ./
COPY uv.lock ./
COPY README.md ./
COPY src/ ./src/

# Create a non-root user and necessary directories
RUN useradd -m -u 1000 traktor && \
    mkdir -p /data/logs /data/config && \
    chown -R traktor:traktor /app /data

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV UV_SYSTEM_PYTHON=1
ENV DOCKER_MODE=true

# Install Python dependencies using uv as traktor user.
# `--no-dev`: the runtime image has no use for pytest/mypy/stub packages.
USER traktor
RUN uv sync --no-dev --frozen

# certifi is a declared dependency, so `uv sync` already put a CA bundle in the
# venv. The image previously re-installed certifi and symlinked the distro bundle
# over its cacert.pem by hand, which silently broke whenever certifi changed its
# layout or the interpreter path moved. Keep the distro bundle authoritative via
# the env vars above instead.
USER root
RUN chown -R traktor:traktor /app/.venv
USER traktor

# Set the entrypoint
# --no-dev: without it, uv treats the dev group the build step deliberately
# skipped as a required sync and installs pytest/mypy at container start
# (issue #86).
ENTRYPOINT ["uv", "run", "--no-dev", "--python", "/usr/local/bin/python", "traktor"]

# Default command (can be overridden)
CMD []
