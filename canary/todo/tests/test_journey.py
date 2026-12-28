"""`journey.py` against the served App, and the upload routes that it uses.

PostgreSQL is the fake of `conftest.py`; S3 is a dictionary with a GET server for its
presigned URLs.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import journey
import pytest
import reminders
import uvicorn
import yaml
from botocore.exceptions import ClientError
from conftest import FakeRedis, load_todo_module, wire_fake_todo_pg
from demo_data import TASKS
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from operations import EVERY_OPERATION, OPERATIONS, REMINDER_DELIVERED
from starlette.testclient import TestClient

S3_ENV = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY")
FULL_JOURNEY = [
    "health",
    "session_start",
    "session_view",
    "create",
    "list",
    "move",
    "update",
    "remind",
    "upload",
    "attach",
    "presign",
    "download",
    "delete_file",
    "reminder",
    "delete_todo",
    "file_gone",
    "todo_gone",
    "session_end",
]


@pytest.fixture
def stack(monkeypatch) -> Iterator[SimpleNamespace]:
    todo_mod = load_todo_module("todo_app_journey")
    state = SimpleNamespace(
        module=todo_mod,
        app=todo_mod.fastapi_app,
        todos=wire_fake_todo_pg(monkeypatch),
        redis=FakeRedis(),
        events=[],  # (name, properties) of each product event
        scheduled=[],  # (todo id, traceparent) of each reminder run that the App asked for
        objects={},
        downloads=[],  # the traceparent of each GET of a presigned URL
        gate_at_store=[],  # the gate header as the object store got it
        corrupt=False,
    )

    class Files(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            state.downloads.append(self.headers.get("traceparent"))
            state.gate_at_store.append(self.headers.get("X-Gate"))
            data = state.objects.get(self.path.split("?")[0].lstrip("/"))
            body = b"" if data is None else (b"other bytes" if state.corrupt else data)
            self.send_response(404 if data is None else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    files = ThreadingHTTPServer(("127.0.0.1", 0), Files)
    # A short poll: `shutdown` of each test waits for one.
    threading.Thread(
        target=files.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()

    class FakeS3:
        bucket = "canary"

        @classmethod
        def from_env(cls, *_a: Any, **_k: Any) -> FakeS3:
            return cls()

        def __enter__(self) -> FakeS3:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def client(self) -> FakeS3:
            return self

        def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
            assert (Bucket, ContentType) == ("canary", "text/plain")
            state.objects[Key] = Body

        def delete_object(self, *, Bucket: str, Key: str) -> None:
            state.objects.pop(Key, None)

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            data = state.objects.get(Key)
            if data is None:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            return {"Body": io.BytesIO(b"other bytes" if state.corrupt else data)}

        def presign_get(self, key: str, **_k: Any) -> str:
            return f"http://127.0.0.1:{files.server_address[1]}/{key}?X-Amz-Signature=secret"

    monkeypatch.setattr(todo_mod, "S3", FakeS3)
    monkeypatch.setattr(todo_mod, "_get_redis", lambda _url: state.redis)
    monkeypatch.setattr(
        todo_mod, "track_event", lambda name, props=None: state.events.append((name, props))
    )

    # Prefect is stood in for: the run that the App asks for happens at once, and does what
    # the flow does to the database (`reminders.mark_delivered`).
    def schedule(todo_id: int, at: Any, _service: str) -> None:
        state.scheduled.append(todo_id)
        assert reminders.mark_delivered(todo_id, at, os.environ["DATABASE_URL"])

    monkeypatch.setattr(todo_mod, "_schedule_reminder", schedule)
    monkeypatch.setattr(todo_mod.SUMMARY_RATE_LIMIT, "acquire", lambda cost=1: (True, 0.0))
    monkeypatch.setenv("PREFECT_API_URL", "http://prefect:4200/api")
    for name in S3_ENV:
        monkeypatch.setenv(name, "http://s3:9000")
    passing = {"status": "pass", "latency_ms": 1.0, "detail": "ok"}
    for check in ("_check_postgres", "_check_redis", "_check_s3"):
        monkeypatch.setattr(todo_mod, check, lambda _arg: passing)
    try:
        yield state
    finally:
        files.shutdown()
        files.server_close()


@contextlib.contextmanager
def _served(app: Any, seen: list[tuple[str, str, str]]) -> Iterator[str]:
    """The App on a real port, as `journey.py` meets it. `seen` gets each request."""

    async def recorder(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            parent = dict(scope["headers"]).get(b"traceparent", b"").decode()
            seen.append((scope["method"], scope["path"], parent))
        await app(scope, receive, send)

    config = uvicorn.Config(recorder, host="127.0.0.1", port=0, log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the App did not start"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)  # each request is done, so each of its spans has ended


def _run(capsys, url: str, *flags: str) -> tuple[int, dict[str, Any]]:
    code = journey.main([url, *flags])
    (line,) = capsys.readouterr().out.splitlines()
    return code, json.loads(line)


def test_the_journey_passes_and_the_server_spans_carry_its_trace_id(
    stack, monkeypatch, capsys
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, "get_tracer_provider", lambda: provider)
    seen: list[tuple[str, str, str]] = []

    with _served(stack.app, seen) as url:
        code, report = _run(capsys, url)

    assert code == 0 and report["ok"] is True, report
    assert list(report) == ["trace_id", "started_at", "finished_at", "ok", "steps"]
    assert [step["name"] for step in report["steps"]] == FULL_JOURNEY
    assert stack.objects == {} and stack.todos.rows == [] and stack.redis.values == {}
    assert len(stack.scheduled) == 1
    trace_id = report["trace_id"]
    parents = [parent for _, _, parent in seen] + stack.downloads
    assert len(stack.downloads) == 2  # the signed URL, before and after the delete
    for parent in parents:
        version, got, span_id, flags = parent.split("-")
        assert (version, got, len(span_id), flags) == ("00", trace_id, 16, "01"), parent
    servers = [s for s in exporter.get_finished_spans() if s.kind is otel_trace.SpanKind.SERVER]
    assert {format(s.context.trace_id, "032x") for s in servers} == {trace_id}
    # Each request but the health route (no telemetry for probes) has its server span.
    assert len(servers) == len([path for _, path, _ in seen if path != "/api/health"])
    routes = {(s.attributes["http.request.method"], s.attributes["http.route"]) for s in servers}
    assert ("PUT", "/api/attachments/{name}") in routes
    assert ("DELETE", "/api/attachments") in routes
    assert ("GET", "/api/attachments/download") in routes


def test_a_wrong_download_fails_the_run_and_the_cleanup_still_runs(stack, capsys) -> None:
    stack.corrupt = True
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    failed = {step["name"] for step in report["steps"] if not step["ok"]}
    assert (code, report["ok"], failed) == (1, False, {"presign", "download"}), report
    assert stack.objects == {} and stack.todos.rows == []


def test_without_the_signed_url_a_wrong_byte_through_the_app_still_fails(stack, capsys) -> None:
    stack.corrupt = True
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url, "--no-presigned-fetch")

    failed = {step["name"] for step in report["steps"] if not step["ok"]}
    assert (code, failed, stack.downloads) == (1, {"download"}, []), report


def test_the_gate_headers_reach_the_app_and_never_the_object_store(
    stack, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("JOURNEY_HEADERS", '{"X-Gate": "open-sesame"}')
    at_app: list[str] = []

    async def gated(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            at_app.append(dict(scope["headers"]).get(b"x-gate", b"").decode())
        await stack.app(scope, receive, send)

    with _served(gated, []) as url:
        code, report = _run(capsys, url)

    assert code == 0, report
    assert at_app and set(at_app) == {"open-sesame"}
    assert stack.gate_at_store == [None, None]
    assert "open-sesame" not in json.dumps(report)


def test_a_malformed_gate_header_value_is_refused_without_showing_it(monkeypatch) -> None:
    monkeypatch.setenv("JOURNEY_HEADERS", "open-sesame")
    with pytest.raises(ValueError, match="JOURNEY_HEADERS") as refused:
        journey.main(["http://127.0.0.1:9", "--read-only"])
    assert "open-sesame" not in str(refused.value)


@pytest.mark.parametrize(
    "headers",
    [{"X-Gate": "open-sesame\n"}, {"X-Gate": "open-sesame\r\nX: y"}, {"Cookie": "open-sesame"}],
)
def test_a_header_that_cannot_be_sent_is_refused_without_showing_it(
    monkeypatch, capsys, headers
) -> None:
    monkeypatch.setenv("JOURNEY_HEADERS", json.dumps(headers))
    with pytest.raises(ValueError, match="JOURNEY_HEADERS") as refused:
        journey.main(["http://127.0.0.1:9", "--read-only"])
    assert "open-sesame" not in str(refused.value) + capsys.readouterr().out


def test_the_download_route_answers_with_a_file_that_the_browser_saves(stack) -> None:
    client = TestClient(stack.app)
    text = {"Content-Type": "text/plain; charset=utf-8"}
    key = client.put("/api/attachments/a.txt", content=b"one", headers=text).json()["key"]
    got = client.get("/api/attachments/download", params={"key": key})
    assert (got.status_code, got.content) == (200, b"one")
    assert got.headers["content-disposition"] == f'attachment; filename="{key.split("/")[-1]}"'
    assert got.headers["x-content-type-options"] == "nosniff"


def test_the_download_route_reaches_uploads_only(stack) -> None:
    client = TestClient(stack.app)
    assert client.get("/api/attachments/download", params={"key": "other.txt"}).status_code == 400
    missing = client.get("/api/attachments/download", params={"key": "uploads/none.txt"})
    assert missing.status_code == 404


def test_without_s3_the_file_steps_fail_and_the_todo_is_still_deleted(
    stack, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("S3_BUCKET")
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    steps = {step["name"]: step for step in report["steps"]}
    assert code == 1 and "HTTP 503" in steps["upload"]["detail"], report
    assert {name for name, step in steps.items() if not step["ok"]} == {
        "upload",
        "attach",
        "presign",
        "download",
        "delete_file",
        "file_gone",
    }, report
    assert stack.todos.rows == []


def test_read_only_sends_gets_only(stack, capsys) -> None:
    seen: list[tuple[str, str, str]] = []
    with _served(stack.app, seen) as url:
        code, report = _run(capsys, url, "--read-only")

    assert code == 0, report
    assert [step["name"] for step in report["steps"]] == ["health", "list"]
    assert [(method, path) for method, path, _ in seen] == [
        ("GET", "/api/health"),
        ("GET", "/api/todos"),
    ]


def test_an_app_that_does_not_answer_gives_one_line_and_exit_1(capsys) -> None:
    code, report = _run(capsys, "http://127.0.0.1:9", "--read-only")

    assert (code, report["ok"]) == (1, False)
    assert all("URLError" in step["detail"] for step in report["steps"]), report


def test_upload_and_delete_stay_inside_the_uploads_prefix(stack, monkeypatch) -> None:
    client = TestClient(stack.app)
    text = {"Content-Type": "text/plain; charset=utf-8"}

    def put(name: str, body: bytes = b"x", headers: dict[str, str] = text) -> Any:
        return client.put(f"/api/attachments/{name}", content=body, headers=headers)

    first, second = put("a.txt", b"one"), put("a.txt", b"x" * 65536)
    assert (first.status_code, second.status_code) == (201, 201)
    key = first.json()["key"]
    assert key.startswith("uploads/") and key.endswith("-a.txt") and key != second.json()["key"]
    assert stack.objects[f"canary/{key}"] == b"one"

    assert put("a.txt", b"x" * 65537).status_code == 413
    assert put("a.txt", headers={"Content-Type": "application/json"}).status_code == 415
    assert put("a.txt", headers={}).status_code == 415
    for name in ("a%20b.txt", "x" * 129):
        assert put(name).status_code == 400, name
    assert len(stack.objects) == 2

    stack.objects["canary/probe.txt"] = b"not an upload"
    for outside in ("probe.txt", "uploads/../probe.txt", "/uploads/x", "canary/uploads/x", ""):
        refused = client.delete("/api/attachments", params={"key": outside})
        assert refused.status_code == 400, outside
    assert len(stack.objects) == 3
    assert client.delete("/api/attachments", params={"key": key}).status_code == 200
    assert f"canary/{key}" not in stack.objects

    monkeypatch.delenv("S3_BUCKET")
    assert put("a.txt").json()["detail"] == "s3_unconfigured"
    gone = client.delete("/api/attachments", params={"key": key})
    assert gone.status_code == 503 and gone.json()["detail"] == "s3_unconfigured"


def test_a_reminder_that_nothing_delivers_fails_the_run(stack, monkeypatch, capsys) -> None:
    monkeypatch.setattr(stack.module, "_schedule_reminder", lambda *_a: None)
    monkeypatch.setattr(journey, "REMINDER_TIMEOUT_SECONDS", 0.0)
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    failed = [step for step in report["steps"] if not step["ok"]]
    assert code == 1 and [step["name"] for step in failed] == ["reminder"], report
    assert "is reminders.py running?" in failed[0]["detail"]


def test_without_prefect_the_reminder_steps_fail_and_nothing_waits(
    stack, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("PREFECT_API_URL")
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    steps = {step["name"]: step for step in report["steps"]}
    failed = {name for name, step in steps.items() if not step["ok"]}
    assert code == 1 and failed == {"remind", "reminder"}, report
    assert "prefect_unconfigured" in steps["remind"]["detail"]
    assert stack.todos.rows == []


def test_each_component_of_the_testkit_has_a_step_of_the_journey() -> None:
    """A new stand-in of the testkit needs a step here, or this fails."""
    testkit = Path(journey.__file__).parents[2] / "src/infra2_sdk/data/testkit.yaml"
    services = set(yaml.safe_load(testkit.read_text(encoding="utf-8"))["services"])
    observers = {"otlp", "otlp-signals", "openpanel"}  # they watch every step
    assert set(journey.COMPONENT_STEPS) == services - observers
    names = set(FULL_JOURNEY) | {"seed", "summary"}
    for component, steps in journey.COMPONENT_STEPS.items():
        assert steps and set(steps) <= names, component


def test_the_journey_takes_every_action_of_a_user(stack, monkeypatch, capsys) -> None:
    """Each row of `OPERATIONS` runs, and records its event with the trace of the journey."""
    provider = TracerProvider()
    monkeypatch.setattr(otel_trace, "get_tracer_provider", lambda: provider)
    seen: list[tuple[str, str, str]] = []
    monkeypatch.setenv("LLM_API_KEY", "k")

    async def report(**_kwargs: Any) -> Any:
        return stack.module.TodoSummaryResponse(
            status="pass",
            summary=stack.module.TodoSummaryOutput(
                headline="ok", open_count=0, completed_count=0, focus="ok"
            ),
            todo_count=1,
            model="m",
            decoding_version="v",
            prompt_sha256="p",
            detail="ok",
        )

    monkeypatch.setattr(stack.module, "summarize_recent_todos", report)
    with _served(stack.app, seen) as url:
        code, journey_report = _run(capsys, url, "--summary")

    assert code == 0, journey_report
    names = {name for name, _ in stack.events}
    assert names == set(OPERATIONS.values()) == EVERY_OPERATION - {REMINDER_DELIVERED}
    assert {props["trace_id"] for _, props in stack.events} == {journey_report["trace_id"]}


def test_the_demo_is_made_once_and_its_report_is_the_same_on_a_later_day(stack, capsys) -> None:
    with _served(stack.app, []) as url:
        first_code, first = _run(capsys, url, "--seed")
        second_code, second = _run(capsys, url, "--seed")

    assert first_code == second_code == 0, (first, second)
    assert [step["name"] for step in first["steps"]] == ["health", "seed"]
    assert first["steps"][1]["detail"] == f"{len(TASKS)} demo task(s) made"
    assert second["steps"][1]["detail"].startswith(f"{len(TASKS)} demo task(s), as of ")
    assert len(stack.todos.rows) == len(TASKS)


@pytest.mark.parametrize(
    ("status", "outcome"), [(200, "ok"), (202, "ok"), (404, "rejected"), (502, "failed")]
)
def test_an_action_of_a_user_is_ok_rejected_or_failed(status, outcome) -> None:
    assert load_todo_module("todo_app_outcome")._operation_outcome(status) == outcome


def test_a_wrong_request_is_rejected_and_sends_no_product_event(stack, caplog) -> None:
    client = TestClient(stack.app)
    with caplog.at_level("INFO"):
        assert client.put("/api/session", json={}).status_code == 400
        assert client.put("/api/session", json={"view": "all"}).status_code == 404

    assert caplog.text.count("todo operation canary_session_changed outcome=rejected") == 2
    assert stack.events == []


def test_each_route_that_does_something_has_a_name_in_the_table(stack) -> None:
    """A new route is added to `OPERATIONS`, or this fails: its metric, log line and event."""
    # To read the list, the status, the login and the health is no action of a user.
    reads = {"/api/todos", "/api/canary/status", "/api/auth/me", "/api/health"}
    routes = {
        (method, route.path)
        for route in stack.app.routes
        if getattr(route, "path", "").startswith("/api/")
        for method in getattr(route, "methods", ()) or ()
        if method != "HEAD" and not (method == "GET" and route.path in reads)
    }
    assert routes == set(OPERATIONS)


def test_a_report_that_no_model_made_sends_no_product_event(stack, monkeypatch) -> None:
    client = TestClient(stack.app)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    answer = client.post("/api/todos/summary", json={})

    assert answer.status_code == 200 and answer.json()["status"] == "unconfigured"
    assert stack.events == []


def test_a_stream_that_breaks_after_its_first_words_sends_no_product_event(
    stack, monkeypatch
) -> None:
    async def breaks(*_a: Any, **_k: Any) -> Any:
        yield "Last week"
        raise RuntimeError("the model went away")

    async def whole(*_a: Any, **_k: Any) -> Any:
        yield "Last week"

    prepared = (1, "prompt", "sha", "model", None, None)
    monkeypatch.setattr(stack.module, "_prepare_todo_summary", lambda **_k: prepared)
    client = TestClient(stack.app)

    monkeypatch.setattr(stack.module, "stream_text", breaks)
    broken = client.post("/api/todos/summary", json={"stream": True})
    assert broken.status_code == 200 and "event: error" in broken.text
    assert stack.events == []

    monkeypatch.setattr(stack.module, "stream_text", whole)
    assert "event: done" in client.post("/api/todos/summary", json={"stream": True}).text
    assert [name for name, _ in stack.events] == ["canary_report_generated"]


def test_a_date_that_cannot_be_read_back_is_refused(stack) -> None:
    client = TestClient(stack.app)
    far = {"title": "t", "due_at": "0999-01-01T12:00:00Z"}

    assert client.post("/api/todos", json=far).status_code == 400
    assert stack.todos.rows == []


def test_completing_a_done_task_again_keeps_its_day(stack) -> None:
    client = TestClient(stack.app)
    done = {"title": "t", "completed": True, "completed_at": "2026-01-01T09:00:00Z"}
    todo_id = client.post("/api/todos", json=done).json()["id"]

    again = client.patch(f"/api/todos/{todo_id}", json={"completed": True}).json()
    assert again["completed_at"] == "2026-01-01T09:00:00Z"
    opened = client.patch(f"/api/todos/{todo_id}", json={"completed": False}).json()
    assert opened["completed_at"] is None
    assert client.patch(f"/api/todos/{todo_id}", json={"completed": True}).json()["completed_at"]
