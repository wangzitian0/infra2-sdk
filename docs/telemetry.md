# `infra2_sdk.telemetry`

A process writes JSON logs and exports traces, metrics, and logs over OpenTelemetry (OTLP)
without secrets. Install the `telemetry` extra for OTLP export; without it, the process writes
JSON logs and exports no OTLP data.

**Not here:** product analytics events (`analytics`), the routes of a FastAPI App and incoming request IDs (`service`; `current_request_id()` here reads them), or outbound service calls (`http`).

## Public names

| Name | What it gives |
|---|---|
| `Telemetry.init(name, *, manifest=None, log_level=INFO, on_sigterm=None)` | Starts redaction, JSON logs, and OTLP export; returns a `Telemetry` instance (`.enabled` is True when exporting) |
| `telemetry.force_flush(timeout_millis=5000)` | Instance method on the object returned by `Telemetry.init(...)`: sends buffered OTLP data; False when not sent within the timeout (FastAPI apps using `service.init_service(...)` flush automatically on lifespan shutdown) |
| `bind_log_context(**fields)` | Context manager binding structured fields onto JSON logs and OTLP logs in scope |
| `current_request_id()` | Active request ID bound to the current execution context, or None |
| `redact(value, *, extra_secrets=())` | Text of a value or exception with credentials, tokens, emails, and the values of declared variables replaced (`[REDACTED:<NAME>]`) |

## Configuration: standard OpenTelemetry variables

OpenTelemetry classes read these variables directly; the SDK reads no vendor telemetry key and
needs no non-standard resource attribute:

- `OTEL_EXPORTER_OTLP_ENDPOINT` (or a signal endpoint such as `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) enables export when set to an `http` or `https` URL with protocol `http/protobuf`.
- `OTEL_<SIGNAL>_EXPORTER=none` and `OTEL_SDK_DISABLED=true` disable export.
- `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`, samplers, and metric export intervals follow standard OpenTelemetry semantics.
- Without an endpoint nothing is exported; deployed processes (`preview`, `staging`, `production`) log one warning when export is off.

## Data hygiene and shutdown

- Pre-configured OpenTelemetry providers set by the application are preserved; the SDK fills only placeholders.
- **Single-pass log scrubbing**: stdlib `LogRecord` messages, extras, `bind_log_context` fields, and formatted tracebacks are scrubbed once per record and reused across stdout JSON and OTLP log export while preserving `exception.type`, `exception.message`, and `exception.stacktrace`.
- **Span & metric redaction**: the wrapping span exporter scrubs span names, attributes, events, links, and status text; the metric exporter scrubs sensitive metric attribute keys (such as tokens, passwords, and DSNs). Both hide the values of secret variables only: the value of another declared variable stays in a span or a metric label, and is `[REDACTED:<NAME>]` in log text and exception bodies (tiers, exceptions: [`config`](config.md#redaction-of-declared-values)).
- `Telemetry.init(...)` as a context manager flushes buffered OTLP signals on exit (up to 5 s); in the main thread, SIGTERM calls `on_sigterm` once, flushes, and exits with code 143.
