# Development container image for infra2-sdk Apps (docs/testkit.md, #497).
# Not a base image for deployment: it carries the toolchain shared across Apps beside the
# testkit stand-ins. Published for linux/amd64 and linux/arm64 on every SDK release.
FROM docker.io/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

LABEL org.opencontainers.image.source="https://github.com/wangzitian0/infra2-sdk"

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      git \
      libatomic1 \
      openssh-client \
      procps \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a /uv /uvx /usr/local/bin/
COPY --from=ghcr.io/astral-sh/ruff:0.15.7@sha256:9b93b72a8e1dab76d8baf633ae7988f241fb52c01371a4e175b2937ddcdbf4aa /ruff /usr/local/bin/ruff
COPY --from=docker.io/library/node:22-trixie-slim@sha256:45721e27b64d8e502e2f73c1662ecc4ec1e21da6c750402cbff7b508b4e42298 /usr/local/bin/node /usr/local/bin/node
COPY --from=docker.io/library/node:22-trixie-slim@sha256:45721e27b64d8e502e2f73c1662ecc4ec1e21da6c750402cbff7b508b4e42298 /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Chromium system libraries only; Apps install their own Playwright browser binaries (#497).
RUN DEBIAN_FRONTEND=noninteractive npx --yes playwright@1.66.1 install-deps chromium \
    && rm -rf /root/.npm /root/.cache/ms-playwright /tmp/* /var/lib/apt/lists/*

COPY --from=docker.io/oven/bun:1.2-slim@sha256:9654aa08d4b7e778b84148921bab8edc1409c8d0a85707b8c801dd7cf1878971 /usr/local/bin/bun /usr/local/bin/bun
RUN ln -s bun /usr/local/bin/bunx

COPY --from=docker.io/library/docker:28-cli@sha256:625d9431a9f54c5a2bc90f24f0e1c3d55b1349fd857dd85035f98c2c9acbdd4d /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker.io/docker/compose-bin:v5.8.1@sha256:37ba7d58d1177e10aa5a1bd0053aab6b8c4e09f20f24f5f27b5684bd430164cb /docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
RUN ln -s /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/bin/docker-compose

COPY --from=docker.io/rhysd/actionlint:1.7.9@sha256:a0383f60d92601e2694e24b24d37df7b6a40bed7cedbc447611c50009bf02d94 /usr/local/bin/actionlint /usr/local/bin/actionlint
COPY --from=docker.io/zricethezav/gitleaks:v8.24.2@sha256:b5918eb91b8d2473cec722f066abb4352e4ffdc4ec9f4283ec143aba9ec9ebc4 /usr/bin/gitleaks /usr/local/bin/gitleaks

RUN groupadd --gid 1000 dev \
    && useradd --create-home --home-dir /home/dev --shell /bin/bash --uid 1000 --gid 1000 dev \
    && mkdir -p /workspace \
    && chown dev:dev /workspace

USER dev
WORKDIR /workspace

# Default local testkit stand-in settings (mirroring src/infra2_sdk/data/testkit_app.yaml
# x-settings plus the TESTKIT_*_URL stand-in inspection URLs from services.check.environment
# and NO_PROXY="*"). NOTIFY_URLS is omitted because Dockerfile ENV cannot hold a literal newline
# for multi-line <tag>=<url> values without breaking infra2_sdk.notify.
# S3_PUBLIC_ENDPOINT uses the host-mapped stand-in address so presigned URLs work from the host
# browser; compose files override it to http://s3:9000 when a container opens them in-network.
# OPENPANEL_CLIENT_ID and LLM_API_KEY use literal defaults because Dockerfile ENV expands ${...}
# at build time.
ENV ENVIRONMENT=local_test \
    DATABASE_URL=postgresql://testkit:testkit-postgres@postgres:5432/testkit \
    REDIS_URL=redis://:testkit-redis@redis:6379/0 \
    S3_ENDPOINT=http://s3:9000 \
    S3_PUBLIC_ENDPOINT=http://127.0.0.1:29000 \
    S3_BUCKET=testkit \
    S3_ACCESS_KEY=testkit-s3 \
    S3_SECRET_KEY=testkit-s3-secret \
    OTEL_EXPORTER_OTLP_ENDPOINT=http://otlp:4318 \
    OPENPANEL_API_URL=http://openpanel:4400 \
    OPENPANEL_CLIENT_ID=testkit-client \
    LLM_PROVIDER=openai-compatible \
    LLM_BASE_URL=http://llm:8081/v1 \
    LLM_API_KEY=testkit-llm-key \
    LLM_LARGE_MODEL=testkit \
    LLM_SMALL_MODEL=testkit \
    PREFECT_API_URL=http://prefect:4200/api \
    TESTKIT_OTLP_SIGNALS_URL=http://otlp-signals:4319 \
    TESTKIT_OPENPANEL_URL=http://openpanel:4400 \
    TESTKIT_MAIL_URL=http://mail:8025 \
    TESTKIT_OAUTH_URL=http://oauth:8085 \
    NO_PROXY="*"

RUN uv --version \
    && node --version \
    && npm --version \
    && bun --version \
    && ruff --version \
    && actionlint -version \
    && gitleaks version \
    && docker --version \
    && docker compose version
