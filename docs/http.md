# `infra2_sdk.http`

An App calls HTTP services with a standard `httpx` client that carries the request ID and the
trace, and that can try a transient failure again. Install the `http` extra.

**Not here:** requests that the App serves (`service`), LLM calls (`llm`, through its provider client).

## Public names

| Name | What it gives |
|---|---|
| `create_http_client(...)` | An `httpx.Client` |
| `create_async_http_client(...)` | An `httpx.AsyncClient` with the same options |
| `RateLimitWindow(max_requests, window_seconds)` | A thread-safe sliding window; `acquire(cost=1)` gives `(allowed, retry_after_seconds)` |

## The client

The arguments and their defaults: `timeout=10.0`, `connect_timeout=None`, `max_connections=100`,
`max_keepalive_connections=20`, `base_url=""`, `headers=None`, `user_agent=""`, `verify=True`,
`follow_redirects=False`, `propagate_trace=False`, `max_attempts=1`,
`retry_statuses={429, 502, 503, 504}`, `backoff_base=0.5`, `max_backoff=30.0`,
`retry_non_idempotent=False`, `transport=None`. Each other keyword goes to `httpx`.

- The `User-Agent` is `infra2-sdk/<version>` unless `user_agent` or `headers` names another.
- With `propagate_trace=True` (opt-in for trusted internal services; default is `False` so internal IDs never leak to third-party origins), each request gets `traceparent` from the current span and `X-Request-ID` when bound (`telemetry.current_request_id()`).
- The proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`) work as in `httpx`.

## Retries

There is no retry by default: `max_attempts=1`. With `max_attempts=3`:

- The client tries again only an idempotent request (`GET`, `HEAD`, `PUT`, `DELETE`,
  `OPTIONS`) with a body that it can send again. `retry_non_idempotent=True` adds the other
  methods.
- It tries again a status in `retry_statuses`, a timeout, a network error and
  `httpx.RemoteProtocolError`. It does not try again a certificate that does not verify,
  another `OSError`, a bad URL or a proxy error.
- The wait is the `Retry-After` of the answer, else `backoff_base × 2^attempt`, and
  `max_backoff` at most.
