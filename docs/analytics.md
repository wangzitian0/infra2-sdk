# `infra2_sdk.analytics`

An App emits product analytics events (OpenPanel `/track`) without blocking request paths or
leaking PII/secrets. No extra is needed (pure Python stdlib).

**Not here:** engineering logs, OpenTelemetry traces/metrics, and secret redaction (`telemetry`;
`service` calls `flush_analytics()` automatically on FastAPI shutdown).

## Public names

| Name | What it gives |
|---|---|
| `track_event(name, properties=None, *, drop_keys=(), profile_id=None, client_id=None, api_url=None, environment=None, timeout_seconds=5.0, background=True)` | Enqueues or synchronously POSTs one OpenPanel `/track` product event after email/secret filtering and without the `drop_keys` of the App; returns `False` when unconfigured |
| `flush_analytics(timeout_seconds=5.0)` | Blocks up to `timeout_seconds` until queued background events finish sending; returns `False` on timeout |

## Configuration (`groups.analytics`)

Reads from `os.environ` (declared in [`src/infra2_sdk/data/shared_env.yaml`](../src/infra2_sdk/data/shared_env.yaml) under `groups.analytics`) when explicit keyword arguments are omitted:

- `OPENPANEL_CLIENT_ID`: sets header `openpanel-client-id` (returns `False` cleanly if empty).
- `OPENPANEL_API_URL`: `http://` or `https://` base URL without credentials/fragment; events POST to `<OPENPANEL_API_URL>/track`.
- `OPENPANEL_ENVIRONMENT` (falling back to `ENVIRONMENT`, named as in the logs, `deployment.environment.name`: `prod` is `production`, a preview slot is its slot name such as `branch-feat-x`, `ci` is `github_ci` when `GITHUB_ACTIONS` is true): populates `deployment_environment` alongside `source: "backend"`; an unset `ENVIRONMENT` leaves it out. `OTEL_RESOURCE_ATTRIBUTES` (`deployment.environment.name`) still sets the name of the logs and traces only, and `OPENPANEL_ENVIRONMENT` the name of the events only.
- `OPENPANEL_SCRIPT_URL`: optional script URL for frontend integration (`docs/frontend.md`).

## Backend and frontend

The 4 `OPENPANEL_*` keys are one group for both sides; the backend does not read `OPENPANEL_SCRIPT_URL`. The backend uses `track_event` only. A Next.js frontend uses the official `@openpanel/nextjs` package, which does the sending, so the App keeps no event queue of its own ([`docs/frontend.md`](frontend.md)). The backend does not use the official Python package: its documented setup passes a client secret, and `analytics.py` sends the client id only.

## Guarantees

- **Zero import-time I/O**: importing `infra2_sdk.analytics` spawns no background thread,
  registers no `atexit` hook, and reads no YAML file.
- **Bounded background delivery**: the worker thread and `atexit` flush register lazily on the
  first `track_event(..., background=True)` call. Queue capacity is bounded (`1024`); overflow
  drops the oldest queued event without blocking callers.
- **Business keys**: the SDK names none, so `amount` or `iban` is sent unless the App passes it,
  as in `track_event(name, properties, drop_keys=("amount", "balance", "iban"))`. A property whose
  name contains such a word, ignoring case, `-` and `_`, is not sent: `amount` also drops
  `total_Amount`.
- **PII & secret filtering**: sensitive keys (`email`, `ssn`, `phone`, `password`, `token`,
  `secret`, etc.), every name that the logs treat as a secret key (`private_key`, `auth`,
  `dsn`, `signature`, `prompt`, and the keys registered as secret; the rule of the log and span
  attributes, `is_sensitive_log_key`), email/account-number strings, and `telemetry.redact`-registered secrets
  (not the values of other declared variables) are stripped or replaced before sending. HTTP/network errors never raise.
