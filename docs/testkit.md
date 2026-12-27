# `infra2_sdk.testkit`

An App tests against stand-ins for the services that it talks to, and does not write its own.
They catch basic mistakes in what a client sends: a wrong path, bucket, key, payload or
credential. They need Docker with Compose (or Podman), and no extra of the SDK.

**Not here:** recorded model answers (`llm.LlmReplayServer`), deploy compose files (infra2), and
the App itself or its workers, which are images of the App.

## Commands

```bash
python -m infra2_sdk.testkit up postgres redis s3 otlp openpanel llm   # start, wait until healthy
python -m infra2_sdk.testkit down                                       # remove them and their data
python -m infra2_sdk.testkit compose-file                               # path of the compose file
```

`up` starts only the named stand-ins, in the Compose project `infra2-testkit`.
The module has no Python names to import.

## The stand-ins

Each address is on `127.0.0.1` after `up`, and under the service name inside a compose project.
Each password is public: use them for tests only.

| Name | What runs | Settings for the App |
|---|---|---|
| `postgres` | PostgreSQL 16 | `DATABASE_URL=postgresql://testkit:testkit-postgres@127.0.0.1:5432/testkit` |
| `redis` | Redis 7 | `REDIS_URL=redis://:testkit-redis@127.0.0.1:6379/0` |
| `s3` | [Versity S3 Gateway](https://github.com/versity/versitygw) on a directory | `S3_ENDPOINT=http://127.0.0.1:9000`, `S3_ACCESS_KEY=testkit-s3`, `S3_SECRET_KEY=testkit-s3-secret`; make the bucket with `S3.ensure_bucket()`; a bucket cannot be named `health` |
| `otlp` | OpenTelemetry Collector that writes to a file, and a reader of that file | `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318` (gRPC: 4317) |
| `openpanel` | a receiver of `/track` | `OPENPANEL_API_URL=http://127.0.0.1:4400` and any `OPENPANEL_CLIENT_ID` |
| `llm` | a receiver of `chat/completions` with one fixed answer | `LLM_BASE_URL=http://127.0.0.1:8081/v1` and any `LLM_API_KEY` |
| `prefect` | Prefect server on SQLite | `PREFECT_API_URL=http://127.0.0.1:4200/api`; the worker is the image of the App |

A port that is in use moves with `TESTKIT_<NAME>_PORT`, for example
`TESTKIT_POSTGRES_PORT=55432`; the others are `REDIS`, `S3`, `OTLP`, `OTLP_GRPC`,
`OTLP_SIGNALS`, `OPENPANEL`, `LLM` and `PREFECT`. `TESTKIT_PREFECT_IMAGE` gives another Prefect
image, so that the server matches the client of the App.

## Read what was received

| Request | Answer |
|---|---|
| `GET http://127.0.0.1:4319/signals` | `{"<service.name>": ["logs", "metrics", "traces"]}`: the signal types that the collector wrote for each service |
| `GET http://127.0.0.1:4400/received` | `{"accepted": [{"path", "body"}], "refused": [{"path", "why"}]}` of OpenPanel |
| `GET http://127.0.0.1:8081/received` | the same for the model |

A check asserts on `accepted`, and that `refused` is empty: a client often hides the error.
OpenPanel refuses a path other than `/track` (404), a request with no `openpanel-client-id`
(401), and a body with no `type` and `payload` or a `track` event with no name (400). The model
refuses another path (404), a request with no bearer key (401), and a body with no `model` or no
`messages` with a `role` (400). Neither compares the key or the client id with a value.

`TESTKIT_LLM_ANSWER` is the text of each model answer, `ok` when it is not set. For a request
with a tool, the text is the arguments of a call of the first tool, so an App with a structured
output sets it to the JSON of that output.

## In the compose file of an App

```yaml
include:
  - ${TESTKIT_COMPOSE:?set it to the output of python -m infra2_sdk.testkit compose-file}
services:
  web:
    build: .
    environment:
      DATABASE_URL: postgresql://testkit:testkit-postgres@postgres:5432/testkit
      OTEL_EXPORTER_OTLP_ENDPOINT: http://otlp:4318
    depends_on:
      postgres: {condition: service_healthy}
      otlp-signals: {condition: service_healthy}
```

```bash
export TESTKIT_COMPOSE="$(python -m infra2_sdk.testkit compose-file)"
docker compose up --wait web
```

`docker compose up web` starts `web` and what it depends on. A plain `docker compose up` starts
each stand-in but `prefect`. For the collector, depend on `otlp-signals`: the collector image
has no shell, so that service carries its health. Values such as `TESTKIT_LLM_ANSWER` come from
the shell, or from the `env_file` of the `include`
([canary/todo/compose.yaml](../canary/todo/compose.yaml) does this).

## In CI

```yaml
- run: python -m infra2_sdk.testkit up postgres s3
- run: pytest
  env:
    DATABASE_URL: postgresql://testkit:testkit-postgres@127.0.0.1:5432/testkit
```
