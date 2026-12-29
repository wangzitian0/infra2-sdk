#!/usr/bin/env python3
"""The reminder of the Canary Todo: a Prefect flow that delivers one message at the time asked.

    python reminders.py               # serve the flow (needs PREFECT_API_URL), in the image
    python reminders.py --registered  # exit 0 when the Prefect server knows the deployment

The App schedules a run of the flow (`POST /api/todos/{id}/remind`). The run marks the todo, and
the page shows the message. The run continues the trace of the request that asked for it.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.propagate import extract
from prefect import flow
from prefect.client.orchestration import get_client

from infra2_sdk.analytics import flush_analytics, track_event
from infra2_sdk.config import EnvironmentManifest, assert_env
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
                context = span.get_span_context()
                track_event(
                    REMINDER_DELIVERED,
                    {
                        "service": cfg.canary_service_name,
                        "trace_id": format(context.trace_id, "032x"),
                    },
                )
        flush_analytics(5.0)
    return delivered


@flow(name=REMINDER_FLOW, log_prints=False)
def remind(todo_id: int, remind_at: str, traceparent: str = "") -> bool:
    # Built-in types only: the runner validates them in a child process, where an annotation that
    # names an import of this script does not resolve, and every run fails.
    return deliver(todo_id, datetime.fromisoformat(remind_at), traceparent)


def registered(service: str) -> bool:
    """True when the Prefect server holds the deployment that the App asks for."""
    with get_client(sync_client=True) as client:
        try:
            client.read_deployment_by_name(f"{REMINDER_FLOW}/{service}")
        except Exception:  # noqa: BLE001 - not there, or no server: the answer is "not yet"
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the reminder flow of the Canary Todo")
    parser.add_argument("--registered", action="store_true", help="only ask the Prefect server")
    args = parser.parse_args(argv)
    cfg = CanarySettings.from_environ(os.environ)
    if args.registered:
        return 0 if registered(cfg.canary_service_name) else 1
    if not cfg.prefect_api_url:
        parser.error("PREFECT_API_URL is not set")
    assert_env(
        EnvironmentManifest.from_model(CanarySettings, source="canary/todo"), environ=os.environ
    )
    remind.serve(name=cfg.canary_service_name, print_starting_message=False)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
