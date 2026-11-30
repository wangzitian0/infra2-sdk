# infra2-sdk (`v4.15.0`)

Standalone runtime contracts and open-protocol adapters for `infra2`, consumer applications, and `canary/todo`.

## 1. Architecture & Guarantees

- **Strict bottom-up DAG across seven public modules (`infra2_sdk.*`)**:
  - `_core` (`0` internal imports) -> `_schema_gate` (`_core`)
  - `config` (`_core`) -> `telemetry` (`_core`, `config`)
  - `http` (`_core`, `telemetry`)
  - `service` (`_core`, `config`, `telemetry`)
  - `storage` (`_core`, `config`, `telemetry`)
  - `llm` (`_core`, `config`, `telemetry`, `http`)
  - `delivery` (`_core`, `_schema_gate`)
- **Minimal zero-I/O core (`infra2_sdk._core`)**: depends only on `pydantic>=2.7,<3` and `pyyaml>=6.0,<7`. Importing any module performs zero disk, network, or global provider I/O.
- **Standard open-protocol packages**: wraps `opentelemetry`, `httpx`, `fastapi`, `uvicorn`, `psycopg[binary]`, `redis`, `boto3`, and `pydantic-ai-slim[openai,openrouter,zai]` lazily without reimplementing wire protocols.
- **Single-direction derivation**: process configuration derives once from environment variables and manifests and flows forward through telemetry, HTTP, FastAPI service, storage, LLM, and delivery hooks.

## 2. Installation Extras

| Install Spec | Packages Added | Capabilities Unlocked |
|---|---|---|
| `infra2-sdk==4.15.0` | `pydantic`, `pyyaml` | All 7 modules: pure contracts (`config`, `delivery`), `ProbeResult`, `config` and `delivery` CLIs, no-op tracers/meters, stdout JSON logs when OTLP is unset |
| `infra2-sdk[telemetry]==4.15.0` | `opentelemetry-api/sdk/exporter-otlp-proto-http/instrumentation-logging` | OTLP HTTP export (traces, metrics, logs) for `init_worker`, `worker_run`, `get_tracer`, `get_meter`, `TelemetryProviders`, `redact` |
| `infra2-sdk[http]==4.15.0` | `httpx` | `create_http_client`, `create_async_http_client`, `request_with_retry`, `async_request_with_retry`, `RateLimitWindow` |
| `infra2-sdk[fastapi]==4.15.0` | `fastapi`, `uvicorn[standard]`, `telemetry`, `http` | `service.init_service` (`/livez`, `/readyz`, `/health`, OTel lifespan, `X-Request-ID`), `service.sse_response`, `service.serve` |
| `infra2-sdk[postgres]==4.15.0` | `psycopg[binary]` | `storage.Postgres` (`.dsn`, `.connect()`, `.probe()`), `python -m infra2_sdk.delivery check-schema` |
| `infra2-sdk[redis]==4.15.0` | `redis` | `storage.Redis` (`.client()`, `.probe()`) |
| `infra2-sdk[s3]==4.15.0` | `boto3` | `storage.S3` (`.raw`, `.ensure_bucket()`, `.put()`, `.get()`, `.delete()`, `.presign_get()`, `.probe()`) |
| `infra2-sdk[llm]==4.15.0` | `pydantic-ai-slim[openai,openrouter,zai]`, `http`, `telemetry` | `LlmSettings`, `DecodingSpec`, `create_llm_agent()`, `stream_text()` |
| `infra2-sdk[all]==4.15.0` | All optional extras | Full SDK runtime surface |

## 3. Public Module Surface (MECE 7-Module Contract — 36 Exports)

| Module | Ownership | Exports & CLI Entrypoints |
|---|---|---|
| `infra2_sdk.config` | Canonical environment tiers, 29-key `RuntimeEnvKey` & `SHARED_ENV`, v3 `EnvironmentManifest`, and startup checks | `EnvironmentField`, `EnvironmentManifest`, `EnvironmentTier`, `RuntimeEnvKey`, `SHARED_ENV`, `assert_env`, `resolve_tier`; CLI `python -m infra2_sdk.config {export\|check}` |
| `infra2_sdk.telemetry` | `ProbeResult`, `TelemetryProviders`, tracer/meter helpers, log context binding, scrubbing, and worker lifecycle | `ProbeResult`, `TelemetryProviders`, `bind_log_context`, `current_request_id`, `get_meter`, `get_tracer`, `init_worker`, `redact`, `worker_run` |
| `infra2_sdk.http` | Outbound `httpx` client factories, trace/request-ID propagation, sync/async retries, and sliding-window rate limiter | `RateLimitWindow`, `async_request_with_retry`, `create_async_http_client`, `create_http_client`, `request_with_retry` |
| `infra2_sdk.service` | Inbound FastAPI `/livez`/`/readyz`/`/health` bootstrap, fail-before-headers SSE responses, and uvicorn runner | `init_service`, `serve`, `sse_response` |
| `infra2_sdk.storage` | Symmetrical PostgreSQL, Redis, and S3 standard-package adapters and readiness probes | `Postgres`, `Redis`, `S3` |
| `infra2_sdk.llm` | `LlmSettings`, `DecodingSpec`, explicit call-site `create_llm_agent()` (`propagate_trace=False` HTTP), and delta streaming | `DecodingSpec`, `LlmSettings`, `create_llm_agent`, `stream_text` |
| `infra2_sdk.delivery` | Lazy `stages.yaml` policy (`CELL_POLICIES`), schema v3 `RuntimeHooksManifest`, cell routing, poll & schema gate CLI | `CELL_POLICIES`, `CellPolicy`, `CheckRow`, `RuntimeHooksManifest`, `resolve_check_cells`; CLI `python -m infra2_sdk.delivery {check-hooks\|poll\|check-schema}` |

## 4. Quickstart

### HTTP Service (`config` + `telemetry` + `service`)

```python
from fastapi import FastAPI
from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import init_service, serve
from infra2_sdk.telemetry import ProbeResult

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
from infra2_sdk.http import create_http_client, request_with_retry
from infra2_sdk.storage import Postgres, Redis, S3
from infra2_sdk.telemetry import bind_log_context, redact, worker_run

with worker_run("my-worker"), bind_log_context(job="sync"):
    pg = Postgres.from_env()
    rds = Redis.from_env()
    assert pg.probe().ok and rds.probe().ok
    with S3.from_env() as s3:
        signed = s3.presign_get("reports/latest.pdf", public=True)
    try:
        with create_http_client(timeout=5.0) as client:
            request_with_retry(client, "GET", f"https://api.example.com/health?signed={signed}")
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
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--timeout-seconds 60] [--interval-seconds 2]` | Poll health JSON endpoint until HTTP 200 (`ok != false`) and version match | `0` healthy, `1` timeout |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--label <name>] [--metadata <mod:ATTR>] [--import <mod>] [--alembic-config <ini>] [--timeout 15.0] [--json]` | Verify Postgres tables, set-membership enum labels, and Alembic heads | `0` ok, `1` blocked, `3` not evaluated |

## 5. Data Contracts & Environment Knobs

- **Canonical variable registry**: [`src/infra2_sdk/data/shared_env.yaml`](src/infra2_sdk/data/shared_env.yaml) (Schema v3) defines the 29 shared Python SDK variables across `runtime_identity`, `telemetry`, `storage`, and `llm` (matched 1:1 by `config.RuntimeEnvKey` and lazy `config.SHARED_ENV`).
- **Delivery stage budgets**: [`src/infra2_sdk/data/stages.yaml`](src/infra2_sdk/data/stages.yaml) is the single source of stage cells, budgets, and capabilities (`delivery.CELL_POLICIES`).
- **Additional runtime knob**:
  - HTTP server (`service.serve()`): `PORT` (defaults to `8000` when unset).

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
