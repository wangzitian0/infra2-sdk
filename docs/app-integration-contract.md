# App Integration Contract (`v4.15.0`)

This contract defines how an application integrates with `infra2-sdk` `v4.15.0` ([README.md](../README.md) specifies extras and exports; `src/infra2_sdk/data/shared_env.yaml` and `stages.yaml` are the runtime data contracts).

1. **Pin one SDK release**:
   - Lock the exact wheel URL and SHA-256 from GitHub Releases (`wangzitian0/infra2-sdk`) and install only the extras the service calls (`[fastapi]`, `[postgres]`, `[redis]`, `[s3]`, `[llm]`, `[telemetry]`, `[http]`).

2. **Declare and validate configuration (`infra2_sdk.config`)**:
   - Declare canonical variable names from `RuntimeEnvKey` and `SHARED_ENV` (`src/infra2_sdk/data/shared_env.yaml`, `schema_version: 3`, 29 Python SDK keys).
   - Validate manifests offline with `config.EnvironmentManifest.from_model(Settings).validate_offline()`.
   - Enforce startup config and populate secret redaction via `config.assert_env(manifest)`.

3. **Configure telemetry, outbound HTTP, and FastAPI services (`infra2_sdk.telemetry`, `infra2_sdk.http`, `infra2_sdk.service`)**:
   - Workers: wrap execution in `telemetry.worker_run(name, manifest=..., strict=True)` (or `telemetry.init_worker(name, ...)`), enrich logs with `telemetry.bind_log_context(...)`, scrub values via `telemetry.redact(...)`, report dependency checks with `telemetry.ProbeResult`, and instrument spans/metrics via `telemetry.get_tracer()` / `telemetry.get_meter()`.
   - Outbound HTTP: create clients with `http.create_http_client(...)` / `http.create_async_http_client(...)`, execute retries via `http.request_with_retry()` / `http.async_request_with_retry()`, and bound call rates via `http.RateLimitWindow`.
   - HTTP apps: call `service.init_service(app, name, checks=..., manifest=...)` once to register `/livez`, `/readyz`, `/health`, `X-Request-ID` propagation, probe exclusion, and OTel lifespan; emit SSE streams with `service.sse_response(...)`; start with `service.serve(app)` (defaults port from `PORT`).

4. **Own storage adapters (`infra2_sdk.storage`)**:
   - Instantiate `Postgres.from_env()`, `Redis.from_env()`, and `S3.from_env()` using standard `psycopg`, `redis`, and `boto3` packages.
   - Use `.probe(write=True)` for `/readyz` readiness checks and `S3.presign_get(key, public=True)` with `S3_PUBLIC_ENDPOINT` for browser-facing object links; all storage `.probe()` errors scrub registered secrets automatically (pass direct adapter exceptions to `telemetry.redact()` before logging).

5. **Call LLMs through one guarded entrypoint (`infra2_sdk.llm`)**:
   - Build models with `llm.LlmSettings.from_env()`, versioned `llm.DecodingSpec`, and `llm.create_llm_agent(call_site, role=..., settings=..., decoding=...)` (auto-wires `http.create_async_http_client(propagate_trace=False)`, OTel `gen_ai.*` telemetry, contextvar `infra.llm.*` attributes, error scrubbing, and retries).
   - Stream deltas safely via `llm.stream_text()` and pass the iterator to `service.sse_response()` for HTTP 429/503 pre-header SSE responses.

6. **Declare and run delivery hooks and pre-deploy schema gate (`infra2_sdk.delivery`)**:
   - Declare Schema v3 `runtime-hooks.manifest.json` (`delivery.RuntimeHooksManifest`) against `delivery.CELL_POLICIES` (`stages.yaml`). Checks with `writes=True` are forbidden in `prod`.
   - Validate hooks manifests, poll live health, or run schema verification with `python -m infra2_sdk.delivery check-hooks|poll|check-schema` (requires `infra2-sdk[postgres]` for `check-schema`; exits `0` ok, `1` blocked, `3` not evaluated).
