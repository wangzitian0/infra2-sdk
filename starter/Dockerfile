FROM docker.io/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY app.py settings.py schema.py alembic.ini env.manifest.json ./
COPY migrations ./migrations

ARG GIT_COMMIT_SHA=unknown
ENV GIT_COMMIT_SHA=${GIT_COMMIT_SHA} \
    PYTHONPATH=/app

RUN chown -R 65532:65532 /app
USER 65532:65532

EXPOSE 8000

CMD ["sh", "-c", "python -m infra2_sdk.config assert env.manifest.json && python -m infra2_sdk.delivery start-schema --metadata schema:METADATA --alembic-config alembic.ini && exec python /app/app.py"]
