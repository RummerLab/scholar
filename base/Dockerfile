# syntax=docker/dockerfile:1
# Shared runtime for web + cron: Scrapling/Playwright needs Debian slim (not Alpine).
# The local Compose override tags this as scholar-base:latest; Bake links it directly.
# Debian 13 (trixie); pinned by multi-arch index digest (amd64 + arm64).
FROM python:3.15.3-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# curl: compose / Dockerfile web healthchecks.
# libatomic1: Playwright's bundled Node needs libatomic.so.1 (not covered by --with-deps).
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        ca-certificates \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# -l avoids oversized sparse lastlog files with high UIDs
RUN useradd -l -m -s /bin/bash app_user

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
COPY requirements.lock .

# Scrapling StealthyFetcher drives Patchright, whose Chromium build differs from
# Playwright's; --with-deps installs OS libs.
RUN mkdir -p /ms-playwright \
    && uv pip install --system --require-hashes --exclude-newer 3d -r requirements.lock \
    && python -m patchright install --with-deps chromium \
    && chown -R app_user:app_user /ms-playwright \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

RUN mkdir -p /app/scholar_data /app/cache /var/log \
    && chown -R app_user:app_user /app /var/log

# Compose `base` service uses command: ['true']; keep a harmless default.
CMD ["true"]
