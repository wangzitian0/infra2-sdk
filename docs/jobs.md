# `infra2_sdk.jobs`

An App queues background jobs, schedules recurring cron jobs, and runs a worker without importing
Prefect directly. Install the `jobs` extra (`prefect-client`).

**Not here:** high-frequency messaging, stream processing, Dagster, alternative queue backends,
HTTP health routes (`service`), telemetry export setup (`telemetry`), and alerts for failed or
missed runs (platform rules reading Prefect state, not SDK code).

## Public names

| Name | Reads | Gives |
|---|---|---|
| `Jobs` | `PREFECT_API_URL`, `JOBS_QUEUE` | `.from_env(environ=None)`; `.in_process(queue, handlers=None, timeouts=None)`; `.client(**kwargs)`; `.probe(timeout=5.0)`; `.registered()`; `await .enqueue(kind, payload=None, at=None) -> str` (returns the flow-run ID); `.enqueue_sync(kind, payload=None, at=None) -> str` (returns the flow-run ID); `.run(handlers, at_start=None, schedules=(), timeouts=None, service_name=None, manifest=None, query_seconds=1.0, limit=None)` |
| `JobSchedule` | — | Cron schedule contract: `kind`, `cron`, `timezone="UTC"`, `max_lateness_seconds=None`, `payload={}` |

## Two-deployment architecture

All jobs run as **flow runs of a deployment**, never `task.delay()`. In Prefect 3.9.9,
`task.delay()` uses an in-memory queue (`prefect/server/task_queue.py`) that loses queued work on
a server restart.

Two separate deployments keep ad-hoc jobs and schedules isolated:

1. **Queue deployment (`<queue>-job` under flow `job`)**: has no schedule. `enqueue()` reads it
   first and creates it **only when missing**, caching the deployment ID per `(api_url, queue)`
   so concurrent `enqueue()` calls issue a single `create_flow_run_from_deployment` call each
   and never overwrite any scheduled deployment.
2. **Scheduled deployment (`<queue>-sched-<kind>` under flow `job-scheduled`)**: owned solely by
   the worker (`run()`). Each scheduled deployment sets server-side `ConcurrencyLimitConfig(limit=1,
   collision_strategy=CANCEL_NEW)` so runs do not overlap across workers without private runner
   hooks. Set `PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE=prefect.server.concurrency.lease_storage.filesystem`
   on the Prefect server so concurrency slot leases survive server restarts and are revoked by
   Prefect's repossessor when expired. On startup, the worker warns about any active run
   (`RUNNING`, `PENDING`, `CANCELLING`) blocking new ticks (without force-crashing a sibling
   worker's live run), skips stale queued `SCHEDULED`/`LATE` runs past their lateness bound as
   `CANCELLED` with `state.name == "Skipped"` (never `COMPLETED`), and removes stale
   `<queue>-sched-*` deployments for kinds no longer registered.

`JOBS_QUEUE` is required and has **no default**; it prefixes every deployment name so two Apps
or two environments sharing a Prefect server never consume each other's jobs.

## Delivery guarantees and shutdown

- **Interrupted jobs are not re-run automatically.** Prefect does not re-queue a job left behind
  by a stopped or killed worker (`SIGKILL`). On worker startup, the worker logs a warning for any
  active run (`RUNNING`, `PENDING`, `CANCELLING`) still blocking a scheduled deployment (without
  force-crashing it, so a sibling worker's live run is never disturbed) and transitions stale
  queued `SCHEDULED`/`LATE` runs past their lateness bound to `CANCELLED` (`Skipped`) before
  polling starts. Run the Prefect server with
  `PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE=prefect.server.concurrency.lease_storage.filesystem`
  so slot leases persist across restarts and Prefect's repossessor reclaims orphaned slots once
  they expire. **A handler can run twice** (for example when a worker is killed mid-run and
  `at_start` queues the unfinished job again), so every handler must be **idempotent**, the App
  must record job state in its own database table, and `at_start` must re-enqueue unfinished work
  on worker startup.
- **Skipped scheduled runs are never `COMPLETED`.** Late scheduled runs end in `CANCELLED`
  (`state.name == "Skipped"`), so Prefect dashboards and alerting rules distinguish skipped ticks
  from work that actually ran. For irregular cron expressions (such as weekday schedules
  `0 9 * * 1-5`), the default lateness bound uses the shortest gap between consecutive ticks across
  a 14-tick window around the scheduled time (24 h for `0 9 * * 1-5`, never a weekend gap).
- **Concurrent `SIGTERM` cancellation.** Prefect's default `Runner.cancel_all()` cancels running
  jobs sequentially. `Jobs.run()` overrides `cancel_all()` to cancel all running flow runs
  concurrently, cutting shutdown time for five running jobs from 15.8 s to 4.2 s in the measured
  Prefect 3.9.9 benchmark (`wangzitian0/infra2-sdk#499`).
- **Stop grace period.** Prefect waits up to 30 s per child process before forcing a kill. Set
  Compose `stop_grace_period: 45s` (above Prefect's 30 s kill fallback; Compose's 10 s default is
  too short when handlers need more than 10 s to exit cleanly).
- **Schema compatibility.** Keep each job kind and its payload readable for at least one release.
  A queued run whose kind is missing from the worker's `handlers` fails immediately
  (`retries=0`) without retrying.

## Concurrency and timeouts

- Every job handler must be an `async def` coroutine function. Passing a plain (non-`async`)
  function to `Jobs.run()` or `Jobs.in_process(..., handlers=...)` raises `TypeError` at start,
  naming the kind. Put blocking work inside `await asyncio.to_thread(...)` so the event loop stays
  responsive.
- Set `PREFECT_RUNNER_PROCESS_LIMIT` (Prefect default: `5`) or pass `limit=` to `Jobs.run()` to
  control how many jobs execute simultaneously.
- Pass `timeouts={"<kind>": <seconds>}` to `Jobs.run()` (or `Jobs.in_process()`). In
  `Jobs.run()` (`mode="prefect"`), when a run exceeds its configured deadline, the run is cancelled
  at its `await`, `Telemetry.init` flushes buffered telemetry, Prefect records `FAILED`
  (`TimeoutError`, `retries=0`), and—once Prefect confirms the engine outcome was handled—the job
  subprocess exits immediately (`os._exit(0)`) so an orphaned `asyncio.to_thread` call does not keep
  writing, overlap the next scheduled tick, or hold a runner slot. If Prefect did not handle the
  outcome, normal shutdown proceeds so Prefect can mark the run `CRASHED`. Because a deadline hit
  skips `atexit` cleanup and terminates the thread with its subprocess, give each blocking call its
  own timeout (such as PostgreSQL `statement_timeout`) and keep work idempotent. A `TimeoutError`
  raised by handler code itself (rather than by the configured deadline) follows normal shutdown.
  - A blocking call made directly on the event loop (without `asyncio.to_thread`) still stalls the
    event loop until it yields: a run of 8 s with a limit of 2 s ended `COMPLETED` (Prefect 3.9.9).
  - In `Jobs.in_process()`, threads share the caller's process, so `enqueue_sync()` and `run()`
    wait for the thread to return.
  Without a timeout, a stuck job holds one of the 5 slots until the worker stops.

## Telemetry and privacy

- `Jobs` sets `DO_NOT_TRACK=1` before lazily importing Prefect so the client sends no usage
  data. On the server, set `PREFECT_SERVER_ANALYTICS_ENABLED=false`.
- `Jobs.run()` initializes `Telemetry.init` in the worker and in each job subprocess, and binds
  `kind` and `run_id` into the structured log context.
- `probe()` calls `GET <PREFECT_API_URL>/health`, never raises, and redacts error details.
- Handler and `at_start` exceptions are redacted with `redact_value()` before leaving the worker
  boundary (logs, Prefect server state messages, and worker stdout/stderr), preserving the
  exception class name without chaining the unredacted original exception (`from None`) or carrying
  unredacted attributes.
- Prefect keeps the state of each run, so alerts for failed or missed runs belong in platform
  alerting rules, not in SDK code.

## Testing

Use `Jobs.in_process(queue, handlers=..., timeouts=...)` explicitly in tests to run or buffer
jobs with no Prefect server. Missing `PREFECT_API_URL` or `JOBS_QUEUE` in `Jobs.from_env()` (or
missing `api_url` on `Jobs(...)`) always raises `ValueError` and **never** falls back to
in-process mode.

```python
from infra2_sdk.jobs import Jobs

received: list[dict[str, str]] = []


async def send_receipt(payload: dict[str, str]) -> None:
    received.append(payload)


jobs = Jobs.from_env()
prefect_client = jobs.client()

test_jobs = Jobs.in_process("orders", handlers={"receipt": send_receipt})
test_jobs.enqueue_sync("receipt", {"order_id": "42"})
```
