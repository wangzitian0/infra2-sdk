# `infra2_sdk.jobs`

An App queues background jobs, schedules recurring cron jobs, and runs a worker without importing
Prefect directly. Install the `jobs` extra (`prefect-client`).

**Not here:** high-frequency messaging, stream processing, Dagster, alternative queue backends,
HTTP health routes (`service`), telemetry export setup (`telemetry`), and alerts for failed or
missed runs (platform rules reading Prefect state, not SDK code).

## Public names

| Name | Reads | Gives |
|---|---|---|
| `Jobs` | `PREFECT_API_URL`, `JOBS_QUEUE` | `.from_env(environ=None)`; `.in_process(queue, handlers=None, timeouts=None)`; `.queue_deployment_name`; `.schedule_deployment_name(kind)`; `.probe(timeout=5.0)`; `.registered()`; `await .enqueue(kind, payload=None, at=None)`; `.enqueue_sync(kind, payload=None, at=None)`; `.run(handlers, at_start=None, schedules=(), timeouts=None, service_name=None, manifest=None, query_seconds=1.0, limit=None)` |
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
   the worker (`run()`). Server-side deployment concurrency limits are intentionally **not** used
   (`concurrency_limit=None`) because Prefect 3.9.9 global concurrency slots can stay leased for
   minutes after a `SIGKILL` and server restart. Instead, the worker enforces non-overlap in two
   layers (parent poller guard plus an in-flow `RUNNING` check), skips any run past the schedule's
   minimum interval (or explicit `max_lateness_seconds`) as `CANCELLED` with `state.name == "Skipped"`
   (never `COMPLETED`), clears leftover `deployment:<id>` limits and orphaned/stale runs on startup,
   and removes stale `<queue>-sched-*` deployments for kinds no longer registered.

`JOBS_QUEUE` is required and has **no default**; it prefixes every deployment name so two Apps
or two environments sharing a Prefect server never consume each other's jobs.

## Delivery guarantees and shutdown

- **Interrupted jobs are not re-run automatically.** Prefect does not re-queue a job left behind
  by a stopped or killed worker (`SIGKILL`). On worker startup, orphaned runs (`RUNNING`,
  `PENDING`, `CANCELLING`) on the worker's scheduled deployments are transitioned to `CRASHED` and
  stale queued `SCHEDULED`/`LATE` runs past their lateness bound are transitioned to `CANCELLED`
  (`Skipped`) before polling starts. Every job must be **idempotent**, the App must record job
  state in its own database table, and `at_start` must re-enqueue unfinished work on worker startup.
- **Skipped scheduled runs are never `COMPLETED`.** Late or overlapping scheduled runs end in
  `CANCELLED` (`state.name == "Skipped"`), so Prefect dashboards and alerting rules distinguish
  skipped ticks from work that actually ran. For irregular cron expressions (such as weekday
  schedules `0 9 * * 1-5`), the default lateness bound uses the shortest gap between consecutive
  ticks across a 14-tick window around the scheduled time (24 h for `0 9 * * 1-5`, never a weekend
  gap).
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

- Set `PREFECT_RUNNER_PROCESS_LIMIT` (Prefect default: `5`) or pass `limit=` to `Jobs.run()` to
  control how many jobs execute simultaneously.
- Pass `timeouts={"<kind>": <seconds>}` to `Jobs.run()` (or `Jobs.in_process()`). A run that
  exceeds its limit fails (`TimeoutError`, `retries=0`) and immediately frees its runner slot.
  Plain sync handlers execute on a dedicated daemon thread so blocking calls cannot stall the
  event loop or interpreter exit; after a timeout, the late return value or exception is discarded
  while the daemon thread continues in Python until its blocking call returns (since Python cannot
  forcibly kill a thread), or until the process exits (including in `Jobs.in_process()`). Without
  a timeout, a stuck job holds one of the 5 slots until the worker stops.

## Telemetry and privacy

- `Jobs` sets `DO_NOT_TRACK=1` before lazily importing Prefect so the client sends no usage
  data. On the server, set `PREFECT_SERVER_ANALYTICS_ENABLED=false`.
- `Jobs.run()` initializes `Telemetry.init` in the worker and in each job subprocess, and binds
  `kind` and `run_id` into the structured log context.
- `probe()` calls `GET <PREFECT_API_URL>/health`, never raises, and redacts error details.
- Handler exceptions are redacted with `redact_value()` before leaving the handler boundary (logs,
  Prefect server state messages, and worker stdout/stderr), preserving the exception class name
  without chaining the unredacted original exception (`from None`) or carrying unredacted
  attributes.
- Prefect keeps the state of each run, so alerts for failed or missed runs belong in platform
  alerting rules, not in SDK code.

## Testing

Use `Jobs.in_process(queue, handlers=..., timeouts=...)` explicitly in tests to run or buffer
jobs with no Prefect server. Missing `PREFECT_API_URL` or `JOBS_QUEUE` in `Jobs.from_env()` (or
missing `api_url` on `Jobs(...)`) always raises `ValueError` and **never** falls back to
in-process mode.
