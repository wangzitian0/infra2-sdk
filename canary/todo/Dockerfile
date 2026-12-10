# Canary Todo image (wangzitian0/infra2-sdk#247, #324 Slice 11).
# Build context: the infra2-sdk repository root with the built wheel in dist/
# (`uv build --wheel`). The image installs that wheel, as an App does; .dockerignore keeps
# src/ out of the context. The dependencies come from uv.lock, so image tag vX.Y.Z runs the
# published SDK X.Y.Z.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock /tmp/sdk/
RUN uv sync --locked --no-dev --group canary \
      --extra fastapi --extra postgres --extra redis --extra s3 --extra llm \
      --no-install-project --project /tmp/sdk

COPY dist/ /tmp/dist/
RUN set -eu; \
    wheels="$(ls /tmp/dist/infra2_sdk-*-py3-none-any.whl)"; \
    test "$(printf '%s\n' "$wheels" | wc -l)" -eq 1; \
    uv pip install --no-cache --python /app/.venv/bin/python --no-deps "$wheels"; \
    rm -rf /tmp/dist /tmp/sdk

COPY canary/todo/app.py canary/todo/ui.py canary/todo/canary_settings.py \
     canary/todo/canary_schema.py canary/todo/worker.py canary/todo/gate.py \
     canary/todo/runtime-hooks.manifest.json canary/todo/alembic.ini /app/
COPY canary/todo/migrations /app/migrations

ENV PYTHONPATH=/app
EXPOSE 8000

CMD ["python", "app.py"]
