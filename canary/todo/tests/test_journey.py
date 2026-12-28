"""`journey.py` against the served App, and the upload routes that it uses.

PostgreSQL is the fake of `conftest.py`; S3 is a dictionary with a GET server for its
presigned URLs.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import journey
import pytest
import uvicorn
from conftest import load_todo_module, wire_fake_todo_pg
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import TestClient

S3_ENV = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY")
FULL_JOURNEY = [
    "health",
    "create",
    "list",
    "update",
    "upload",
    "presign",
    "download",
    "delete_file",
    "delete_todo",
    "file_gone",
    "todo_gone",
]


@pytest.fixture
def stack(monkeypatch) -> Iterator[SimpleNamespace]:
    todo_mod = load_todo_module("todo_app_journey")
    state = SimpleNamespace(
        app=todo_mod.fastapi_app,
        todos=wire_fake_todo_pg(monkeypatch),
        objects={},
        downloads=[],  # the traceparent of each GET of a presigned URL
        corrupt=False,
    )

    class Files(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            state.downloads.append(self.headers.get("traceparent"))
            data = state.objects.get(self.path.split("?")[0].lstrip("/"))
            body = b"" if data is None else (b"other bytes" if state.corrupt else data)
            self.send_response(404 if data is None else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    files = ThreadingHTTPServer(("127.0.0.1", 0), Files)
    threading.Thread(target=files.serve_forever, daemon=True).start()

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

        def presign_get(self, key: str, **_k: Any) -> str:
            return f"http://127.0.0.1:{files.server_address[1]}/{key}?X-Amz-Signature=secret"

    monkeypatch.setattr(todo_mod, "S3", FakeS3)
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
    assert stack.objects == {} and stack.todos.rows == []
    trace_id = report["trace_id"]
    parents = [parent for _, _, parent in seen] + stack.downloads
    assert len(stack.downloads) == 2  # the download, and the check that the file is gone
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


def test_a_wrong_download_fails_the_run_and_the_cleanup_still_runs(stack, capsys) -> None:
    stack.corrupt = True
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    failed = {step["name"] for step in report["steps"] if not step["ok"]}
    assert (code, report["ok"], failed) == (1, False, {"download"}), report
    assert stack.objects == {} and stack.todos.rows == []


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
