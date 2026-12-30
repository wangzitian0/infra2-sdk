# `infra2_sdk.storage`

An App connects to PostgreSQL, Redis and S3 with the standard client, and checks each one.
Install the extra of each store: `postgres`, `redis`, `s3`.

**Not here:** schema migrations (the Alembic files of the App) and the schema check before a deploy (`delivery`), the health route (`service`).

## Public names

| Name | Reads | Gives |
|---|---|---|
| `Postgres` | `DATABASE_URL` | `.dsn`; `.connect(**kwargs)`: a direct `psycopg` connection; `.pool(row_factory=None)`: cached `psycopg_pool.ConnectionPool`; `.connection(row_factory=None, timeout=None, direct=False)`: pooled transaction context manager; `.async_engine()`: loop-scoped pooled SQLAlchemy `AsyncEngine` (`postgresql+psycopg://`); `.thread_async_engine()`: per-thread `NullPool` `AsyncEngine`; `.async_session_factory(unpooled=False)`; `.async_session(unpooled=False)`; `.close()` / `Postgres.close_pools()` / `await Postgres.aclose_engines()`; `.probe(write=False, pooled=False)` |
| `Redis` | `REDIS_URL` | `.client(**kwargs)`: cached `redis.Redis` (uncached on overrides); `.async_client(**kwargs)` (loop-scoped cache); `.close()` / context manager; `.probe(write=False, pooled=True)` |
| `S3` | `S3_ENDPOINT`, `S3_PUBLIC_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`, `S3_USE_PATH_STYLE` | `.client(public=False, **kwargs)`: a `boto3` client; `.put_bytes(key, data, content_type="application/octet-stream")`; `.get_bytes(key)`; `.aput_bytes(key, data, content_type="application/octet-stream")`; `.aget_bytes(key)`; `.ensure_bucket()`; `.presign_get(key, expires_in=3600, public=True)`; `.probe(write=False)` |
| `S3NotFoundError` | — | `LookupError` raised by `get_bytes`/`aget_bytes` only on a missing object key (`NoSuchKey`, or HTTP `404` with code `NotFound`); a bare HTTP `404` (`Code == "404"`) raises `S3UnavailableError` |
| `S3UnavailableError` | — | `RuntimeError` raised by `put_bytes`/`aput_bytes` on any failure, and by `get_bytes`/`aget_bytes` on `NoSuchBucket`, unreachable endpoints, timeouts, or other failures; messages are redacted of `access_key_id` and `secret_access_key` |
| `unavailable_store(exc)` | — | Returns `"postgres"`, `"redis"`, `"s3"`, or `None` when `exc` represents an unreachable, lost, or timed-out store (or an S3 5xx error); unwraps SQLAlchemy `DBAPIError.orig` and excludes schema errors, constraint violations, statement timeouts, deadlocks, missing S3 keys, and auth errors |

## Make one

- `Postgres.from_env()`, `Redis.from_env()` and `S3.from_env()` read the variables above; an
  argument `environ` gives another mapping. The constructors take the values directly.
- Direct construction of `S3` accepts `endpoint_url: str | None = None` (default `None` or `""`
  resolves to `None` so `boto3` uses the standard AWS S3 endpoint), while `S3.from_env()` still
  requires `S3_ENDPOINT`.
- The default connect timeout is 5 s; `S3` reads for 10 s at most. `Postgres` accepts
  `statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout`, `tcp_user_timeout`,
  `keepalives`, `keepalives_idle`, `keepalives_interval`, `keepalives_count`, `pool_min_size` (0),
  `pool_max_size` (8), `pool_size`, and `pool_timeout`.
- To bound established connections when a peer drops packets silently (no FIN/RST), `Postgres`
  populates native `libpq` client-side defaults across `connect()`, `pool()`, `async_engine()`,
  `thread_async_engine()`, and `probe()`: `tcp_user_timeout=10000` ms (`10.0` s), `keepalives=1`,
  `keepalives_idle=5` s, `keepalives_interval=2` s, and `keepalives_count=3`. Explicit
  `Postgres(...)` / `Postgres.from_env(...)` arguments always override (`tcp_user_timeout=0`
  disables `tcp_user_timeout`; `keepalives=False` sends `keepalives=0` and suppresses default
  keepalive tuning). When an argument is `None`, matching query parameters already present in
  `DATABASE_URL` (for example `?tcp_user_timeout=4000&keepalives=0`) are preserved.
- `Postgres.async_engine()` returns a loop-scoped pooled SQLAlchemy `AsyncEngine` using driver
  `postgresql+psycopg://` (plain `postgresql://`, `postgres://`, and `postgresql+<driver>://`
  URLs all work). When not explicitly overridden, the async engines default to
  `statement_timeout=30s`, `lock_timeout=15s`, `idle_in_transaction_session_timeout=60s`, and
  `pool_size=15` (`max_overflow=0`, `pool_pre_ping=True`, `isolation_level="READ COMMITTED"`,
  `hide_parameters=True`). `async_engine()` requires a running event loop.
  `Postgres.thread_async_engine()` returns a per-thread unpooled
  (`NullPool`) `AsyncEngine` so worker threads with their own event loop never share a pooled
  engine or asyncio lock across concurrent event loops; dead-thread entries are swept and disposed
  on access. `async_session_factory(unpooled=False)` returns a lazy factory that resolves the
  active loop's or thread's engine on call, and
  `async with db.async_session(unpooled=False) as session:` hands out `AsyncSession` instances
  with `expire_on_commit=False`. Because cached engines are keyed by configuration and event loop
  (or thread), an App and `infra2_sdk.auth` with matching defaults share one connection pool.
- `with Postgres.from_env() as db:` and `db.close()` close cached pools and dispose cached async
  engines for that `Postgres` configuration; `Postgres.close_pools()` closes all cached pools and
  disposes all cached async engines across the process; `await Postgres.aclose_engines()`
  asynchronously disposes all cached async engines on shutdown.
  `db.connection()` yields a pooled transactional connection (falling back to `.connect()` when
  `direct=True` or `psycopg.connect` is monkeypatched).

```python
from sqlalchemy import text

from infra2_sdk.storage import Postgres

db = Postgres.from_env()


async def create_and_fetch_item(title: str) -> tuple[int, str]:
    async with db.async_session() as session, session.begin():
        row = (
            await session.execute(
                text("INSERT INTO items (title) VALUES (:title) RETURNING id, title"),
                {"title": title},
            )
        ).one()
    return int(row[0]), str(row[1])
```
- `Redis.client()`, `Redis.async_client()`, and `Redis.probe()` lazily cache and reuse
  client instances (`with Redis.from_env() as rds:` / `rds.close()` closes cached clients cleanly).
- `S3.client()` keeps one client; `client(**kwargs)` with arguments makes a new one. `with
  S3.from_env() as s3:` and `s3.close()` close the kept clients. `public=True` and
  `presign_get` use `S3_PUBLIC_ENDPOINT` when it is set.
- `S3.put_bytes(key, data, *, content_type="application/octet-stream")` and `S3.get_bytes(key)`
  store and read object bytes in `s3.bucket`; `S3.aput_bytes(...)` and `S3.aget_bytes(...)` run
  them in a worker thread via `asyncio.to_thread`. Only a missing object key on a read
  (`NoSuchKey`, or HTTP `404` with code `NotFound`) raises `S3NotFoundError`; a bare HTTP `404`
  (`Code == "404"`), a missing bucket (`NoSuchBucket`), any failure on a write
  (`put_bytes` / `aput_bytes`), unreachable endpoints, timeouts, and other client or botocore
  failures raise `S3UnavailableError`. Both
  errors redact `access_key_id`, `secret_access_key`, and other secret patterns and drop raw
  exception chains (`from None`).

## Check one

- `probe()` gives a `ProbeResult` and never raises. Its detail is redacted.
- `probe(write=True)` also writes: a temporary table that the commit drops (PostgreSQL), a key
  under `sdk:probe:` (Redis), an object under `sdk/probe/` (S3), each removed again.
- A probe fits `service.init_service(checks=...)` as it is:
  `checks={"postgres": db.probe}`.

## Unavailable predicate

`unavailable_store(exc)` is the single check used by `infra2_sdk.service` and `infra2_sdk.auth`
to decide whether an exception means a store is unreachable, lost, or timed out (HTTP 503) rather
than a fault of the App (HTTP 500):

- **PostgreSQL (`"postgres"`):** `psycopg_pool.PoolTimeout`, `psycopg.errors.ConnectionTimeout`,
  `psycopg` SQLSTATE class `08` (connection exceptions), `57P01` (`admin_shutdown`), `57P02`
  (`crash_shutdown`), `57P03` (`cannot_connect_now`), `53300` (`too_many_connections`), exact
  `psycopg.OperationalError` with `sqlstate=None`, SQLAlchemy `TimeoutError`,
  `DisconnectionError` (including `InvalidatePoolError`), and `DBAPIError` whose
  `connection_invalidated` is true or whose `orig` matches the PostgreSQL rules (or stdlib
  `ConnectionError` / `TimeoutError`). Excludes `IntegrityError` (`23xxx`), `ProgrammingError`
  (`42xxx`, such as `UndefinedColumn`), `QueryCanceled` (`57014`), `DeadlockDetected` (`40P01`),
  and `ReadOnlySqlTransaction` (`25006`).
- **Redis (`"redis"`):** `redis.exceptions.ConnectionError` (including `BusyLoadingError` and
  `MaxConnectionsError`) and `redis.exceptions.TimeoutError`. Excludes `AuthenticationError`,
  `AuthorizationError`, and `ResponseError`.
- **S3 (`"s3"`):** `S3UnavailableError`, `botocore.exceptions` `ConnectionError` (excluding
  `SSLError`), `ConnectionClosedError`, `ReadTimeoutError`, `IncompleteReadError`, and
  `ClientError` with HTTP status `500`–`599` (or code `InternalError`, `ServiceUnavailable`, or
  `SlowDown` when no HTTP status is present). Excludes `S3NotFoundError` and 4xx `ClientError`
  such as `NoSuchKey`.

## Secrets

`repr()`, `to_dict()`, `model_dump()` and `model_dump_json()` show `[REDACTED]` for
`Postgres.url`, `Redis.url`, `S3.access_key_id` and `S3.secret_access_key`.
`to_dict(reveal_secrets=True)` and `model_dump(context={"reveal_secrets": True})` give the
values. A masked dump does not load again: `model_validate` of it raises. `S3` and `LlmSettings` name
`to_dict(reveal_secrets=True)` in the message; `Postgres` and `Redis` fail on the URL, which has
no scheme. A subclass that defines its own `model_serializer` replaces the mask, and its `to_dict()`
too: it must hide the fields itself.
