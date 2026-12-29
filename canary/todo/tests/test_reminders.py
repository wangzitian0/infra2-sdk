"""The reminder: what the route asks for, and what the flow delivers. Prefect is stood in for."""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import cloudpickle
import pytest
import reminders
from conftest import load_todo_module, signed_in, wire_fake_redis, wire_fake_todo_pg
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import TestClient

TRACE = "0af7651916cd43dd8448eb211c80319c"


@pytest.fixture
def app(monkeypatch) -> tuple[Any, Any, TestClient]:
    module = load_todo_module("todo_app_reminders")
    store = wire_fake_todo_pg(monkeypatch)
    signed_in(module, store)
    fake = wire_fake_redis(monkeypatch, module)
    monkeypatch.setattr(reminders, "Redis", lambda **_k: fake)
    monkeypatch.setenv("PREFECT_API_URL", "http://prefect:4200/api")
    return module, store, TestClient(module.fastapi_app)


def _todo(client: TestClient) -> int:
    return client.post("/api/todos", json={"title": "call the tiler"}).json()["id"]


def test_a_reminder_of_a_missing_todo_schedules_nothing(app, monkeypatch) -> None:
    module, _, client = app
    asked: list[int] = []
    monkeypatch.setattr(module, "_schedule_reminder", lambda todo_id, *_a: asked.append(todo_id))

    assert client.post("/api/todos/99/remind").status_code == 404
    assert asked == []


def test_a_reminder_that_cannot_be_scheduled_leaves_no_waiting_todo(app, monkeypatch) -> None:
    module, store, client = app
    todo_id = _todo(client)

    def down(*_a: Any) -> None:
        raise ConnectionError("prefect is down")

    monkeypatch.setattr(module, "_schedule_reminder", down)
    answer = client.post(f"/api/todos/{todo_id}/remind", json={"seconds": 10})

    assert answer.status_code == 502 and answer.json()["error"] == "Reminder not scheduled"
    assert store.rows[0]["remind_at"] is None


@pytest.mark.parametrize("seconds", [0, 3601])
def test_a_reminder_is_between_one_second_and_one_hour(app, seconds) -> None:
    _, _, client = app
    assert (
        client.post(f"/api/todos/{_todo(client)}/remind", json={"seconds": seconds}).status_code
        == 400
    )


def test_a_reminder_is_delivered_once_in_the_trace_of_its_request(app, monkeypatch) -> None:
    module, store, client = app
    todo_id = _todo(client)
    asked: list[Any] = []
    monkeypatch.setattr(module, "_schedule_reminder", lambda _id, at, _s: asked.append(at))
    assert client.post(f"/api/todos/{todo_id}/remind").status_code == 202

    assert client.get("/api/todos").json()[0]["reminded_at"] is None  # now in the feed
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(reminders, "track_event", lambda name, props: events.append((name, props)))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, "get_tracer_provider", lambda: provider)
    traceparent = f"00-{TRACE}-b7ad6b7169203331-01"

    assert reminders.deliver(todo_id, asked[0], traceparent) is True
    assert reminders.deliver(todo_id, asked[0], traceparent) is False  # the same run twice

    assert store.rows[0]["reminded_at"] is not None
    assert [(name, props["trace_id"]) for name, props in events] == [
        ("canary_reminder_delivered", TRACE)
    ]
    # Every span of the delivery, the database connection too, is in the trace of the request.
    spans = exporter.get_finished_spans()
    assert {format(s.context.trace_id, "032x") for s in spans} == {TRACE}
    delivery = [s for s in spans if s.name == "canary.reminder.deliver"]
    outcomes = [s.attributes["canary.reminder.outcome"] for s in delivery]
    assert outcomes == ["ok", "nothing_to_deliver"]
    assert client.get("/api/todos").json()[0]["reminded_at"] is not None, "the feed is stale"


def test_the_latest_request_says_when_the_reminder_comes(app, monkeypatch) -> None:
    module, store, client = app
    todo_id = _todo(client)
    asked: list[Any] = []
    monkeypatch.setattr(module, "_schedule_reminder", lambda _id, at, _s: asked.append(at))
    for seconds in (10, 3600):
        client.post(f"/api/todos/{todo_id}/remind", json={"seconds": seconds})

    database = "postgresql://unused"
    assert reminders.mark_delivered(todo_id, asked[0], database) is False  # the run at 10 s
    assert store.rows[0]["reminded_at"] is None

    def down(*_a: Any) -> None:
        raise ConnectionError("prefect is down")

    monkeypatch.setattr(module, "_schedule_reminder", down)
    assert client.post(f"/api/todos/{todo_id}/remind").status_code == 502
    assert store.rows[0]["remind_at"] == asked[1]  # the earlier reminder still stands
    assert reminders.mark_delivered(todo_id, asked[1], database) is True


def test_the_flow_takes_its_parameters_where_the_runner_runs_it() -> None:
    """The runner pickles the served flow out of the script and validates its parameters in a
    child process. No unit call of `deliver` sees what fails there."""
    script = Path(reminders.__file__)
    served = runpy.run_path(str(script), run_name="served_script")["remind"]
    runner = (
        "import sys, cloudpickle\n"
        "flow = cloudpickle.loads(sys.stdin.buffer.read())\n"
        "asked = {'todo_id': 7, 'remind_at': '2026-01-01T00:00:00.000001+00:00'}\n"
        "print(flow.validate_parameters(asked)['todo_id'])\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", runner],
        input=cloudpickle.dumps(served),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": str(script.parent)},
        timeout=60,
        check=False,
    )

    assert done.returncode == 0 and done.stdout.split()[-1] == b"7", done.stderr[-2000:]


def test_the_server_refuses_to_serve_without_a_prefect_url(monkeypatch, capsys) -> None:
    monkeypatch.delenv("PREFECT_API_URL", raising=False)
    with pytest.raises(SystemExit) as stopped:
        reminders.main([])
    assert stopped.value.code == 2 and "PREFECT_API_URL is not set" in capsys.readouterr().err
