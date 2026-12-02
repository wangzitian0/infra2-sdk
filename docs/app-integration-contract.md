# App Integration Contract (`v4.15.2`)

This contract defines how an application integrates with `infra2-sdk` `v4.15.2` ([README.md](../README.md) specifies extras and exports; `src/infra2_sdk/data/shared_env.yaml` and `stages.yaml` are the runtime data contracts).

1. **Pin one SDK release**:
   - Lock the exact wheel URL and SHA-256 from GitHub Releases (`wangzitian0/infra2-sdk`) and install only the extras the service calls (`[fastapi]`, `[postgres]`, `[redis]`, `[s3]`, `[llm]`, `[telemetry]`, `[http]`).

2. **Declare and validate configuration (`infra2_sdk.config`)**:
   - Declare canonical variable names from `RuntimeEnvKey` and `SHARED_ENV` (`src/infra2_sdk/data/shared_env.yaml`, `schema_version: 3`, 31 Python SDK keys including `PORT`).
   - Validate manifests offline with `config.EnvironmentManifest.from_model(Settings).validate_offline()`.
   - Enforce startup config and populate secret redaction via `config.assert_env(manifest)`.

3. **Configure telemetry, outbound HTTP, and FastAPI services (`infra2_sdk.telemetry`, `infra2_sdk.http`, `infra2_sdk.service`)**:
   - Processes & workers: initialize once via `telemetry.Telemetry.init(name, manifest=...)` (or enter `with telemetry.Telemetry.init(...):`: SIGTERM calls `on_sigterm` once, and the end of the block sends the buffered telemetry, 5 s at most), enrich logs with `telemetry.bind_log_context(...)` or `structlog.contextvars`, scrub values via `telemetry.redact(...)`, and instrument directly with standard `opentelemetry.trace` / `opentelemetry.metrics` and `logging`.
   - The standard OpenTelemetry variables configure the export; the SDK reads no other telemetry variable and requires no resource attribute. infra2 sets `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` (`deployment.environment.name`, `infra.service.id`, `service.version`, `infra.iac.ref`) on a deployed App and checks them on Staging. Without an endpoint, nothing is exported and a deployed process writes one warning. A provider that the application set stays. `OTEL_EXPORTER_OTLP_HEADERS` carries optional collector credentials.
   - Outbound HTTP: create standard `httpx.Client` / `httpx.AsyncClient` instances with `http.create_http_client(..., max_attempts=...)` / `http.create_async_http_client(..., max_attempts=...)` (transport-level retries and `X-Request-ID`/`traceparent` injection), and bound call rates via `http.RateLimitWindow`.
   - HTTP apps: call `service.init_service(app, name, checks=..., manifest=...)` once to register `/health`, the one health route: 200 or 503 (each check, 2 s at most by default; the result stays for `cache_seconds`, default 5; `app.state.health_report` gives the same result to a route of the application), outermost `X-Request-ID`, FastAPI native `_telemetry` wiring and probe exclusion; report custom checks with `service.ProbeResult`; emit SSE streams with `service.sse_response(...)`; start with `service.serve(app)`.

4. **Own storage adapters (`infra2_sdk.storage`)**:
   - Instantiate `Postgres.from_env()`, `Redis.from_env()`, and `S3.from_env()`, then call native drivers via `Postgres.connect()`, `Redis.client()` / `Redis.async_client()`, and `S3.client(public=..., **kwargs)` (plus `S3.ensure_bucket()` and `S3.presign_get()`).
   - Use `.probe(write=True)` for the `/health` checks (`service.ProbeResult`); all storage `.probe()` errors scrub registered secrets automatically (pass direct adapter exceptions to `telemetry.redact()` before logging).

5. **Call LLMs through one guarded entrypoint (`infra2_sdk.llm`)**:
   - Build models with `llm.LlmSettings.from_env()`, versioned `llm.DecodingSpec`, and `llm.create_llm_agent(call_site, role=..., settings=..., decoding=...)` (adds OTel `gen_ai.*` telemetry, the `infra.llm.*` attributes of the log context, safe provider errors, and retries; the `pydantic_ai` provider owns the HTTP client).
   - A failed model request raises the provider error class of `pydantic_ai` (`ModelAPIError` and its subclasses). The SDK removes the text of the provider from it: the message is the class name, the HTTP status and the provider code. Catch the `pydantic_ai` classes. `isinstance(error, pydantic_ai.capabilities.TRANSIENT_MODEL_ERRORS)` is true for the errors that `pydantic_ai` classes as transient. An error event in a stream is not one of them. `create_llm_agent()` sends a request with a transient error again, `max_attempts` times in total. Each other exception (`UsageLimitExceeded`, `UnexpectedModelBehavior`, a `ValidationError` of a malformed answer, an exception of the application or of a tool) passes unchanged, also through `llm.stream_text()`. It can hold text of the model or of the provider, and `telemetry.redact()` does not remove that text: show its class name only. `FallbackModel` is refused, because it records provider text out of reach of the SDK: use the `ModelFallback` capability. Pass `usage_limits` to `agent.run()` or to `llm.stream_text()`. Use one agent for each call site, in one event loop. For Z.AI, a model that the application builds needs its own `max_tokens` profile.
   - Stream deltas safely via `llm.stream_text()` and pass the iterator to `service.sse_response()`: a failure before the first delta is an HTTP 503 response with no stream; map another status with `on_error`.

6. **Declare and run delivery hooks and pre-deploy schema gate (`infra2_sdk.delivery`)**:
   - Declare Schema v3 `runtime-hooks.manifest.json` (`delivery.RuntimeHooksManifest` / `delivery.CheckRow`) against `delivery.CELL_POLICIES` and `delivery.STAGE_METADATA` (`stages.yaml`) and resolve cells with `check.resolve_cells()`. Checks with `writes=True` are forbidden in `prod`.
   - Validate hooks manifests, poll live health, or run schema verification with `python -m infra2_sdk.delivery check-hooks|poll|check-schema` (requires `infra2-sdk[postgres]` for `check-schema`; exits `0` ok, `1` blocked, `3` not evaluated).
