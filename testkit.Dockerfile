# The image of the testkit (docs/testkit.md): the receivers of testkit.yaml and the check of the
# App template.
# Build context: the repository root with the built wheel in dist/ (`uv build --wheel`), as for
# the Canary image. The dependencies are the locked ones of the extras that the check uses.
FROM --platform=$BUILDPLATFORM docker.io/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS deps-export

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

WORKDIR /tmp/sdk
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --no-header --no-annotate \
      --extra telemetry --extra postgres --extra redis --extra s3 --extra llm \
      --output-file /tmp/requirements.txt

FROM docker.io/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

LABEL org.opencontainers.image.source="https://github.com/wangzitian0/infra2-sdk"

COPY --from=deps-export /tmp/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY dist/ /tmp/dist/
# testkit.yaml runs the receivers as `python /testkit.py`, so this image has that file too.
RUN set -eu; \
    pip install --no-cache-dir --no-deps /tmp/dist/infra2_sdk-*-py3-none-any.whl; \
    rm -rf /tmp/dist; \
    cp "$(python -c 'import infra2_sdk.testkit as t; print(t.__file__)')" /testkit.py; \
    mkdir -p /started; \
    chown 65532:65532 /started

USER 65532:65532
