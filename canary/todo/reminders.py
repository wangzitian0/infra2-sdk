#!/usr/bin/env python3
"""The reminder worker of the Canary Todo, backed by ``infra2_sdk.jobs``.

    python reminders.py               # run the jobs worker (needs PREFECT_API_URL), in the image
    python reminders.py --registered  # exit 0 when the Prefect server knows the queue deployment

The App queues a reminder job (``POST /api/todos/{id}/remind``). The worker marks the todo, and
the page shows the message. The job continues the trace of the request that asked for it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.propagate import extract

from infra2_sdk.analytics import track_event
from infra2_sdk.config import EnvironmentManifest, RuntimeEnvKey, assert_env
from infra2_sdk.jobs import Jobs, JobSchedule
from infra2_sdk.notify import Notify
from infra2_sdk.storage import Postgres, Redis
from infra2_sdk.telemetry import Telemetry

try:
    import feed
    from canary_settings import CanarySettings
    from operations import (
        OPERATION_LOG,
        OPERATION_METRIC,
        REMINDER_DELIVERED,
        REMINDER_FLOW,
    )
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import feed
    from canary_settings import CanarySettings
    from operations import (
        OPERATION_LOG,
        OPERATION_METRIC,
        REMINDER_DELIVERED,
        REMINDER_FLOW,
    )

LOGGER = logging.getLogger("platform-todo-reminder")
REMINDER_SWEEP_KIND = "reminder-sweep"
REMINDER_SWEEP_SCHEDULE = JobSchedule(
    kind=REMINDER_SWEEP_KIND,
    cron=os.environ.get("REMINDER_SWEEP_CRON", "* * * * *").strip() or "* * * * *",
    timezone="UTC",
    max_lateness_seconds=30.0,
)


def jobs_client(cfg: CanarySettings) -> Jobs:
    """Build the ``Jobs`` adapter for this Canary slot.

    Uses ``JOBS_QUEUE`` when set, otherwise falls back to the slot's ``canary_service_name``
    so callers that have not yet injected ``JOBS_QUEUE`` keep working.
    """
    queue = os.environ.get(RuntimeEnvKey.JOBS_QUEUE.value, "").strip() or cfg.canary_service_name
    return Jobs(queue=queue, api_url=cfg.prefect_api_url)


def mark_delivered(todo_id: int, remind_at: datetime, database_url: str) -> bool:
    """Mark the reminder of one todo delivered. False when there is nothing to deliver: the todo
    is gone, a run delivered it, or a later request moved the reminder to another time."""
    postgres = Postgres(url=database_url, connect_timeout=5.0, statement_timeout=5.0)
    with postgres.connection() as conn:
        row = conn.execute(
            "UPDATE todos SET reminded_at = now() WHERE id = %s AND remind_at = %s "
            "AND reminded_at IS NULL RETURNING id",
            (todo_id, remind_at),
        ).fetchone()
    return row is not None


def deliver(todo_id: int, remind_at: datetime, traceparent: str = "") -> bool:
    """One delivery, with its span, log line, metric and product event."""
    cfg = CanarySettings.from_environ(os.environ)
    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    with Telemetry.init(f"{cfg.canary_service_name}-reminder", manifest=manifest):
        tracer = otel_trace.get_tracer("canary.reminder")
        parent = extract({"traceparent": traceparent}) if traceparent else None
        with tracer.start_as_current_span("canary.reminder.deliver", context=parent) as span:
            delivered = mark_delivered(todo_id, remind_at, cfg.database_url)
            if delivered and cfg.redis_url:  # the page reads the list from the feed
                feed.changed(
                    Redis(url=cfg.redis_url, connect_timeout=2.0, socket_timeout=2.0).client(),
                    f"{cfg.redis_key_prefix}feed:",
                )
            outcome = "ok" if delivered else "nothing_to_deliver"
            span.set_attribute("canary.todo.id", todo_id)
            span.set_attribute("canary.reminder.outcome", outcome)
            otel_metrics.get_meter("canary.reminder").create_counter(
                OPERATION_METRIC, unit="1"
            ).add(1, {"operation": REMINDER_DELIVERED, "outcome": outcome})
            LOGGER.info(OPERATION_LOG, REMINDER_DELIVERED, outcome)
            if delivered:
                notifier = Notify.from_env(os.environ)
                if "reminder" in notifier.tags:
                    asyncio.run(
                        notifier.send(
                            "reminder",
                            f"Reminder: todo #{todo_id}",
                            f"Todo #{todo_id} is due at {remind_at.isoformat()}.",
                        )
                    )
                context = span.get_span_context()
                track_event(
                    REMINDER_DELIVERED,
                    {
                        "service": cfg.canary_service_name,
                        "trace_id": format(context.trace_id, "032x"),
                    },
                    background=False,  # the run can end with its process: send it now
                )
    return delivered


async def handle_reminder(payload: dict[str, str]) -> bool:
    """Job handler for queued reminder deliveries."""
    return await asyncio.to_thread(
        deliver,
        int(payload["todo_id"]),
        datetime.fromisoformat(payload["remind_at"]),
        payload.get("traceparent", ""),
    )


def _count_overdue_reminders() -> int:
    cfg = CanarySettings.from_environ(os.environ)
    postgres = Postgres(url=cfg.database_url, connect_timeout=5.0, statement_timeout=5.0)
    with postgres.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM todos WHERE remind_at <= now() AND reminded_at IS NULL"
        ).fetchone()
    overdue = int(row[0]) if row else 0
    LOGGER.info("reminder sweep overdue=%d", overdue)
    return overdue


async def handle_reminder_sweep(_payload: dict[str, str]) -> int:
    """Scheduled sweep that logs the count of overdue undelivered reminders."""
    return await asyncio.to_thread(_count_overdue_reminders)


def registered(service: str) -> bool:
    """True when the Prefect server holds the queue deployment that the App asks for."""
    cfg = CanarySettings.from_environ(os.environ)
    if not cfg.prefect_api_url:
        return False
    queue = os.environ.get(RuntimeEnvKey.JOBS_QUEUE.value, "").strip() or service
    return Jobs(queue=queue, api_url=cfg.prefect_api_url).registered()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the reminder worker of the Canary Todo")
    parser.add_argument("--registered", action="store_true", help="only ask the Prefect server")
    args = parser.parse_args(argv)
    cfg = CanarySettings.from_environ(os.environ)
    if args.registered:
        return 0 if registered(cfg.canary_service_name) else 1
    if not cfg.prefect_api_url:
        parser.error("PREFECT_API_URL is not set")
    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    assert_env(manifest, environ=os.environ)
    jobs = jobs_client(cfg)
    sweep_schedule = JobSchedule(
        kind=REMINDER_SWEEP_KIND,
        cron=cfg.reminder_sweep_cron,
        timezone="UTC",
        max_lateness_seconds=30.0,
    )
    jobs.run(
        {
            REMINDER_FLOW: handle_reminder,
            REMINDER_SWEEP_KIND: handle_reminder_sweep,
        },
        schedules=(sweep_schedule,),
        timeouts={
            REMINDER_FLOW: 60.0,
            REMINDER_SWEEP_KIND: 60.0,
        },
        service_name=f"{cfg.canary_service_name}-reminder",
        manifest=manifest,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
