# infra2-sdk (`v4.15.3`)

Standalone runtime contracts and open-protocol adapters for `infra2`, consumer applications, and `canary/todo`.

## 1. Architecture & Guarantees

- **Strict bottom-up DAG across seven public modules (`infra2_sdk.*`)**:
  - `_core` (`0` internal imports) -> `_schema_gate` (`_core`), `_telemetry_runtime` (`_core`)
  - `config` (`_core`) -> `telemetry` (`_core`, `_telemetry_runtime`, `config`)
  - `http` (`_core`, `telemetry`)
  - `service` (`_core`, `_telemetry_runtime`, `config`, `telemetry`)
  - `storage` (`_core`)
  - `llm` (`_core`, `telemetry`)
  - `delivery` (`_core`, `_schema_gate`)
- **Minimal zero-I/O core (`infra2_sdk._core`)**: depends only on `pydantic>=2.7,<3`, `pyyaml>=6.0,<7`, and `opentelemetry-api>=1.24,<2`. Importing any module performs zero disk, network, or global provider I/O.
- **Unchanged open-source interfaces**: callers use `opentelemetry` (`trace`, `metrics`), `logging`, `structlog`, `httpx`, `FastAPI`, `psycopg`, `redis`, `boto3`, and `pydantic-ai` directly while the SDK injects `infra` schemas, redaction, and correlation.
- **Single-direction derivation**: process configuration derives once from environment variables and manifests and flows forward through telemetry, HTTP, FastAPI service, storage, LLM, and delivery hooks.

## 2. Installation Extras

| Install Spec | Packages Added | Capabilities Unlocked |
|---|---|---|
| `infra2-sdk==4.15.3` | `pydantic`, `pyyaml`, `opentelemetry-api` | All 7 modules: `config` & `delivery` contracts/CLIs, `service.ProbeResult`, native OTel proxy/no-op API, stdout JSON logs when OTLP is unset |
| `infra2-sdk[telemetry]==4.15.3` | `opentelemetry-sdk/exporter-otlp-proto-http/instrumentation-logging` | OTLP HTTP export (traces, metrics, logs + `OTEL_EXPORTER_OTLP_HEADERS`) for `Telemetry.init`, `bind_log_context`, `current_request_id`, `redact` |
| `infra2-sdk[http]==4.15.3` | `httpx` | `create_http_client`, `create_async_http_client` (with transport retries, proxy mount wrapping, `**client_kwargs`, and trace/request-ID propagation), `RateLimitWindow` |
| `infra2-sdk[fastapi]==4.15.3` | `fastapi`, `uvicorn[standard]`, `telemetry`, `http` | `service.init_service` (one route `/health` with a result cache, `app.state.health_report`, OTel `_telemetry` lifespan, probe exclusion, `X-Request-ID`), `service.sse_response`, `service.serve` |
| `infra2-sdk[postgres]==4.15.3` | `psycopg[binary]` | `storage.Postgres` (`.dsn`, `.connect()`, `.probe()`), `python -m infra2_sdk.delivery check-schema` |
| `infra2-sdk[redis]==4.15.3` | `redis` | `storage.Redis` (`.client()`, `.async_client()`, `.probe()`) |
| `infra2-sdk[s3]==4.15.3` | `boto3` | `storage.S3` (`.client(**kwargs)`, `.ensure_bucket()`, `.presign_get()`, `.probe()`) |
| `infra2-sdk[llm]==4.15.3` | `pydantic-ai-slim[openai,openrouter,zai]`, `telemetry` | `LlmSettings`, `DecodingSpec`, `create_llm_agent()`, `stream_text()` |
| `infra2-sdk[all]==4.15.3` | All optional extras | Full SDK runtime surface |

## 3. Public Module Surface (MECE 7-Module Contract — 30 Exports)

| Module | Ownership | Exports & CLI Entrypoints |
|---|---|---|
| `infra2_sdk.config` | Canonical environment tiers, 31-key `RuntimeEnvKey` & `SHARED_ENV`, v3 `EnvironmentManifest`, and startup checks | `EnvironmentField`, `EnvironmentManifest`, `EnvironmentTier`, `RuntimeEnvKey`, `SHARED_ENV`, `assert_env`, `resolve_tier`; CLI `python -m infra2_sdk.config {export\|check}` |
| `infra2_sdk.telemetry` | `Telemetry.init(name)`: JSON logs and an OTLP HTTP export that the standard OpenTelemetry variables configure (`OTEL_EXPORTER_OTLP_ENDPOINT`, `_HEADERS`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_*_EXPORTER=none`, `OTEL_SDK_DISABLED`, the sampler and interval variables). No endpoint: no export, also in production. A provider that the application set stays. The exporter of the SDK redacts span names, attributes, events, links and status text, and each log record; a span processor that the application adds sees the span before that, and metric attributes are not redacted. A flush waits 5 s at most, and the shutdown at exit 5 s at most, for the three providers together. Context propagation and secret scrubbing | `Telemetry`, `bind_log_context`, `current_request_id`, `redact` |
| `infra2_sdk.http` | Outbound `httpx` client factories with transport/mount retries, `**client_kwargs`, correlation headers, and sliding-window rate limiter | `RateLimitWindow`, `create_async_http_client`, `create_http_client` |
| `infra2_sdk.service` | FastAPI `/health` bootstrap (`ProbeResult`): `/health` is the one health route (200 or 503); it runs the checks at the same time (`check_timeout_seconds` each, default 2) and then `health_extra`, keeps the result for `cache_seconds` (default 5), and gives a sync probe that has not returned no second thread, fail-before-headers SSE responses, and uvicorn runner (`serve(..., environ=...)`) | `ProbeResult`, `init_service`, `serve`, `sse_response` |
| `infra2_sdk.storage` | Symmetrical PostgreSQL, Redis, and S3 standard-package client adapters and readiness probes | `Postgres`, `Redis`, `S3` |
| `infra2_sdk.llm` | `LlmSettings`, `DecodingSpec`, and `create_llm_agent()`: a native `pydantic_ai.Agent` with a call site, spans without content, the metric `gen_ai.client.operation.duration`, and `RetryOnModelErrors` (`max_attempts`, backoff from 0.5 s to 8 s; a provider wait of up to 8 s is used, and a longer wait raises the error at once). A failed request raises the error class of `pydantic_ai` (for example `ModelRateLimitError`, `ModelHTTPError`); its message is the class name, the HTTP status and the provider code. The response body, the prompt in it and each credential of the headers do not stay on the error. Each exception that is not a `ModelAPIError` passes unchanged and can hold text of the model or of the provider. `FallbackModel` is refused: use the `ModelFallback` capability. Test for a transient error with `isinstance(error, pydantic_ai.capabilities.TRANSIENT_MODEL_ERRORS)`. Use one agent for each call site, in one event loop: its requests share connections. Use `async with agent:` for an agent that lives for one call. `stream_text()` gives each delta when it arrives. Pass `usage_limits` to `agent.run()` | `DecodingSpec`, `LlmSettings`, `create_llm_agent`, `stream_text` |
| `infra2_sdk.delivery` | Lazy `stages.yaml` policy (`CELL_POLICIES`) & metadata (`STAGE_METADATA`), schema v3 `RuntimeHooksManifest`, `CheckRow.resolve_cells()`, poll & schema gate CLI | `CELL_POLICIES`, `CellPolicy`, `CheckRow`, `RuntimeHooksManifest`, `STAGE_METADATA`; CLI `python -m infra2_sdk.delivery {check-hooks\|poll\|check-schema}` |

## 4. Quickstart

### HTTP Service (`config` + `service`)

```python
from fastapi import FastAPI
from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import ProbeResult, init_service, serve

manifest = EnvironmentManifest.from_model(Settings, source="app/api")
assert_env(manifest)

app = FastAPI()
init_service(
    app,
    "my-api",
    manifest=manifest,
    checks={"cache": lambda: ProbeResult(name="cache", ok=True, detail="ok")},
)
serve(app)
```

### Worker Lifecycle, Storage & Outbound HTTP (`telemetry` + `storage` + `http`)

```python
from infra2_sdk.http import create_http_client
from infra2_sdk.storage import Postgres, Redis, S3
from infra2_sdk.telemetry import Telemetry, bind_log_context, redact

with Telemetry.init("my-worker"), bind_log_context(job="sync"):
    pg = Postgres.from_env()
    rds = Redis.from_env()
    assert pg.probe().ok and rds.probe().ok
    with S3.from_env() as s3:
        s3.ensure_bucket()
        s3.client().put_object(Bucket=s3.bucket, Key="reports/latest.pdf", Body=b"pdf")
        signed = s3.presign_get("reports/latest.pdf", public=True)
    try:
        with create_http_client(timeout=5.0, max_attempts=3) as client:
            client.get(f"https://api.example.com/health?signed={signed}")
    except Exception as exc:
        raise RuntimeError(redact(exc)) from exc
```

### Guarded LLM Streaming (`llm` + `service`)

```python
from infra2_sdk.llm import DecodingSpec, LlmSettings, create_llm_agent, stream_text
from infra2_sdk.service import sse_response

agent = create_llm_agent(
    "api.summary",
    role="small",
    settings=LlmSettings.from_env(),
    decoding=DecodingSpec(decoding_version="v1", max_tokens=512),
)
return await sse_response(
    stream_text(agent, "Summarize today."),
    meta={"model": agent.model.model_name},
)
```

### CLI Entrypoints

| Command | Purpose & Key Flags | Exit Codes |
|---|---|---|
| `python -m infra2_sdk.config export <mod:Settings> --json <path> [--source <label>]` | Export Settings model as an `EnvironmentManifest` JSON file | `0` ok, `1` error |
| `python -m infra2_sdk.config check <mod:Settings> --json <path> [--source <label>]` | Fail if checked-in manifest differs from `<mod:Settings>` | `0` match, `1` drift |
| `python -m infra2_sdk.delivery check-hooks <manifest.json>` | Validate Schema v3 `RuntimeHooksManifest` and cell schedule | `0` valid, `1` invalid |
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--timeout-seconds 60] [--interval-seconds 2]` | Poll endpoint until HTTP 200 JSON (`ok=true` or healthy status) and version match | `0` healthy, `1` timeout |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--label <name>] [--metadata <mod:ATTR>] [--import <mod>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--timeout 15.0] [--json]` | Compare table names, column names and enum labels of the code with the database, and the Alembic heads when `--alembic-config` is given. It does not compare column types. Without `--alembic-config` the gate does not know if the release migrates: a table, column, enum type or enum label that the code does not know blocks with class `C`, and a missing enum type or label blocks. With a pending migration: the same unknown objects block with class `C`. With no pending migration: an unknown table or optional column is a report only; a missing column, a missing enum type or label, an unknown enum type or label, and an unknown column that needs a value block. No `--metadata` and no `--alembic-config`: not evaluated. An object that an extension owns never blocks. `--ignore-table` takes one table out of the comparison, on the code side and on the database side; the schemas and the enum types that the gate compares do not change. The JSON report states `checked`, `migrations_managed` and `blocking_reason`. | `0` ok, `1` blocked, `3` not evaluated |

## 5. Data Contracts & Environment Knobs

- **Canonical variable registry**: [`src/infra2_sdk/data/shared_env.yaml`](src/infra2_sdk/data/shared_env.yaml) (Schema v3) defines all 31 shared Python SDK variables across `runtime_identity` (including `PORT`), `telemetry`, `storage`, and `llm` (matched 1:1 by `config.RuntimeEnvKey` and lazy `config.SHARED_ENV`).
- **Delivery stage budgets**: [`src/infra2_sdk/data/stages.yaml`](src/infra2_sdk/data/stages.yaml) is the single source of stage cells, budgets, and capabilities (`delivery.CELL_POLICIES`, `delivery.STAGE_METADATA`).

## 6. Further Documentation & Canary Proof

- App onboarding and contract checklist: [docs/app-integration-contract.md](docs/app-integration-contract.md)
- Architectural charter and P1–P5 boundaries: [init.md](init.md)
- Development and release guide: [CONTRIBUTING.md](CONTRIBUTING.md)
- Canary Todo reference app: [canary/todo/README.md](canary/todo/README.md) (`pytest canary/todo/tests -q` and `scripts/check_canary_standalone.sh`)

## Compatibility

- Semantic versions govern the public Python and serialized JSON contracts.
- Default releases increment the patch number (`vX.Y.Z+1`); increment the minor number (`vX.Y+1.0`) when requested in task scope, and use a major release for incompatible wire changes across external consumers.
- Receivers validate each serialized contract's documented integer version field (`EnvironmentManifest.contract_version == 3`, `RuntimeHooksManifest.schema_version == 3`), rejecting booleans and unsupported values before side effects.
- Removed symbols and replacements are recorded in [CHANGELOG.md](CHANGELOG.md).
