# `infra2_sdk.http`

An App calls HTTP services with a standard `httpx` client that carries the request ID and the
trace, and that can try a transient failure again. Install the `http` extra.

**Not here:** requests that the App serves (`service`), LLM calls (`llm`, through its provider client).

## Public names

| Name | What it gives |
|---|---|
| `create_http_client(...)` | An `httpx.Client` |
| `create_async_http_client(...)` | An `httpx.AsyncClient` with the same options |
| `request_with_retry(client, method, url, *, max_attempts=3, ...)` | Runs one sync or async `httpx` request with outer retries, `around_attempt`, and `should_retry_response` |
| `RateLimitWindow(max_requests, window_seconds, *, clock=...)` | A thread-safe sliding window; `acquire(cost=1)` gives `(allowed, retry_after_seconds)` |
| `KeyedRateLimiter(max_requests=None, window_seconds=None, *, limit=None, max_keys=10_000, clock=None, redis_client=None, key_prefix="limit")` | A bounded per-key sliding-window limiter in memory (LRU-bounded `RateLimitWindow` map, no optional deps) or on Redis (lazy-imports `limits`) |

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

- `request_with_retry(client, method, url, *, max_attempts=3, retry_statuses=..., backoff_base=0.5, max_backoff=30.0, retry_non_idempotent=False, sleep=None, around_attempt=None, should_retry_response=None, **request_kwargs)`
  drives outer retries (sync or async automatically by `client` type), supporting
  `around_attempt(attempt, fn)` hooks and `should_retry_response(response)` predicates.
  When `client` comes from `create_http_client` or `create_async_http_client` with
  `max_attempts > 1`, its transport already tries again: the function sends one attempt, so
  one call does not multiply the requests. Then the retry settings of the client decide
  (`max_attempts`, `retry_statuses`, `retry_non_idempotent`, the backoff); the retry
  keywords of the call are ignored, and `around_attempt` of the call wraps the whole send
  once. A client with `max_attempts=1` keeps the retries of the function.
- Transport-level retries remain supported (`max_attempts=1` by default; with `max_attempts=3`) and
  pre-read the response stream before `around_attempt` or `should_retry_response` inspect it:
- The client tries again only an idempotent request (`GET`, `HEAD`, `PUT`, `DELETE`,
  `OPTIONS`) with a body that it can send again. `retry_non_idempotent=True` adds the other
  methods.
- It tries again a status in `retry_statuses`, a timeout, a network error and
  `httpx.RemoteProtocolError`. It does not try again a certificate that does not verify,
  another `OSError`, a bad URL or a proxy error.
- The wait is the `Retry-After` of the answer, else `backoff_base × 2^attempt`, and
  `max_backoff` at most.

## Rate limiting

- `RateLimitWindow(max_requests, window_seconds, *, clock=time.monotonic)` tracks one sliding
  window without a key; `acquire(cost=1)` returns `(allowed, retry_after_seconds)`.
- `KeyedRateLimiter` tracks one budget per string key:
  - **Memory mode** (`redis_client=None`, default): pass `max_requests` and `window_seconds`
    (optional `max_keys=10_000` and `clock`). It stores an LRU-bounded `OrderedDict` of
    `RateLimitWindow` instances protected by a lock, evicts the least-recently-used key when a new
    key arrives at capacity, and imports no optional dependency (`limits` is not required).
    Use `hit(key, *, cost=1) -> (allowed, retry_after_seconds)`, `allow(key, *, cost=1) -> bool`,
    or `clear(key)`. `async_hit` and `async_clear` also work in memory mode.
  - **Redis mode** (`redis_client` given): pass `limit` (single `limits` expression such as
    `"10/5minutes"`) or whole-second `max_requests` and `window_seconds`, plus optional
    `key_prefix="limit"`. It lazily imports `limits` (`infra2-sdk[auth]`) and shares budgets
    across processes via `redis_client.connection_pool`. Use `await async_hit(key, *, cost=1)`
    and `await async_clear(key)`.
