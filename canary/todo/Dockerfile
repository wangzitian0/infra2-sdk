# Canary Todo image (wangzitian0/infra2-sdk#247, #324 Slice 11).
# Build context: the infra2-sdk repository root with the built wheel in dist/
# (`uv build --wheel`). The image installs that wheel, as an App does; .dockerignore keeps
# src/ out of the context. Third-party dependencies are exported without project metadata in
# a separate stage so SDK version bumps keep the heavy dependency layer cacheable on GHCR/VPS.
FROM docker.io/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS deps-export

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

WORKDIR /tmp/sdk
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --no-header --no-annotate --group canary \
      --extra fastapi --extra postgres --extra redis --extra s3 --extra llm --extra auth \
      --extra jobs --extra notify --output-file /tmp/requirements.txt

FROM docker.io/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH="/app/.venv/bin:$PATH"

COPY --from=deps-export /tmp/requirements.txt /tmp/requirements.txt
RUN uv venv /app/.venv \
    && uv pip install --no-cache --python /app/.venv/bin/python --require-hashes -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

COPY dist/ /tmp/dist/
RUN set -eu; \
    wheels="$(ls /tmp/dist/infra2_sdk-*-py3-none-any.whl)"; \
    test "$(printf '%s\n' "$wheels" | wc -l)" -eq 1; \
    uv pip install --no-cache --python /app/.venv/bin/python --no-deps "$wheels"; \
    rm -rf /tmp/dist

COPY canary/todo/app.py canary/todo/ui.py canary/todo/canary_settings.py \
     canary/todo/canary_schema.py canary/todo/worker.py canary/todo/gate.py \
     canary/todo/journey.py canary/todo/runtime-hooks.manifest.json \
     canary/todo/env.manifest.json canary/todo/alembic.ini /app/
COPY canary/todo/operations.py canary/todo/report.py canary/todo/demo_data.py \
     canary/todo/reminders.py canary/todo/feed.py /app/
# The check of a running App, and what only the App knows of its stand-ins (docs/testkit.md).
COPY canary/todo/components.py canary/todo/check.py canary/todo/testkit.env /app/
COPY canary/todo/migrations /app/migrations

ARG GIT_COMMIT_SHA=unknown
# Prefect keeps local state; the user of the image has no home to write.
ENV PYTHONPATH=/app \
    PREFECT_HOME=/tmp/prefect \
    GIT_COMMIT_SHA=${GIT_COMMIT_SHA}
USER 65532:65532

EXPOSE 8000

CMD ["sh", "-c", "python -m infra2_sdk.config assert /app/env.manifest.json && python -m infra2_sdk.delivery start-schema --manifest /app/runtime-hooks.manifest.json && exec python /app/app.py"]
