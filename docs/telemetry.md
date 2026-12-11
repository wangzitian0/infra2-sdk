# `infra2_sdk.telemetry`

A process writes JSON logs, sends traces, metrics and logs over OTLP, and sends product events
to OpenPanel, without secrets. These are the signals of the process itself. Install the
`telemetry` extra for the OTLP export; without it, the process writes JSON logs and sends
product events, and exports no OTLP data.

**Not here:** the routes of a FastAPI App and the request ID that each request starts with (`service`; `current_request_id()` here reads it), the calls of the App to other services (`http`). This module sends only its own signals: the OTLP export and the product events.

## Public names

| Name | What it gives |
|---|---|
| `Telemetry.init(name, *, manifest=None, log_level=INFO, on_sigterm=None)` | Starts redaction, JSON logs and the OTLP export; `.enabled` is True when it exports |
| `Telemetry.force_flush(timeout_millis=5000)` | Sends the buffered data; False when it is not sent in time |
| `Telemetry.set_log_context(**fields)` | Persists structured context fields on JSON logs and OTLP logs in the active execution context |
| `Telemetry.get_log_context()` | Returns the active structured log context dictionary |
| `Telemetry.clear_log_context()` | Clears SDK structured log context fields from the active execution context |
| `bind_log_context(**fields)` | A context manager: the fields go on each log line and OTLP log record of the block |
| `current_request_id()` | The request ID of the current request or job, or None |
| `redact(value, *, extra_secrets=())` | The text of a value or an exception, with credentials, tokens, emails and registered secrets replaced |
| `track_event(name, properties=None, *, profile_id=None, client_id=None, api_url=None, environment=None, timeout_seconds=5.0, background=True)` | Sends one OpenPanel `/track` product event without blocking or leaking PII; returns `False` when unconfigured |
| `openpanel_script_snippet(*, client_id=None, api_url=None, script_url=None, environment=None, service=None, global_properties=None, track_screen_views=True)` | Builds the HTML `<script>` tag for `op1.js` using `init` + `setGlobalProperties`; returns `""` when unconfigured |
| `browser_otel_script_snippet(*, endpoint=None, service=None, environment=None, git_sha=None)` | Builds the HTML `<script>` tag that sends a browser `browser.page_load` OTLP/HTTP trace span; returns `""` when unconfigured |

## Configuration: the standard OpenTelemetry variables

The OpenTelemetry classes read the variables; the SDK reads no other telemetry variable and needs
no resource attribute.

- `OTEL_EXPORTER_OTLP_ENDPOINT` (or a signal endpoint, `..._TRACES_ENDPOINT`) turns on the export
  of that signal. It must be an `http` or `https` URL, and the protocol `http/protobuf`; else
  the SDK writes a warning and does not export it.
- `OTEL_<SIGNAL>_EXPORTER=none` and `OTEL_SDK_DISABLED=true` turn an export off.
- `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`, the sampler and
  the interval variables work as OpenTelemetry defines them.
- Without an endpoint nothing is exported; a deployed process (`preview`, `staging`,
  `production`) writes one warning.
- infra2 sets the endpoint, `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES`
  (`deployment.environment.name`, `infra.service.id`, `service.version`, `infra.iac.ref`) on a
  deployed App and checks them on Staging.

## What the SDK does to the data

- A provider that the App set before `init` stays; the SDK adds only the missing ones.
- The exporter of the SDK redacts span names, attributes, event names and attributes, link
  attributes and status text, and each log record. A span processor that the App adds sees the
  span before that. Metric attributes are not redacted.
- Each JSON log line has `timestamp`, `level`, `logger`, `message`, `trace_id`, `span_id`,
  `request_id`, `service.name`, `deployment.environment.name`, `service.version` and the bound
  fields. `ENVIRONMENT` gives the canonical name (`prod` → `production`) when
  `OTEL_RESOURCE_ATTRIBUTES` names none.
- `init` replaces the console handlers of the root logger; a file handler stays.
- The metric `process.uptime` is sent each export interval, so an alert can see a silent process.

## Stop

- `with Telemetry.init(...)`: the end of the block sends the buffered data, 5 s at most. In the
  main thread, SIGTERM calls `on_sigterm` once, ends the block and exits with code 143.
- At exit the SDK stops the three providers together and waits 5 s at most. A collector that
  does not answer loses the data that was not sent.

## Product analytics: OpenPanel events

`track_event` sends one backend event to `<OPENPANEL_API_URL>/track` with header
`openpanel-client-id: <OPENPANEL_CLIENT_ID>`. `openpanel_script_snippet` renders the browser
bootstrap `<script>` tags (`window.op('init', ...)` + `window.op('setGlobalProperties', ...)` +
`<script async defer src="...">`).

- `OPENPANEL_CLIENT_ID` and `OPENPANEL_API_URL` (`http` or `https` URL) turn OpenPanel on; when
  either is empty or invalid, `track_event` returns `False` and `openpanel_script_snippet` returns `""`.
  `OPENPANEL_SCRIPT_URL` optionally overrides the `<OPENPANEL_API_URL>/op1.js` script URL.
- `OPENPANEL_ENVIRONMENT` (or `ENVIRONMENT` fallback) tags `deployment_environment` alongside
  `source` (`"backend"` for `track_event`, `"frontend"` for `openpanel_script_snippet`) and optional
  `service`.
- Browser `op1.js` v1.x ignores `globalProperties` passed to `init`, so global tags are always emitted
  via `window.op('setGlobalProperties', ...)`.
- Track user interactions in browser code and important domain/server facts on the backend; do not
  send periodic probe heartbeats to OpenPanel (`infra2` owns platform ingest round-trip monitoring).
- Sensitive keys (`email`, `password`, `token`, `secret`, `amount`, `account_number`, etc.),
  email/account-number strings, and `redact`-registered secrets are dropped or replaced before
  sending; `profileId` is omitted unless provided. Network and HTTP failures never raise.
