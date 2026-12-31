"""`journey.py` against the served App.

PostgreSQL and Redis are the fakes of `conftest.py`; S3 is a dictionary with a GET server for its
presigned URLs.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import journey
import pytest
import reminders
import uvicorn
from conftest import load_todo_module, signed_in, wire_fake_redis, wire_fake_todo_pg
from demo_data import TASKS
from fastapi.routing import iter_route_contexts
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from operations import EVERY_OPERATION, OPERATIONS, REMINDER_DELIVERED
from starlette.testclient import TestClient

from infra2_sdk.storage import S3NotFoundError

S3_ENV = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY")
FULL_JOURNEY = [
    "health",
    "session_start",
    "session_view",
    "create",
    "list",
    "rename",
    "mine",
    "not_mine",
    "move",
    "update",
    "remind",
    "avatar_upload",
    "avatar_download",
    "avatar_link",
    "avatar_delete",
    "reminder",
    "api_key_auth",
    "delete_todo",
    "avatar_gone",
    "todo_gone",
    "session_end",
    "change_password",
    "sign_out_everywhere",
    "sign_in_limit",
    "bearer_auth",
    "oauth_login",
    "logout",
    "account_delete",
]
FULL_JOURNEY[1:1] = ["register", "login", "verify_email", "reset_password"]


@contextlib.contextmanager
def _mail_standin() -> Iterator[tuple[int, str]]:
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "infra2_sdk.testkit",
            "serve",
            "mail",
            "--port",
            "0",
            "--http-port",
            "0",
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            match = re.search(r"port (\d+) http_port (\d+)", proc.stdout.readline())
            assert match is not None
            yield int(match.group(1)), f"http://127.0.0.1:{match.group(2)}"
        finally:
            proc.kill()
            proc.wait(timeout=5)


@contextlib.contextmanager
def _oauth_standin() -> Iterator[str]:
    with subprocess.Popen(
        [sys.executable, "-m", "infra2_sdk.testkit", "serve", "oauth", "--port", "0"],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            match = re.search(r"port (\d+)", proc.stdout.readline())
            assert match is not None
            yield f"http://127.0.0.1:{match.group(1)}"
        finally:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture
def stack(monkeypatch, request) -> Iterator[SimpleNamespace]:
    with _oauth_standin() as oauth_url, _mail_standin() as (smtp_port, mail_url):
        monkeypatch.setenv("APP_PUBLIC_URL", "http://127.0.0.1:8000")
        monkeypatch.setenv("AUTH_TOKEN_SECRET", "testkit-canary-oauth-token-secret-32chars")
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "canary-google-client")
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "canary-google-secret")
        monkeypatch.setenv("OAUTH_ENDPOINT", oauth_url)
        monkeypatch.setenv(
            "NOTIFY_URLS",
            f"mail=mailto://127.0.0.1:{smtp_port}?from=noreply@example.com&to=sink@example.com",
        )
        monkeypatch.setenv("TESTKIT_MAIL_URL", mail_url)
        for name in getattr(request, "param", ()):  # what a platform does not set
            monkeypatch.delenv(name, raising=False)
        todo_mod = load_todo_module("todo_app_journey")
        state = SimpleNamespace(
            module=todo_mod,
            app=todo_mod.fastapi_app,
            todos=wire_fake_todo_pg(monkeypatch),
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

            def delete_object(self, *, Bucket: str, Key: str) -> None:
                state.objects.pop(Key, None)

            async def aput_bytes(
                self, key: str, data: bytes, *, content_type: str = "application/octet-stream"
            ) -> None:
                assert content_type == "image/png"
                state.objects[key] = data

            async def aget_bytes(self, key: str) -> bytes:
                data = state.objects.get(key)
                if data is None:
                    raise S3NotFoundError(key)
                return b"other bytes" if state.corrupt else data

            def presign_get(self, key: str, **_k: Any) -> str:
                return f"http://127.0.0.1:{files.server_address[1]}/{key}?X-Amz-Signature=secret"

        monkeypatch.setattr(todo_mod, "S3", FakeS3)
        state.redis = wire_fake_redis(monkeypatch, todo_mod)
        monkeypatch.setattr(reminders, "Redis", lambda **_k: state.redis)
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
        url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        previous_public_url = os.environ.get("APP_PUBLIC_URL")
        os.environ["APP_PUBLIC_URL"] = url
        try:
            yield url
        finally:
            if previous_public_url is None:
                os.environ.pop("APP_PUBLIC_URL", None)
            else:
                os.environ["APP_PUBLIC_URL"] = previous_public_url
    finally:
        server.should_exit = True
        thread.join(10)  # each request is done, so each of its spans has ended


def _accounts(stack: SimpleNamespace) -> int:
    return stack.todos.db.execute(
        "SELECT count(*) FROM users WHERE hashed_password != '!oauth'"
    ).fetchone()[0]


def _oauth_accounts(stack: SimpleNamespace) -> int:
    return stack.todos.db.execute("SELECT count(*) FROM oauth_accounts").fetchone()[0]


def _signed_in_client(stack: SimpleNamespace) -> TestClient:
    signed_in(stack.module, stack.todos)
    return TestClient(stack.app)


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
    # With a stand-in provider no step is left unchecked, and the report would say so.
    assert [step for step in report["steps"] if "not_checked" in step] == []
    assert _oauth_accounts(stack) == 1  # the whole round trip ran
    assert stack.objects == {} and stack.todos.rows == [] and _accounts(stack) == 0
    assert stack.redis.keys("*probe:session:*") == []  # the view session ended
    # Each sign-in session was signed out, or went with its account.
    assert stack.redis.keys("*auth:session:*") == []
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
    assert ("POST", "/api/users/login") in routes
    assert ("PUT", "/api/users/me/avatar") in routes
    assert ("GET", "/api/users/{user_id}/avatar") in routes


def test_a_wrong_download_fails_the_run_and_the_cleanup_still_runs(stack, capsys) -> None:
    stack.corrupt = True
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    failed = {step["name"] for step in report["steps"] if not step["ok"]}
    wrong = {"avatar_download", "avatar_link"}
    assert (code, report["ok"], failed) == (1, False, wrong), report
    assert stack.objects == {} and stack.todos.rows == []


def test_an_account_that_cannot_be_deleted_does_not_keep_the_other(stack, capsys) -> None:
    refused: list[bool] = []

    async def first_delete_fails(scope: Any, receive: Any, send: Any) -> None:
        wanted = (scope.get("method"), scope.get("path")) == ("DELETE", "/api/users/me")
        if wanted and not refused:
            refused.append(True)
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await stack.app(scope, receive, send)

    with _served(first_delete_fails, []) as url:
        code, report = _run(capsys, url)

    failed = {step["name"] for step in report["steps"] if not step["ok"]}
    assert (code, failed, _accounts(stack)) == (1, {"account_delete"}, 1), report


def test_without_the_signed_url_a_wrong_byte_through_the_app_still_fails(stack, capsys) -> None:
    stack.corrupt = True
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url, "--no-presigned-fetch")

    failed = {step["name"] for step in report["steps"] if not step["ok"]}
    assert (code, failed, stack.downloads) == (1, {"avatar_download"}, []), report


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


@pytest.mark.parametrize("stack", [("GOOGLE_OAUTH_CLIENT_ID",)], indirect=True)
def test_google_sign_in_that_is_not_configured_fails(stack, capsys) -> None:
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    assert code == 1 and report["ok"] is False, report
    steps = {step["name"]: step for step in report["steps"]}
    oauth = steps["oauth_login"]
    assert oauth["ok"] is False
    assert "404" in oauth["detail"] and "GOOGLE_OAUTH_CLIENT_ID" in oauth["detail"]


@pytest.mark.parametrize("stack", [("OAUTH_ENDPOINT",)], indirect=True)
def test_with_the_real_google_only_the_authorize_url_is_checked(stack, capsys) -> None:
    seen: list[tuple[str, str, str]] = []
    with _served(stack.app, seen) as url:
        code, report = _run(capsys, url)

    assert code == 0, report
    oauth = next(step for step in report["steps"] if step["name"] == "oauth_login")
    assert oauth["ok"] is True and "accounts.google.com" in oauth["cannot_tell"]
    assert oauth["detail"].startswith("the App returns an authorize URL; CANNOT TELL: ")
    assert not any(path.endswith("/callback") for _, path, _ in seen)
    assert _oauth_accounts(stack) == 0


@pytest.mark.parametrize("stack", [("TESTKIT_MAIL_URL",)], indirect=True)
def test_account_mails_without_mail_reader_cannot_tell(stack, capsys) -> None:
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    assert code == 0, report
    steps = {step["name"]: step for step in report["steps"]}
    for name in ("verify_email", "reset_password"):
        assert steps[name]["ok"] is True
        assert "TESTKIT_MAIL_URL" in steps[name]["cannot_tell"]
        assert steps[name]["detail"].startswith("requested account mail; CANNOT TELL: ")


@pytest.mark.parametrize(
    ("status", "body", "ok"), [(502, b"bad gateway", False), (200, b"{}", False)]
)
def test_an_authorize_route_that_gives_no_url_fails(stack, capsys, status, body, ok) -> None:
    async def broken(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"].endswith("/authorize"):
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": body})
            return
        await stack.app(scope, receive, send)

    with _served(broken, []) as url:
        code, report = _run(capsys, url)

    failed = [step["name"] for step in report["steps"] if not step["ok"]]
    assert (code, report["ok"] is ok, failed) == (1, True, ["oauth_login"]), report


def test_journey_address_gives_the_form_of_each_account(stack, monkeypatch, capsys) -> None:
    monkeypatch.setenv("JOURNEY_ADDRESS", "delivered+{name}@resend.dev")
    bodies: list[bytes] = []

    async def reading(scope: Any, receive: Any, send: Any) -> None:
        async def tee() -> Any:
            message = await receive()
            bodies.append(message.get("body", b""))
            return message

        await stack.app(scope, tee, send)

    with _served(reading, []) as url:
        code, report = _run(capsys, url)

    assert code == 0, report
    sent = set()
    for body in filter(None, bodies):
        if body.startswith(b"{"):
            sent.add(json.loads(body).get("email"))
        else:
            sent.update(urllib.parse.parse_qs(body.decode("utf-8", "replace")).get("username", []))
    trace_id = report["trace_id"]
    names = (f"journey-{trace_id}", f"journey-other-{trace_id}", f"journey-limit-{trace_id}")
    assert sent - {None} == {f"delivered+{name}@resend.dev" for name in names}


@pytest.mark.parametrize(
    "form",
    ["demo@example.com", "{name}", "a@{name}.test", "{name}{name}@example.com", "{name}@a@b"],
)
def test_an_address_form_without_one_name_is_refused(monkeypatch, form) -> None:
    monkeypatch.setenv("JOURNEY_ADDRESS", form)
    with pytest.raises(ValueError, match="JOURNEY_ADDRESS"):
        journey.main(["http://127.0.0.1:9", "--read-only"])


def test_without_s3_the_file_steps_fail_and_the_todo_is_still_deleted(
    stack, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("S3_BUCKET")
    with _served(stack.app, []) as url:
        code, report = _run(capsys, url)

    steps = {step["name"]: step for step in report["steps"]}
    assert code == 1 and "HTTP 503" in steps["avatar_upload"]["detail"], report
    assert {name for name, step in steps.items() if not step["ok"]} == {
        "avatar_upload",
        "avatar_download",
        "avatar_link",
        "avatar_delete",
        "avatar_gone",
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


def test_the_demo_is_made_once_and_its_report_is_the_same_on_a_later_day(
    stack, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("JOURNEY_EMAIL", "demo@example.com")
    monkeypatch.setenv("JOURNEY_PASSWORD", "a demo password")
    with _served(stack.app, []) as url:
        first_code, first = _run(capsys, url, "--seed")
        second_code, second = _run(capsys, url, "--seed")

    assert first_code == second_code == 0, (first, second)
    assert [step["name"] for step in first["steps"]] == ["health", "login", "seed"]
    assert first["steps"][2]["detail"] == f"{len(TASKS)} demo task(s) made"
    assert second["steps"][2]["detail"].startswith(f"{len(TASKS)} demo task(s), as of ")
    assert _accounts(stack) == 1  # the kept account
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
    # To read a list, a picture, an account, the status and the health is no action of a user.
    reads = {
        "/api/todos",
        "/api/todos/mine",
        "/api/key/todos/{todo_id}",
        "/api/canary/status",
        "/api/canary/scheduled",
        "/api/auth/me",
        "/api/health",
        "/api/users/me",
        "/api/users/api-keys",
        "/api/users/oauth/google/authorize",
        "/api/users/me/avatar",
        "/api/users/{user_id}/avatar",
    }
    routes = {
        (method, route.path)
        for route in iter_route_contexts(stack.app.routes)  # also a route left out of the schema
        if route.path.startswith("/api/")
        for method in route.methods - {"HEAD"}
        if not (method == "GET" and route.path in reads)
    }
    assert routes == set(OPERATIONS)


def test_a_report_that_no_model_made_sends_no_product_event(stack, monkeypatch) -> None:
    client = _signed_in_client(stack)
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
    client = _signed_in_client(stack)

    monkeypatch.setattr(stack.module, "stream_text", breaks)
    broken = client.post("/api/todos/summary", json={"stream": True})
    assert broken.status_code == 200 and "event: error" in broken.text
    assert stack.events == []

    monkeypatch.setattr(stack.module, "stream_text", whole)
    assert "event: done" in client.post("/api/todos/summary", json={"stream": True}).text
    assert [name for name, _ in stack.events] == ["canary_report_generated"]


def test_a_date_that_cannot_be_read_back_is_refused(stack) -> None:
    client = _signed_in_client(stack)
    far = {"title": "t", "due_at": "0999-01-01T12:00:00Z"}

    assert client.post("/api/todos", json=far).status_code == 400
    assert stack.todos.rows == []


def test_completing_a_done_task_again_keeps_its_day(stack) -> None:
    client = _signed_in_client(stack)
    done = {"title": "t", "completed": True, "completed_at": "2026-01-01T09:00:00Z"}
    todo_id = client.post("/api/todos", json=done).json()["id"]

    again = client.patch(f"/api/todos/{todo_id}", json={"completed": True}).json()
    assert again["completed_at"] == "2026-01-01T09:00:00Z"
    opened = client.patch(f"/api/todos/{todo_id}", json={"completed": False}).json()
    assert opened["completed_at"] is None
    assert client.patch(f"/api/todos/{todo_id}", json={"completed": True}).json()["completed_at"]


def test_oauth_404_is_cannot_tell_without_oauth_endpoint_and_fails_with_it(
    monkeypatch,
) -> None:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/health":
                body = b'{"status":"healthy"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        monkeypatch.delenv("TESTKIT_OAUTH_URL", raising=False)
        monkeypatch.delenv("OAUTH_ENDPOINT", raising=False)
        monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("TESTKIT_MAIL_URL", raising=False)
        report = journey.run(url, skip_steps=["register", "login"])
        oauth_step = next(s for s in report["steps"] if s["name"] == "oauth_login")
        assert oauth_step["ok"] is True and oauth_step.get("cannot_tell")

        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "real-client-id")
        report_client = journey.run(url, skip_steps=["register", "login"])
        oauth_step_client = next(s for s in report_client["steps"] if s["name"] == "oauth_login")
        assert oauth_step_client["ok"] is False

        monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.setenv("TESTKIT_OAUTH_URL", "http://oauth:8085")
        report_with = journey.run(url, skip_steps=["register", "login"])
        oauth_step_with = next(s for s in report_with["steps"] if s["name"] == "oauth_login")
        assert oauth_step_with["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
