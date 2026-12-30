"""Background and scheduled jobs backed by Prefect deployment flow runs.

All Prefect imports are lazy (extra ``jobs``) and ``DO_NOT_TRACK=1`` is set before Prefect
is imported so the client never sends usage telemetry.

Two deployments keep ad-hoc jobs and cron schedules isolated:

- Queue deployment ``<queue>-job`` under flow ``job``: no schedule. Created lazily by
  ``enqueue()`` only when missing, and cached per ``(api_url, queue)`` so concurrent
  ``enqueue()`` calls issue one ``create_flow_run_from_deployment`` call each.
- Scheduled deployment ``<queue>-sched-<kind>`` under flow ``job-scheduled``: managed
  solely by the worker with worker-enforced non-overlap (no server-side concurrency slot),
  startup orphan/stale recovery, late-run and overlap skipping as ``CANCELLED`` (``Skipped``),
  and automatic deletion of stale deployments for removed kinds.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import Field, PrivateAttr, field_validator, model_validator

from infra2_sdk._core import (
    ContractModel,
    ProbeResult,
    RuntimeEnvKey,
    redact_value,
    require_optional,
    validate_http_url,
    validate_positive_float,
)
from infra2_sdk.telemetry import Telemetry, bind_log_context

LOGGER = logging.getLogger("infra2_sdk.jobs")

_QUEUE_FLOW = "job"
_SCHED_FLOW = "job-scheduled"
_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_DEFAULT_PROBE_TIMEOUT = 5.0
_DEFAULT_QUERY_SECONDS = 1.0
# Bound concurrent Prefect API enqueue requests per loop/URL so bursts (e.g. 100 calls at once)
# do not stampede a single-writer SQLite Prefect server into HTTP 503 contention.
_DEFAULT_ENQUEUE_CONCURRENCY = 4

JobHandler = Callable[[dict[str, str]], Awaitable[Any] | Any]

_CACHE_LOCK = threading.Lock()
_DEPLOYMENT_CACHE: dict[tuple[str, str], Any] = {}
_ENSURE_LOCKS: dict[tuple[int, str, str], asyncio.Lock] = {}
_ENQUEUE_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def _import_prefect() -> dict[str, Any]:
    """Opt out of Prefect telemetry before lazily importing Prefect client symbols."""
    os.environ.setdefault("DO_NOT_TRACK", "1")
    prefect = require_optional("prefect", extra="jobs")
    orchestration = require_optional("prefect.client.orchestration", extra="jobs")
    exceptions = require_optional("prefect.exceptions", extra="jobs")
    filters = require_optional("prefect.client.schemas.filters", extra="jobs")
    objects = require_optional("prefect.client.schemas.objects", extra="jobs")
    runner_mod = require_optional("prefect.runner", extra="jobs")
    runtime_fr = require_optional("prefect.runtime.flow_run", extra="jobs")
    schedules_mod = require_optional("prefect.schedules", extra="jobs")
    states = require_optional("prefect.states", extra="jobs")
    return {
        "flow": prefect.flow,
        "PrefectClient": orchestration.PrefectClient,
        "SyncPrefectClient": orchestration.SyncPrefectClient,
        "ObjectNotFound": exceptions.ObjectNotFound,
        "DeploymentFilter": filters.DeploymentFilter,
        "DeploymentFilterId": filters.DeploymentFilterId,
        "DeploymentFilterName": filters.DeploymentFilterName,
        "FlowFilter": filters.FlowFilter,
        "FlowFilterName": filters.FlowFilterName,
        "FlowRunFilter": filters.FlowRunFilter,
        "FlowRunFilterId": filters.FlowRunFilterId,
        "FlowRunFilterState": filters.FlowRunFilterState,
        "FlowRunFilterStateType": filters.FlowRunFilterStateType,
        "StateType": objects.StateType,
        "Runner": runner_mod.Runner,
        "flow_run": runtime_fr,
        "Cron": schedules_mod.Cron,
        "Cancelled": states.Cancelled,
        "Crashed": states.Crashed,
        "Scheduled": states.Scheduled,
    }


def _cron_interval_seconds(cron: str, scheduled_at: datetime, timezone: str) -> float | None:
    """Return the minimum interval in seconds between consecutive ticks around ``scheduled_at``."""
    try:
        from prefect._vendor.croniter import croniter  # type: ignore[import-untyped]
    except Exception:  # noqa: BLE001 - optional internal fallback
        return None
    tz = ZoneInfo(timezone)
    local_at = scheduled_at.astimezone(tz)
    # Iterate in naive wall-clock time then re-attach tz to avoid croniter's DST get_prev drift.
    it = croniter(cron, local_at.replace(tzinfo=None))
    ticks = [it.get_prev(datetime)]
    for _ in range(14):
        ticks.append(it.get_next(datetime))
    utc_ticks = [
        (tick.replace(tzinfo=tz) if tick.tzinfo is None else tick).astimezone(UTC) for tick in ticks
    ]
    deltas = [(utc_ticks[i + 1] - utc_ticks[i]).total_seconds() for i in range(len(utc_ticks) - 1)]
    positive = [delta for delta in deltas if delta > 0]
    return min(positive) if positive else None


def _get_ensure_lock(api_url: str, queue: str) -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, api_url, queue)
    with _CACHE_LOCK:
        lock = _ENSURE_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _ENSURE_LOCKS[key] = lock
        return lock


def _get_enqueue_semaphore(api_url: str) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _CACHE_LOCK:
        per_url = _ENQUEUE_SEMAPHORES.get(loop)
        if per_url is None:
            per_url = {}
            _ENQUEUE_SEMAPHORES[loop] = per_url
        sem = per_url.get(api_url)
        if sem is None:
            sem = asyncio.Semaphore(_DEFAULT_ENQUEUE_CONCURRENCY)
            per_url[api_url] = sem
        return sem


def _queue_deployment_name(queue: str) -> str:
    return f"{queue}-job"


def _schedule_deployment_name(queue: str, kind: str) -> str:
    return f"{queue}-sched-{kind}"


def _cache_get(api_url: str, queue: str) -> Any | None:
    with _CACHE_LOCK:
        return _DEPLOYMENT_CACHE.get((api_url, queue))


def _cache_set(api_url: str, queue: str, deployment_id: Any) -> None:
    with _CACHE_LOCK:
        _DEPLOYMENT_CACHE[(api_url, queue)] = deployment_id


def _cache_pop(api_url: str, queue: str, expected_id: Any | None = None) -> None:
    with _CACHE_LOCK:
        key = (api_url, queue)
        if expected_id is None or _DEPLOYMENT_CACHE.get(key) == expected_id:
            _DEPLOYMENT_CACHE.pop(key, None)


@contextmanager
def _temp_env(updates: Mapping[str, str]) -> Any:
    previous = {k: os.environ.get(k) for k in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


async def _ensure_queue_deployment(
    client: Any,
    api_url: str,
    queue: str,
    object_not_found: type[BaseException],
) -> Any:
    """Return the queue deployment ID, creating it only if missing (never overwriting schedules)."""
    cached = _cache_get(api_url, queue)
    if cached is not None:
        return cached
    async with _get_ensure_lock(api_url, queue):
        cached = _cache_get(api_url, queue)
        if cached is not None:
            return cached
        dep_name = _queue_deployment_name(queue)
        full_name = f"{_QUEUE_FLOW}/{dep_name}"
        try:
            dep = await client.read_deployment_by_name(full_name)
            _cache_set(api_url, queue, dep.id)
            return dep.id
        except object_not_found:
            pass
        flow_id = await client.create_flow_from_name(_QUEUE_FLOW)
        deployment_id = await client.create_deployment(
            flow_id,
            name=dep_name,
            schedules=[],
        )
        _cache_set(api_url, queue, deployment_id)
        return deployment_id


async def _run_sync_in_daemon_thread(
    handler: Callable[[dict[str, str]], Any],
    payload: dict[str, str],
    *,
    kind: str,
) -> Any:
    """Run a plain sync handler on a daemon thread wired back to an ``asyncio.Future``."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    ctx = contextvars.copy_context()

    def _set_result(value: Any) -> None:
        if not future.done():
            future.set_result(value)
        elif inspect.iscoroutine(value):
            value.close()

    def _set_exception(exc: BaseException) -> None:
        if not future.done():
            future.set_exception(exc)

    def _target() -> None:
        try:
            result = ctx.run(handler, payload)
        except BaseException as exc:
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_exception, exc)
        else:
            delivered = False
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_result, result)
                    delivered = True
            if not delivered and inspect.iscoroutine(result):
                result.close()

    thread = threading.Thread(
        target=_target,
        name=f"infra2-sdk-job-{kind}",
        daemon=True,
    )
    thread.start()
    return await future


def _sanitize_handler_exception(kind: str, exc: Exception) -> Exception:
    """Return a redacted exception preserving class name with no unredacted attributes."""
    clean_msg = redact_value(str(exc))
    LOGGER.error("job failed: kind=%s error_type=%s detail=%s", kind, type(exc).__name__, clean_msg)
    cls = type(exc)
    try:
        candidate = cls(clean_msg)
        if (
            type(candidate) is cls
            and str(candidate) == clean_msg
            and not getattr(candidate, "__dict__", {})
        ):
            return candidate
    except Exception:  # noqa: BLE001 - fall back for custom exception constructors
        pass
    fallback_cls = type(cls.__name__, (RuntimeError,), {"__module__": cls.__module__})
    return fallback_cls(clean_msg)


async def _invoke_handler(
    kind: str,
    payload: dict[str, str],
    handlers: Mapping[str, JobHandler],
    timeouts: Mapping[str, float],
) -> Any:
    """Execute one job handler with unknown-kind guard, redaction, and optional timeout."""
    handler = handlers.get(kind)
    if handler is None:
        LOGGER.error("unknown job kind: %s", kind)
        raise ValueError(f"unknown job kind: {kind!r}")
    timeout = timeouts.get(kind)

    async def _call() -> Any:
        if inspect.iscoroutinefunction(handler):
            return await handler(payload)
        result = await _run_sync_in_daemon_thread(handler, payload, kind=kind)
        if inspect.isawaitable(result):
            return await result
        return result

    sanitized: Exception | None = None
    if timeout is not None:
        try:
            return await asyncio.wait_for(_call(), timeout=timeout)
        except TimeoutError:
            LOGGER.error("job timed out: kind=%s timeout_seconds=%s", kind, timeout)
            sanitized = TimeoutError(f"job {kind!r} timed out after {timeout}s")
        except Exception as exc:  # noqa: BLE001 - scrub before leaving handler boundary
            sanitized = _sanitize_handler_exception(kind, exc)
    else:
        try:
            return await _call()
        except Exception as exc:  # noqa: BLE001 - scrub before leaving handler boundary
            sanitized = _sanitize_handler_exception(kind, exc)
    raise sanitized from None


def _is_late_scheduled_run(
    sched: JobSchedule,
    scheduled_at: datetime,
    now: datetime,
) -> tuple[bool, float, float | None]:
    """Return ``(is_late, lag_seconds, max_lateness_seconds)``."""
    sched_utc = scheduled_at.replace(tzinfo=UTC) if scheduled_at.tzinfo is None else scheduled_at
    now_utc = now.replace(tzinfo=UTC) if now.tzinfo is None else now
    lag = (now_utc - sched_utc).total_seconds()
    max_lateness = (
        sched.max_lateness_seconds
        if sched.max_lateness_seconds is not None
        else _cron_interval_seconds(sched.cron, sched_utc, sched.timezone)
    )
    if max_lateness is not None and lag > max_lateness:
        return True, lag, max_lateness
    return False, lag, max_lateness


async def _cleanup_stale_schedules(
    client: Any,
    queue: str,
    active_kinds: set[str],
    pf: Mapping[str, Any],
) -> list[str]:
    """Delete ``<queue>-sched-*`` deployments under ``_SCHED_FLOW`` no longer registered."""
    prefix = f"{queue}-sched-"
    active_names = {_schedule_deployment_name(queue, kind) for kind in active_kinds}
    deployments = await client.read_deployments(
        flow_filter=pf["FlowFilter"](name=pf["FlowFilterName"](any_=[_SCHED_FLOW])),
        deployment_filter=pf["DeploymentFilter"](
            name=pf["DeploymentFilterName"](like_=f"{prefix}%")
        ),
    )
    removed: list[str] = []
    for dep in deployments:
        name = str(dep.name)
        if name.startswith(prefix) and name not in active_names:
            await client.delete_deployment(dep.id)
            removed.append(name)
            LOGGER.info("removed stale scheduled deployment: %s", name)
    return removed


async def _skip_flow_run(
    client: Any,
    run_id: Any,
    *,
    message: str,
    pf: Mapping[str, Any],
) -> bool:
    """Force a skipped scheduled run into ``CANCELLED`` (``name='Skipped'``)."""
    try:
        await client.set_flow_run_state(
            run_id,
            pf["Cancelled"](name="Skipped", message=message),
            force=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - keep poll/startup moving on transient errors
        LOGGER.warning("failed to mark run %s skipped: %s", run_id, redact_value(exc))
        return False


def _scheduled_run_time(run: Any) -> datetime | None:
    raw = getattr(run, "expected_start_time", None) or getattr(
        run, "next_scheduled_start_time", None
    )
    return raw if isinstance(raw, datetime) else None


async def _recover_scheduled_deployments(
    client: Any,
    sched_configs_by_dep_id: Mapping[str, tuple[Any, JobSchedule]],
    pf: Mapping[str, Any],
) -> None:
    """Clear leftover concurrency limits, crash orphaned runs, and skip stale queued runs."""
    if not sched_configs_by_dep_id:
        return
    dep_ids = [raw_id for raw_id, _ in sched_configs_by_dep_id.values()]
    for raw_id in dep_ids:
        with suppress(Exception):
            await client.delete_global_concurrency_limit_by_name(f"deployment:{raw_id}")

    dep_filter = pf["DeploymentFilter"](id=pf["DeploymentFilterId"](any_=dep_ids))
    page_size = 200
    seen_unfinished: set[str] = set()
    unfinished_offset = 0
    while True:
        # In Prefect 3.9.9, Submitting() carries StateType.PENDING and Late() carries SCHEDULED.
        unfinished = await client.read_flow_runs(
            deployment_filter=dep_filter,
            flow_run_filter=pf["FlowRunFilter"](
                state=pf["FlowRunFilterState"](
                    type=pf["FlowRunFilterStateType"](
                        any_=[
                            pf["StateType"].RUNNING,
                            pf["StateType"].PENDING,
                            pf["StateType"].CANCELLING,
                        ]
                    )
                )
            ),
            limit=page_size,
            offset=unfinished_offset,
        )
        if not unfinished:
            break
        crashed_in_page = 0
        new_in_page = 0
        for run in unfinished:
            run_id_str = str(run.id)
            if run_id_str in seen_unfinished:
                continue
            seen_unfinished.add(run_id_str)
            new_in_page += 1
            dep_key = str(getattr(run, "deployment_id", ""))
            entry = sched_configs_by_dep_id.get(dep_key)
            label = entry[1].kind if entry is not None else dep_key
            LOGGER.warning("recovering orphaned scheduled run: kind=%s run_id=%s", label, run.id)
            try:
                await client.set_flow_run_state(
                    run.id,
                    pf["Crashed"](message="Orphaned scheduled run recovered on worker startup"),
                    force=True,
                )
                crashed_in_page += 1
            except Exception as exc:  # noqa: BLE001 - keep startup moving on transient errors
                LOGGER.warning("failed to crash orphaned run %s: %s", run.id, redact_value(exc))
        if len(unfinished) < page_size or new_in_page == 0:
            break
        unfinished_offset += len(unfinished) - crashed_in_page

    now_utc = datetime.now(UTC)
    seen_queued: set[str] = set()
    offset = 0
    while True:
        queued = await client.read_flow_runs(
            deployment_filter=dep_filter,
            flow_run_filter=pf["FlowRunFilter"](
                state=pf["FlowRunFilterState"](
                    type=pf["FlowRunFilterStateType"](any_=[pf["StateType"].SCHEDULED])
                )
            ),
            limit=page_size,
            offset=offset,
        )
        if not queued:
            break
        skipped_in_page = 0
        new_in_page = 0
        for run in queued:
            run_id_str = str(run.id)
            if run_id_str in seen_queued:
                continue
            seen_queued.add(run_id_str)
            new_in_page += 1
            dep_key = str(getattr(run, "deployment_id", ""))
            entry = sched_configs_by_dep_id.get(dep_key)
            if entry is None:
                continue
            sched_cfg = entry[1]
            sched_at = _scheduled_run_time(run)
            if sched_at is None:
                continue
            is_late, lag, max_lateness = _is_late_scheduled_run(sched_cfg, sched_at, now_utc)
            if is_late:
                LOGGER.warning(
                    "skipping stale scheduled run on startup: kind=%s run_id=%s "
                    "lag_seconds=%.2f max_lateness_seconds=%.2f",
                    sched_cfg.kind,
                    run.id,
                    lag,
                    max_lateness or 0.0,
                )
                if await _skip_flow_run(
                    client,
                    run.id,
                    message=(
                        f"skipped stale scheduled run on startup "
                        f"(lag={lag:.2f}s > max={max_lateness or 0.0:.2f}s)"
                    ),
                    pf=pf,
                ):
                    skipped_in_page += 1
        if len(queued) < page_size or new_in_page == 0:
            break
        offset += len(queued) - skipped_in_page


def _install_scheduled_poller_guard(
    poller: Any,
    scheduled_configs: Mapping[str, JobSchedule],
    pf: Mapping[str, Any],
) -> None:
    """Enforce late-run skipping and single active run per scheduled deployment in the worker."""
    orig_get = poller._get_scheduled_flow_runs
    orig_submit = poller._submit_run
    active_by_dep: dict[str, set[str]] = {}

    async def _guarded_get_scheduled_flow_runs() -> list[Any]:
        runs = await orig_get()
        if not runs:
            return runs

        def _sort_key(run: Any) -> tuple[bool, datetime]:
            sched_at = _scheduled_run_time(run)
            if sched_at is None:
                return True, datetime.max.replace(tzinfo=UTC)
            utc_at = sched_at.replace(tzinfo=UTC) if sched_at.tzinfo is None else sched_at
            return False, utc_at

        ordered = sorted(runs, key=_sort_key)
        now_utc = datetime.now(UTC)
        selected: list[Any] = []
        batch_selected: set[str] = set()

        for run in ordered:
            dep_key = str(getattr(run, "deployment_id", ""))
            sched_cfg = scheduled_configs.get(dep_key)
            if sched_cfg is None:
                selected.append(run)
                continue

            run_id_str = str(run.id)
            active_for_dep = active_by_dep.get(dep_key, set())
            if run_id_str in active_for_dep:
                continue

            sched_at = _scheduled_run_time(run)
            if sched_at is not None:
                is_late, lag, max_lateness = _is_late_scheduled_run(sched_cfg, sched_at, now_utc)
                if is_late:
                    LOGGER.warning(
                        "skipping late scheduled run: kind=%s run_id=%s "
                        "lag_seconds=%.2f max_lateness_seconds=%.2f",
                        sched_cfg.kind,
                        run.id,
                        lag,
                        max_lateness or 0.0,
                    )
                    await _skip_flow_run(
                        poller._client,
                        run.id,
                        message=(
                            f"skipped late scheduled job "
                            f"(lag={lag:.2f}s > max={max_lateness or 0.0:.2f}s)"
                        ),
                        pf=pf,
                    )
                    continue

            has_other_active = bool(active_for_dep - {run_id_str})
            if has_other_active:
                if sched_at is None:
                    is_due = True
                else:
                    sched_utc = (
                        sched_at.replace(tzinfo=UTC) if sched_at.tzinfo is None else sched_at
                    )
                    is_due = sched_utc <= now_utc
                if is_due:
                    LOGGER.warning(
                        "skipping overlapping scheduled run: kind=%s run_id=%s",
                        sched_cfg.kind,
                        run.id,
                    )
                    await _skip_flow_run(
                        poller._client,
                        run.id,
                        message="previous scheduled run still active",
                        pf=pf,
                    )
                continue

            if dep_key in batch_selected:
                # Defer additional runs in the same poll batch until next poll.
                continue

            batch_selected.add(dep_key)
            selected.append(run)

        return selected

    async def _guarded_submit_run(flow_run: Any, task_group: Any, slot_token: Any) -> None:
        dep_key = str(getattr(flow_run, "deployment_id", ""))
        sched_cfg = scheduled_configs.get(dep_key)
        if sched_cfg is None:
            await orig_submit(flow_run, task_group, slot_token)
            return

        run_id_str = str(flow_run.id)
        active_set = active_by_dep.setdefault(dep_key, set())
        if active_set and run_id_str not in active_set:
            try:
                LOGGER.warning(
                    "skipping overlapping scheduled run: kind=%s run_id=%s",
                    sched_cfg.kind,
                    flow_run.id,
                )
                await _skip_flow_run(
                    poller._client,
                    flow_run.id,
                    message="previous scheduled run still active",
                    pf=pf,
                )
            finally:
                poller._limit_manager.release(slot_token)
                poller._submitting_flow_run_ids.discard(flow_run.id)
            return

        active_set.add(run_id_str)
        try:
            await orig_submit(flow_run, task_group, slot_token)
        finally:
            active_set.discard(run_id_str)
            if not active_set:
                active_by_dep.pop(dep_key, None)

    poller._get_scheduled_flow_runs = _guarded_get_scheduled_flow_runs
    poller._submit_run = _guarded_submit_run


def _make_concurrent_runner(
    runner_cls: type[Any],
    *,
    scheduled_configs: Mapping[str, JobSchedule] | None = None,
    pf: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Create a Prefect ``Runner`` subclass with concurrent shutdown cancel and non-overlap."""

    class _ConcurrentCancelRunner(runner_cls):  # type: ignore[valid-type, misc]
        async def __aenter__(self) -> Self:
            enter = getattr(super(), "__aenter__", None)
            result = await enter() if enter is not None else self
            poller = getattr(self, "_scheduled_run_poller", None)
            if scheduled_configs and pf is not None:
                if poller is not None:
                    _install_scheduled_poller_guard(poller, scheduled_configs, pf)
                else:
                    LOGGER.warning(
                        "scheduled poller guard not installed: runner has no _scheduled_run_poller"
                    )
            return result

        async def cancel_all(self) -> None:
            manager = getattr(self, "_cancellation_manager", None)
            if manager is None:
                return
            flow_run_ids = list(manager._process_manager.flow_run_ids())
            if not flow_run_ids:
                return

            async def _cancel_one(flow_run_id: Any) -> None:
                handle = manager._process_manager.get(flow_run_id)
                if handle is None:
                    return
                try:
                    flow_run = await manager._client.read_flow_run(flow_run_id)
                    await manager.cancel(flow_run, state_msg="Runner is shutting down.")
                except Exception:  # noqa: BLE001 - best-effort concurrent shutdown
                    LOGGER.exception("exception while cancelling flow run %s", flow_run_id)

            await asyncio.gather(
                *(_cancel_one(fid) for fid in flow_run_ids), return_exceptions=True
            )

    return _ConcurrentCancelRunner(**kwargs)


def _validate_name(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _NAME_RE.match(cleaned):
        raise ValueError(
            f"{label} must match {_NAME_RE.pattern!r} (no spaces or slashes), got {value!r}"
        )
    return cleaned


class JobSchedule(ContractModel):
    """Cron schedule for one job kind managed exclusively by the worker."""

    kind: str
    cron: str
    timezone: str = "UTC"
    max_lateness_seconds: float | None = None
    payload: dict[str, str] = Field(default_factory=dict)

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        return _validate_name(value, "schedule kind")

    @field_validator("cron")
    @classmethod
    def _check_cron(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("cron expression must not be empty")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("timezone must not be empty")
        try:
            ZoneInfo(cleaned)
        except Exception:  # noqa: BLE001 - ZoneInfoNotFoundError is a KeyError
            raise ValueError(f"unknown timezone: {cleaned!r}") from None
        return cleaned

    @field_validator("max_lateness_seconds")
    @classmethod
    def _check_max_lateness(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return validate_positive_float(value, label="max_lateness_seconds")


class Jobs(ContractModel):
    """Prefect-backed background and scheduled job adapter.

    Use ``Jobs.from_env()`` in applications and workers (requires ``PREFECT_API_URL`` and
    ``JOBS_QUEUE`` with no default). Use ``Jobs.in_process(...)`` explicitly in tests.
    """

    queue: str
    api_url: str = ""
    mode: Literal["prefect", "in_process"] = "prefect"

    _in_process_handlers: dict[str, JobHandler] | None = PrivateAttr(default=None)
    _in_process_timeouts: dict[str, float] = PrivateAttr(default_factory=dict)
    _in_process_queue: list[tuple[str, str, dict[str, str], datetime | None]] = PrivateAttr(
        default_factory=list
    )
    _in_process_results: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @field_validator("queue")
    @classmethod
    def _check_queue(cls, value: str) -> str:
        return _validate_name(value, "JOBS_QUEUE")

    @model_validator(mode="after")
    def _check_mode(self) -> Self:
        if self.mode == "in_process":
            return self
        cleaned = self.api_url.strip()
        if not cleaned:
            raise ValueError("PREFECT_API_URL is required (never falls back to in-process mode)")
        validate_http_url(cleaned, label="PREFECT_API_URL", allow_fragment=False)
        object.__setattr__(self, "api_url", cleaned.rstrip("/"))
        return self

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Self:
        """Build a ``Jobs`` adapter from ``PREFECT_API_URL`` and ``JOBS_QUEUE``.

        Raises ``ValueError`` if either variable is missing or blank. Never falls back to
        in-process mode.
        """
        env = os.environ if environ is None else environ
        api_url = str(env.get(RuntimeEnvKey.PREFECT_API_URL.value, "")).strip()
        queue = str(env.get(RuntimeEnvKey.JOBS_QUEUE.value, "")).strip()
        missing = [
            name
            for name, val in (
                (RuntimeEnvKey.PREFECT_API_URL.value, api_url),
                (RuntimeEnvKey.JOBS_QUEUE.value, queue),
            )
            if not val
        ]
        if missing:
            raise ValueError(f"missing required jobs environment variable(s): {', '.join(missing)}")
        return cls(queue=queue, api_url=api_url)

    @classmethod
    def in_process(
        cls,
        queue: str,
        *,
        handlers: Mapping[str, JobHandler] | None = None,
        timeouts: Mapping[str, float] | None = None,
    ) -> Self:
        """Create an explicit test-only in-process ``Jobs`` instance requiring no server."""
        validated_timeouts = {
            kind: validate_positive_float(sec, label=f"timeout for {kind!r}")
            for kind, sec in (timeouts or {}).items()
        }
        instance = cls(queue=queue, api_url="", mode="in_process")
        instance._in_process_handlers = dict(handlers) if handlers is not None else None
        instance._in_process_timeouts = validated_timeouts
        return instance

    @property
    def queue_deployment_name(self) -> str:
        """Deployment name for ad-hoc queued jobs (``<queue>-job``)."""
        return _queue_deployment_name(self.queue)

    def schedule_deployment_name(self, kind: str) -> str:
        """Deployment name for one scheduled kind (``<queue>-sched-<kind>``)."""
        return _schedule_deployment_name(self.queue, _validate_name(kind, "schedule kind"))

    def probe(self, *, timeout: float = _DEFAULT_PROBE_TIMEOUT) -> ProbeResult:
        """Check Prefect ``/api/health`` without raising. Error details are redacted."""
        started = time.monotonic()
        if self.mode == "in_process":
            return ProbeResult(
                name="jobs",
                ok=True,
                detail="in_process",
                duration_ms=(time.monotonic() - started) * 1000.0,
            )
        health_url = f"{self.api_url}/health"
        try:
            req = urllib.request.Request(health_url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                status = getattr(resp, "status", resp.getcode())
                ok = 200 <= int(status) < 300
                detail = f"http {status}"
        except urllib.error.HTTPError as exc:
            ok = False
            detail = redact_value(f"http {exc.code}: {exc.reason}")
        except Exception as exc:  # noqa: BLE001 - probe never raises
            ok = False
            detail = redact_value(exc)
        return ProbeResult(
            name="jobs",
            ok=ok,
            detail=detail,
            duration_ms=(time.monotonic() - started) * 1000.0,
        )

    def registered(self) -> bool:
        """True when the Prefect server knows this queue's ``<queue>-job`` deployment."""
        if self.mode == "in_process":
            return True
        try:
            pf = _import_prefect()
            full_name = f"{_QUEUE_FLOW}/{self.queue_deployment_name}"
            with pf["SyncPrefectClient"](api=self.api_url) as client:
                client.read_deployment_by_name(full_name)
            return True
        except Exception:  # noqa: BLE001 - not yet registered or unreachable
            return False

    async def enqueue(
        self,
        kind: str,
        payload: Mapping[str, str] | None = None,
        *,
        at: datetime | None = None,
    ) -> str:
        """Queue a job flow run on ``<queue>-job`` (or run/buffer in explicit in-process mode).

        If ``at`` is given, it must be timezone-aware and schedules the run for that instant.
        Returns the flow run ID string.
        """
        clean_kind = _validate_name(kind, "job kind")
        if at is not None and at.tzinfo is None:
            raise ValueError("scheduled time 'at' must be timezone-aware")
        body = {str(k): str(v) for k, v in (payload or {}).items()}

        if self.mode == "in_process":
            run_id = str(uuid.uuid4())
            if self._in_process_handlers is not None:
                with bind_log_context(kind=clean_kind, run_id=run_id):
                    await _invoke_handler(
                        clean_kind,
                        body,
                        self._in_process_handlers,
                        self._in_process_timeouts,
                    )
                self._in_process_results.append(
                    {"run_id": run_id, "kind": clean_kind, "status": "completed"}
                )
            else:
                self._in_process_queue.append((run_id, clean_kind, body, at))
            return run_id

        pf = _import_prefect()
        object_not_found = pf["ObjectNotFound"]
        state = pf["Scheduled"](scheduled_time=at.astimezone(UTC)) if at is not None else None
        try:
            async with (
                _get_enqueue_semaphore(self.api_url),
                pf["PrefectClient"](api=self.api_url) as client,
            ):
                for attempt in range(2):
                    deployment_id = await _ensure_queue_deployment(
                        client, self.api_url, self.queue, object_not_found
                    )
                    try:
                        run = await client.create_flow_run_from_deployment(
                            deployment_id,
                            name=clean_kind,
                            parameters={"kind": clean_kind, "payload": body},
                            state=state,
                        )
                        return str(run.id)
                    except object_not_found:
                        _cache_pop(self.api_url, self.queue, expected_id=deployment_id)
                        if attempt == 1:
                            raise
        except Exception as exc:  # noqa: BLE001 - sanitize transport/server error details
            detail = redact_value(exc)
            LOGGER.warning("job not queued: kind=%s error=%s", clean_kind, detail)
            raise RuntimeError(f"job queue unavailable: {detail}") from None
        raise RuntimeError("job queue unavailable")  # pragma: no cover

    def enqueue_sync(
        self,
        kind: str,
        payload: Mapping[str, str] | None = None,
        *,
        at: datetime | None = None,
    ) -> str:
        """Synchronous convenience wrapper around ``enqueue()``."""
        return asyncio.run(self.enqueue(kind, payload, at=at))

    def run(
        self,
        handlers: Mapping[str, JobHandler],
        *,
        at_start: Callable[[], Awaitable[Any] | Any] | None = None,
        schedules: Sequence[JobSchedule] = (),
        timeouts: Mapping[str, float] | None = None,
        service_name: str | None = None,
        manifest: Any | None = None,
        query_seconds: float = _DEFAULT_QUERY_SECONDS,
        limit: int | None = None,
    ) -> None:
        """Run the worker for ``<queue>-job`` and any registered ``schedules``.

        Starts telemetry, binds ``kind`` and ``run_id`` into log context, enforces per-kind
        ``timeouts`` (failing the run and freeing its slot), fails unknown kinds without
        retrying, removes stale ``<queue>-sched-*`` deployments, and cancels running jobs
        concurrently on ``SIGTERM``.
        """
        handler_map = dict(handlers)
        timeout_map = {
            kind: validate_positive_float(sec, label=f"timeout for {kind!r}")
            for kind, sec in (timeouts or {}).items()
        }
        seen_kinds: set[str] = set()
        for sched in schedules:
            if sched.kind in seen_kinds:
                raise ValueError(f"duplicate schedule kind: {sched.kind!r}")
            if sched.kind not in handler_map:
                raise ValueError(f"schedule kind {sched.kind!r} has no handler")
            seen_kinds.add(sched.kind)

        worker_name = service_name or f"{self.queue}-worker"

        if self.mode == "in_process":
            effective_timeouts = {**self._in_process_timeouts, **timeout_map}
            asyncio.run(
                self._run_in_process(
                    handler_map,
                    at_start=at_start,
                    timeouts=effective_timeouts,
                    worker_name=worker_name,
                    manifest=manifest,
                )
            )
            return

        pf = _import_prefect()
        flow = pf["flow"]
        flow_run_rt = pf["flow_run"]

        async def _run_job_body(kind: str, payload: dict[str, str] | None = None) -> None:
            run_id = str(getattr(flow_run_rt, "id", "") or "")
            with (
                Telemetry.init(worker_name, manifest=manifest, log_level=None),
                bind_log_context(kind=kind, run_id=run_id),
            ):
                await _invoke_handler(kind, dict(payload or {}), handler_map, timeout_map)

        async def _serve() -> None:
            with Telemetry.init(worker_name, manifest=manifest):
                runner_kwargs: dict[str, Any] = {
                    "query_seconds": query_seconds,
                    "pause_on_shutdown": False,
                }
                if limit is not None:
                    runner_kwargs["limit"] = limit
                sched_configs_by_dep_id: dict[str, tuple[Any, JobSchedule]] = {}
                sched_configs_by_key: dict[str, JobSchedule] = {}
                runner = _make_concurrent_runner(
                    pf["Runner"],
                    scheduled_configs=sched_configs_by_key,
                    pf=pf,
                    **runner_kwargs,
                )

                @flow(name=_QUEUE_FLOW, retries=0, log_prints=False)
                async def _queue_flow(kind: str, payload: dict[str, str] | None = None) -> None:
                    await _run_job_body(kind, payload)

                await runner.aadd_flow(_queue_flow, name=self.queue_deployment_name)

                for sched in schedules:

                    def _make_scheduled_flow(sched_cfg: JobSchedule) -> Any:
                        @flow(name=_SCHED_FLOW, retries=0, log_prints=False)
                        async def _scheduled_flow(
                            kind: str,
                            payload: dict[str, str] | None = None,
                        ) -> Any:
                            run_id = str(getattr(flow_run_rt, "id", "") or "")
                            scheduled_at = getattr(flow_run_rt, "scheduled_start_time", None)
                            if isinstance(scheduled_at, datetime):
                                is_late, lag, max_lateness = _is_late_scheduled_run(
                                    sched_cfg, scheduled_at, datetime.now(UTC)
                                )
                                if is_late:
                                    with bind_log_context(kind=kind, run_id=run_id):
                                        LOGGER.warning(
                                            "skipping late scheduled job: lag_seconds=%.2f "
                                            "max_lateness_seconds=%.2f",
                                            lag,
                                            max_lateness or 0.0,
                                        )
                                    return pf["Cancelled"](
                                        name="Skipped",
                                        message=(
                                            f"skipped late scheduled job "
                                            f"(lag={lag:.2f}s > max={max_lateness or 0.0:.2f}s)"
                                        ),
                                    )
                            run_uuid: uuid.UUID | None = None
                            if run_id:
                                with suppress(ValueError):
                                    run_uuid = uuid.UUID(run_id)
                            if run_uuid is not None:
                                try:
                                    async with pf["PrefectClient"](api=self.api_url) as client:
                                        current_run = await client.read_flow_run(run_uuid)
                                        dep_id = getattr(current_run, "deployment_id", None)
                                        if dep_id is not None:
                                            other_running = await client.read_flow_runs(
                                                deployment_filter=pf["DeploymentFilter"](
                                                    id=pf["DeploymentFilterId"](any_=[dep_id])
                                                ),
                                                flow_run_filter=pf["FlowRunFilter"](
                                                    id=pf["FlowRunFilterId"](not_any_=[run_uuid]),
                                                    state=pf["FlowRunFilterState"](
                                                        type=pf["FlowRunFilterStateType"](
                                                            any_=[pf["StateType"].RUNNING]
                                                        )
                                                    ),
                                                ),
                                                limit=1,
                                            )
                                        else:
                                            other_running = []
                                except Exception as exc:  # noqa: BLE001
                                    LOGGER.warning(
                                        "overlap check failed for kind=%s run_id=%s: %s",
                                        kind,
                                        run_id,
                                        redact_value(exc),
                                    )
                                else:
                                    if other_running:
                                        with bind_log_context(kind=kind, run_id=run_id):
                                            LOGGER.warning(
                                                "skipping overlapping scheduled job: "
                                                "other_run_id=%s",
                                                other_running[0].id,
                                            )
                                        return pf["Cancelled"](
                                            name="Skipped",
                                            message=(
                                                "another run of this scheduled kind "
                                                "is already running"
                                            ),
                                        )
                            await _run_job_body(kind, payload)
                            return None

                        return _scheduled_flow

                    cron_schedule = pf["Cron"](sched.cron, timezone=sched.timezone)
                    dep_id = await runner.aadd_flow(
                        _make_scheduled_flow(sched),
                        name=self.schedule_deployment_name(sched.kind),
                        schedule=cron_schedule,
                        concurrency_limit=None,
                        parameters={"kind": sched.kind, "payload": dict(sched.payload)},
                    )
                    dep_key = str(dep_id)
                    sched_configs_by_dep_id[dep_key] = (dep_id, sched)
                    sched_configs_by_key[dep_key] = sched

                async with pf["PrefectClient"](api=self.api_url) as client:
                    await _cleanup_stale_schedules(client, self.queue, seen_kinds, pf)
                    await _recover_scheduled_deployments(client, sched_configs_by_dep_id, pf)

                if at_start is not None:
                    started = at_start()
                    if inspect.isawaitable(started):
                        await started

                await runner.start()

        with _temp_env({"DO_NOT_TRACK": "1", RuntimeEnvKey.PREFECT_API_URL.value: self.api_url}):
            asyncio.run(_serve())

    async def _run_in_process(
        self,
        handlers: Mapping[str, JobHandler],
        *,
        at_start: Callable[[], Awaitable[Any] | Any] | None,
        timeouts: Mapping[str, float],
        worker_name: str,
        manifest: Any | None,
    ) -> None:
        with Telemetry.init(worker_name, manifest=manifest, log_level=None):
            if at_start is not None:
                started = at_start()
                if inspect.isawaitable(started):
                    await started
            pending = list(self._in_process_queue)
            self._in_process_queue.clear()
            for run_id, kind, payload, _at in pending:
                with bind_log_context(kind=kind, run_id=run_id):
                    try:
                        await _invoke_handler(kind, payload, handlers, timeouts)
                        self._in_process_results.append(
                            {"run_id": run_id, "kind": kind, "status": "completed"}
                        )
                    except Exception as exc:  # noqa: BLE001 - record failed run without retrying
                        self._in_process_results.append(
                            {
                                "run_id": run_id,
                                "kind": kind,
                                "status": "failed",
                                "error": redact_value(exc),
                            }
                        )


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "JobSchedule",
    "Jobs",
)
