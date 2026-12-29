# infra2-sdk

The runtime library that each App of the infra2 platform uses. Python 3.11 or later.
Releases: [latest](https://github.com/wangzitian0/infra2-sdk/releases/latest). History: [CHANGELOG.md](CHANGELOG.md).

The SDK has no deploy logic: Vault, Traefik, deploy Compose files and the release train are in
infra2. The only Compose files here are those of the test stand-ins ([docs/testkit.md](docs/testkit.md)).

## Rules

The SDK and its reference App, the [Canary Todo](canary/todo/README.md), are the model for
an App of the platform. Each rule names its proof.

1. **Standard packages stay visible.** The SDK gives the standard object: `httpx.Client`, a
   `psycopg` connection, a `redis` client, a `boto3` client, a `pydantic_ai.Agent`. The App
   calls OpenTelemetry, `logging` and FastAPI directly.
2. **A small public surface.** One module for each need of an App (see Modules). A name that
   is not in the `__all__` of its module is private. Proof: `tests/test_architecture_guards.py`.
3. **An import loads no data.** Importing a module reads no data file of the SDK.
   Proof: `test_zero_import_time_io_and_lazy_metadata`.
4. **No secret leaves.** JSON logs, the spans that the SDK exports, the errors of the storage
   adapters and of `pydantic_ai` providers, and `to_dict()` hide credentials. Proof: the
   redaction tests of `telemetry`, `storage` and `llm`.
5. **A failure names its cause.** `/health` gives 200 with `status: "degraded"` and sanitized check
   states in `checks`. `assert_env` stops the start and names each missing variable.
6. **Each release runs in an App first.** The Canary image of a release runs that SDK version.
   CI runs it with the stand-ins of `testkit`; infra2 Staging runs it
   with a real LLM call.

## Install

Pin the wheel of one GitHub release, and only the extras that the App calls:

    infra2-sdk[fastapi,postgres] @ https://github.com/wangzitian0/infra2-sdk/releases/download/vX.Y.Z/infra2_sdk-X.Y.Z-py3-none-any.whl

| Extra | Adds | For |
|---|---|---|
| none | `pydantic`, `pyyaml`, `opentelemetry-api` | `config`, `analytics`, `delivery` without a database, `testkit`, JSON logs |
| `telemetry` | OpenTelemetry SDK, OTLP HTTP exporter, logging instrumentation | OTLP export |
| `http` | `httpx` | `http` |
| `fastapi` | `fastapi`, `uvicorn[standard]`, `httpx`, the `telemetry` packages | `service` |
| `postgres` | `psycopg[binary]`, `psycopg-pool` | `storage.Postgres`, `delivery check-schema` |
| `redis` | `redis` | `storage.Redis` |
| `s3` | `boto3` | `storage.S3` |
| `auth` | `fastapi-users[redis,sqlalchemy]`, SQLAlchemy 2.0, `limits`, `fastapi`, the `postgres` and `redis` packages | `auth` |
| `llm` | `pydantic-ai-slim[openai,openrouter,zai]`, the `telemetry` packages | `llm` |
| `jobs` | `prefect-client` | `jobs` |
| `notify` | `apprise` | `notify` |
| `all` | each extra above | — |

## Quick start

`tests/test_readme_examples.py` runs both examples in CI.

An HTTP App: it declares its variables, stops when one is missing, and reports its database
in `/health`.

```python
from fastapi import FastAPI
from pydantic import BaseModel, Field

from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import init_service, serve
from infra2_sdk.storage import Postgres


class Settings(BaseModel):
    database_url: str = Field(description="PostgreSQL URL", json_schema_extra={"sensitive": True})


manifest = EnvironmentManifest.from_model(Settings, source="orders-api")
assert_env(manifest)  # Stops the start and names each missing variable.
db = Postgres.from_env()

app = FastAPI()
init_service(app, "orders-api", manifest=manifest, checks={"postgres": db.probe})


@app.get("/orders/count")
def count_orders() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM orders").fetchone()[0]


if __name__ == "__main__":
    serve(app)
```

A worker: one span and one log context for a job, and an HTTP call that tries a transient
failure again.

```python
import os

from opentelemetry import trace

from infra2_sdk.http import create_http_client
from infra2_sdk.telemetry import Telemetry, bind_log_context

tracer = trace.get_tracer("price-sync")

with Telemetry.init("price-sync"), create_http_client(timeout=5.0, max_attempts=3) as client:
    with tracer.start_as_current_span("sync"), bind_log_context(job="prices"):
        prices = client.get(os.environ["PRICES_URL"]).json()
```

## Modules

Each need of an App on the platform has one module, and each module has one need. A module
does only its job: the "Not here" line of its document names the module that does the next job.
Each module has one document: its public names, how it behaves, and its commands.

| Need of an App | Module | An App uses it to | Extra | Document |
|---|---|---|---|---|
| Configuration | `config` | declare its environment variables and check them at start | none | [docs/config.md](docs/config.md) |
| Engineering observability | `telemetry` | write JSON logs and export OpenTelemetry traces, metrics, and logs without secrets | `telemetry` for the OTLP export | [docs/telemetry.md](docs/telemetry.md) |
| Product analytics | `analytics` | send OpenPanel `/track` product events without blocking or leaking PII | none | [docs/analytics.md](docs/analytics.md) |
| Calls to other services | `http` | call HTTP services with retries and request IDs | `http` | [docs/http.md](docs/http.md) |
| Requests to the App, and its health | `service` | serve the health routes `/health` and `/api/health`, and SSE streams from FastAPI | `fastapi` | [docs/service.md](docs/service.md) |
| Data stores | `storage` | connect to PostgreSQL, Redis and S3, and check them | `postgres`, `redis`, `s3` | [docs/storage.md](docs/storage.md) |
| Accounts of its users | `auth` | let people register and sign in with an email and a password | `auth` | [docs/auth.md](docs/auth.md) |
| LLM calls | `llm` | call an LLM through `pydantic_ai`, with safe errors and retries | `llm` | [docs/llm.md](docs/llm.md) |
| Background and scheduled jobs | `jobs` | queue background jobs, schedule cron jobs, and run a worker on Prefect | `jobs` | [docs/jobs.md](docs/jobs.md) |
| Notifications | `notify` | send email, Feishu, Discord, and JSON webhook messages through Apprise | `notify` | [docs/notify.md](docs/notify.md) |
| Checks before and after a deploy | `delivery` | run the checks of each stage with one command, and check its database schema before a deploy | none; `postgres` for `check-schema` | [docs/delivery.md](docs/delivery.md) |
| Stand-ins for tests | `testkit` | start PostgreSQL, Redis, S3, OTLP, OpenPanel, model and Prefect stand-ins for its tests | none, and Docker | [docs/testkit.md](docs/testkit.md) |

## More

| Question | Where |
|---|---|
| What does a clean new App look like? | [starter/README.md](starter/README.md) |
| What does a complete platform Canary App look like? | [canary/todo/README.md](canary/todo/README.md) |
| How does a Next.js / TypeScript frontend connect? | [docs/frontend.md](docs/frontend.md) |
| How does an App cut its release tag from the Preview verdict? | [docs/app-release-tag.md](docs/app-release-tag.md) |
| How does an App publish only the images that passed its journeys? | [docs/app-images.md](docs/app-images.md) |
| What changed in a release? | [CHANGELOG.md](CHANGELOG.md) |
| How do I change the SDK or release it? | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Which variables does the SDK read? | [src/infra2_sdk/data/shared_env.yaml](src/infra2_sdk/data/shared_env.yaml) |
| Which stages and budgets does delivery use? | [src/infra2_sdk/data/stages.yaml](src/infra2_sdk/data/stages.yaml) |

## Versions

- A release tag `vX.Y.Z` equals `version` in `pyproject.toml`, and points to a commit with a
  green CI push run. A tag of the line of `main` (or of a newer line) points to a commit on
  `main`. A tag of an older line `X.Y` points to a commit on its maintenance branch
  `release/X.Y`. The release workflow refuses another tag. Only a tag on `main` becomes the
  latest GitHub release.
- An older line gets security fixes from its branch `release/X.Y`: the steps are in
  [CONTRIBUTING.md](CONTRIBUTING.md#maintenance-lines).
- A minor line `X.Y` is what an App pins and what infra2 runs one Canary for. A change that
  removes, renames or narrows a public name, a parameter, a CLI option or a manifest key, or that
  rejects an input the line accepted, starts the next minor line `X.Y+1.0`.
- A patch release `X.Y.Z+1` removes, renames and narrows no public name, parameter, option or
  manifest key, and rejects no input the line accepted; it may add a name that an App can ignore.
  It holds bug, security and compatible changes on the line of `main`, or on `release/X.Y` for an
  older line. Each change goes into the CHANGELOG.
- A minor line is not started without such an incompatible change: `scripts/check_minor_bump.py`
  refuses it in CI and in the release workflow, and names the patch version to use. A change
  that the check cannot see is declared in the CHANGELOG (`- **Incompatible**:`). A patch that
  breaks is reported, not refused.
- A pushed tag is never moved or reused. A bad release is replaced by the next patch, and its
  CHANGELOG section says not to adopt it (`4.17.0`).
- A serialized contract carries an integer version (`EnvironmentManifest.contract_version` and
  `RuntimeHooksManifest.schema_version` are 3); a receiver refuses another value.
