# `infra2_sdk.service`

A FastAPI App gets health routes, request IDs, logs and telemetry with one call, and streams
text as SSE. Install the `fastapi` extra.

**Not here:** the clients and probes of stores (`storage`), outbound calls (`http`), product analytics (`analytics`; flushed alongside telemetry on shutdown), and the setup of logs and OTLP (`telemetry`; `init_service` runs the same setup).

## Public names

| Name | What it gives |
|---|---|
| `init_service(app, name, *, checks=None, critical_checks=None, manifest=None, health_extra=None, check_timeout_seconds=2.0, cache_seconds=5.0, log_level=INFO, store_error_handlers=True)` | See below; mounts `/health` and `/api/health` (hidden from OpenAPI; an `/api/health` route that the App already has stays); a second call on the same app raises `RuntimeError` |
| `ProbeResult(name, ok, detail="", duration_ms=0.0)` | The result of one check |
| `CheckDetail(ok, detail, duration_ms, critical=False)` | One check verdict inside a `/health` body |
| `HealthVerdict(name, ok=None, critical=False)` | One non-probe verdict inside a `/health` body (extra keys allowed); `ok=None` on a critical verdict is not a pass |
| `HealthResponse(status, service, version, git_sha, checks, reasons, verdicts=(), image_digest=None)` | The parsed response body of `/health` and `/api/health`; `critical_failures()` returns the sorted names of failing critical entries in `checks` and `verdicts` |
| `sse_response(text_stream, *, meta=None, done=None, on_error=None)` | An SSE response from an async iterator of text |
| `serve(app, *, host="0.0.0.0", port=None, environ=None, log_level=None, **kwargs)` | uvicorn on `port`, else `PORT`, else 8000, with the logs of the SDK; honors `proxy_headers` and `FORWARDED_ALLOW_IPS` (default `"127.0.0.1,::1"` when unset; `""` trusts no proxy) for `X-Forwarded-Proto` and `X-Forwarded-For`, including lazy DNS hostname matching |

## `init_service`

- It starts the JSON logs and telemetry of the process, as `telemetry.Telemetry.init` does, and
  registers the variables of `manifest` for redaction (a log shows the key of a declared
  variable, not its value).
- It adds a middleware: a safe incoming `X-Request-ID` stays, else a new one is made; the answer
  carries it, and the logs and the request span name it.
- It defaults FastAPI's built-in `max_body_size` to 1 MiB (413 above it) when the App has not set
  one. `FastAPI(max_body_size=...)` or `max_body_size` on a route sets another limit. Because
  FastAPI enforces this inside `ExceptionTelemetryMiddleware` and outside every user middleware,
  refused 413 responses do not emit `ERROR` exception telemetry, while middleware that reads a
  body before routing still uses the application limit.
- FastAPI makes the request spans and metrics; requests to `/health` and `/api/health` make none
  and write no access log.
- It also mounts `GET /api/health` (hidden from OpenAPI via `include_in_schema=False`) with the same
  health handler, unless the App already has a route at that path.
- The shutdown of the App sends buffered telemetry and flushes queued `analytics` events, 5 s at most.
- `app.state.service_release` holds `version`, `git_sha` and, when they are set,
  `configuration_sha256`, `image_digest` (`HealthResponse.image_digest` optional schema field) and `release_id`.
- With `store_error_handlers=True` (the default), it installs FastAPI exception handlers for
  `S3UnavailableError` and the installed storage driver classes (`psycopg.OperationalError`,
  `sqlalchemy.exc.DBAPIError` / `TimeoutError` / `DisconnectionError`,
  `redis.exceptions.ConnectionError` / `TimeoutError`, and `botocore.exceptions` network /
  `ClientError` classes). Any App exception handler registered on the error class or a parent
  class below `Exception` (before or after `init_service`) takes precedence, even on a store
  outage; generic `Exception` handlers do not intercept store outages. Otherwise, when
  `storage.unavailable_store(exc)` returns `"postgres"`, `"redis"`, or `"s3"`, the handler logs
  one redacted warning line (first line only) and produces HTTP 503 with
  `detail="<store>_unavailable"`, delegating through the App's `HTTPException` handler (FastAPI's
  or Starlette's) when present. All other exceptions (schema errors, constraint violations,
  statement timeouts, deadlocks, missing S3 keys, auth errors) are re-raised so they stay HTTP
  500 or hit the App's `Exception` / 500 handler. Handlers already registered on `app` for the
  same exact class are kept. Pass `store_error_handlers=False` to disable all of them.

## `/health`

`/health` is the route of the container self-check: it gives HTTP 200 whenever the process
answers so transient dependency blips do not evict a live container. `/api/health`, which
`init_service` mounts with the same answer, is the route a gate reads: it checks the body,
where `status` is `healthy` or `degraded`, and `degraded` does not pass.

- A check is a function that gives a `ProbeResult`, a bool, or `(ok, detail)`; `checks` maps a
  name to it. A sync function runs in a thread; an async function runs in the event loop.
  `Postgres.probe`, `Redis.probe` and `S3.probe` fit as they are.
- The checks run at the same time, each for `check_timeout_seconds` at most; then
  `health_extra` runs, for the same time at most. An answer can take twice
  `check_timeout_seconds`. Give a probe a timeout of its own below that value: a probe that is
  cut off keeps its thread, and the next evaluation reports it as still running.
- The body has `status` (`healthy` or `degraded`), `checks` (each a `CheckDetail` with `ok`,
  sanitized `detail`, `duration_ms`, and `critical`, defaulting to `False` when omitted so older
  health bodies keep parsing unchanged), `reasons` (one sanitized line for each failed check),
  `service`, the release fields above and the fields of `health_extra`. Pass `critical_checks`
  to `init_service` (a collection of check names present in `checks`) to mark those verdicts
  `critical=True`. `HealthResponse.model_validate(body).critical_failures()` returns the sorted
  names of failing critical entries across `checks` (`critical=True` and `ok is not True`) and
  non-probe `verdicts` (a list of `HealthVerdict`, where `critical=True` and `ok is not True`).
  On a critical non-probe verdict, `ok: null` (unknown) is treated as a failure, not a pass. Any
  `verdicts` entry with `critical=True` and `ok is not True` (`False` or `None`) marks `/health`
  and `/api/health` `status` as `"degraded"` with reason `verdict <name>: failed` and causes
  `delivery poll` to fail; non-critical verdicts (`critical=False`) leave `status` unchanged. A
  per-verdict `critical` flag cannot represent an expected verdict that is missing from the body. The fields are encoded as JSON (FastAPI
  `jsonable_encoder`, so a `datetime` is an ISO string). Give JSON data: mappings, lists,
  strings, numbers, dates, enums, pydantic models or dataclasses. An object of another type
  (an engine, a function), a value that cannot be encoded, and a `NaN`, infinite number or
  lone surrogate are a `health_extra` failure: the answer stays HTTP 200 with
  `status: degraded`, and the public body does not show the attributes of the object.
- Public `/health` restricts `detail` to `"ok"`, `"failed"`, `"timeout"`, or `"in_progress"` so
  internal hostnames, ports, IPs, and table or bucket names never leave the public endpoint. Full
  redacted details go to the warning log once per evaluation and to
  `await app.state.health_report(include_details=True)`.
- The result stays for `cache_seconds`; requests at the same time share one evaluation.
  `await app.state.health_report()` gives the same sanitized status code and body to a route of
  the App.

## `sse_response`

The stream sends the events `meta` (the `meta` mapping), `delta` (`{"text": ...}` for each text)
and `done` (the `done` mapping, or what the `done` function gives at the end).

- A stream that fails before its first text gives a JSON answer with HTTP 503, or the status,
  title and detail that `on_error(exc)` gives.
- A stream that fails later sends the event `error` (`{"error": <detail>}`) and ends.
- The detail is redacted.
