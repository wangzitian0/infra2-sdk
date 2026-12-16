"""Lean end-to-end unit and contract tests for Canary Todo."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any

import canary_schema
import httpx
import pytest
import worker
from canary_settings import CanarySettings
from conftest import SERVICE_KEY, TODO_DIR, load_todo_module, wire_fake_todo_pg
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import TestClient

from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.delivery import RuntimeHooksManifest
from infra2_sdk.http import create_http_client
from infra2_sdk.service import ProbeResult


def test_canary_endpoints_probes_and_status_cache(monkeypatch) -> None:
    todo_mod = load_todo_module("todo_app_unit")
    store = wire_fake_todo_pg(monkeypatch)
    client = TestClient(todo_mod.fastapi_app)

    # Probes return HTTP 200 when gating dependencies pass, with first 128 bytes holding verdict.
    monkeypatch.setattr(
        todo_mod,
        "_check_postgres",
        lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod, "_check_redis", lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"}
    )
    monkeypatch.setattr(
        todo_mod, "_check_s3", lambda _c: {"status": "pass", "latency_ms": 1.0, "detail": "ok"}
    )
    seen_urls: list[str] = []
    tracked_events: list[tuple[str, dict[str, Any]]] = []

    def _fake_async_client(**_k: Any) -> httpx.AsyncClient:
        def _handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return httpx.Response(200)

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(todo_mod, "create_async_http_client", _fake_async_client)
    monkeypatch.setattr(
        todo_mod,
        "track_event",
        lambda name, properties=None, **_k: (
            tracked_events.append((name, dict(properties or {}))) or True
        ),
    )
    monkeypatch.setenv("AUTHENTIK_ENDPOINT", "https://auth.zitian.party/-/health/ready/")
    monkeypatch.setenv("OPENPANEL_API_URL", "https://openpanel.zitian.party/api")
    monkeypatch.setenv("OPENPANEL_HEALTH_URL", "http://platform-openpanel-api:3000/healthcheck")
    monkeypatch.setenv("OPENPANEL_CLIENT_ID", "cid-1")
    monkeypatch.setenv("OPENPANEL_SCRIPT_URL", "https://openpanel.zitian.party/op1.js")
    monkeypatch.setenv("NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.zitian.party")
    monkeypatch.setenv("NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT", "staging")
    monkeypatch.setenv("NEXT_PUBLIC_GIT_SHA", "abc1234")
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("CONFIGURATION_SHA256", "c" * 64)

    status_resp = client.get("/api/canary/status")
    assert status_resp.status_code == 200
    assert b'"ok":true' in status_resp.content[:128] or b'"ok": true' in status_resp.content[:128]
    body = status_resp.json()
    assert body["ok"] is True
    assert body["service"] == SERVICE_KEY, "the status reports INFRA_SERVICE_ID"
    assert "http://platform-openpanel-api:3000/healthcheck" in seen_urls
    assert "https://openpanel.zitian.party/api" not in seen_urls
    assert "https://auth.zitian.party/-/health/ready/" in seen_urls
    assert body["capabilities"] == {
        "openpanel_configured": True,
        "openpanel_api_url_set": True,
        "openpanel_script_url_set": True,
        "browser_otel_configured": True,
        "browser_deployment_environment": "staging",
        "browser_git_sha": "abc1234",
        "llm_configured": False,
        "s3_public_endpoint_set": False,
        "schema_enum": "canary_todo_capability",
    }

    assert client.get("/livez").status_code == 404
    assert client.get("/readyz").status_code == 404
    assert client.get("/health").status_code == 200
    api_health = client.get("/api/health", headers={"X-Request-ID": "req-99"})
    assert api_health.status_code == 200 and api_health.headers["X-Request-ID"] == "req-99"
    assert api_health.json()["canary"]["ok"] is True
    assert api_health.json()["service"] == SERVICE_KEY, "the health reports INFRA_SERVICE_ID"

    # /api/canary/status fails closed to 503; /health stays 200 liveness with status="degraded".
    todo_mod._STATUS_CACHE = None
    monkeypatch.setattr(
        todo_mod, "_check_redis", lambda _u: {"status": "fail", "latency_ms": 1.0, "detail": "down"}
    )
    assert client.get("/api/canary/status").status_code == 503
    degraded = client.get("/health")
    assert degraded.status_code == 200
    degraded_body = degraded.json()
    assert degraded_body["status"] == "degraded"
    assert degraded_body["checks"]["redis"]["ok"] is False
    assert degraded_body["checks"]["redis"]["detail"] == "failed"

    # Before the migrations: 503 that names the step, and no table made by the app.
    store.table_created = False
    missing = client.get("/api/todos")
    assert missing.status_code == 503 and "alembic" in missing.text
    assert store.table_created is False
    store.table_created = True  # what `alembic upgrade head` did

    # Full CRUD lifecycle on /api/todos + 400 validation + 404.
    assert client.post("/api/todos", json={"title": "   "}).status_code == 400
    created = client.post("/api/todos", json={"title": "verify sdk", "capability": "s3"})
    assert created.status_code == 201 and created.json()["capability"] == "s3"
    tid = created.json()["id"]
    assert len(client.get("/api/todos").json()) == 1
    patched = client.patch(f"/api/todos/{tid}", json={"completed": True})
    assert patched.status_code == 200 and patched.json()["completed"] is True
    assert client.patch("/api/todos/9999", json={"completed": True}).status_code == 404
    deleted = client.delete(f"/api/todos/{tid}")
    assert deleted.status_code == 200 and deleted.json()["deleted_id"] == tid
    assert client.delete(f"/api/todos/{tid}").status_code == 404

    # Auth & escaped UI HTML badge.
    me = client.get(
        "/api/auth/me", headers={"X-authentik-username": "alice", "X-authentik-groups": "ops,dev"}
    )
    assert me.status_code == 200 and me.json() == {
        "authenticated": True,
        "username": "alice",
        "name": None,
        "email": None,
        "groups": ["ops", "dev"],
    }
    ui = client.get("/", headers={"X-authentik-username": "alice", "X-authentik-name": "<Alice>"})
    assert ui.status_code == 200 and "localhost" in ui.text and "&lt;Alice&gt;" in ui.text
    assert "cid-1" in ui.text and "https://openpanel.zitian.party/op1.js" in ui.text
    assert "window.op('setGlobalProperties'" in ui.text
    assert '"globalProperties"' not in ui.text
    assert '"service": "platform-todo"' in ui.text
    assert '"deployment_environment": "staging"' in ui.text
    assert '"source": "frontend"' in ui.text
    assert "https://otel.zitian.party/v1/traces" in ui.text
    assert "browser.page_load" in ui.text
    assert all(name != "canary_probe_completed" for name, _props in tracked_events)
    assert (
        "canary_todo_created",
        {"capability": "s3", "service": "platform-todo"},
    ) in tracked_events

    monkeypatch.delenv("OPENPANEL_CLIENT_ID", raising=False)
    ui_off = client.get("/")
    assert ui_off.status_code == 200 and "window.op('init'" not in ui_off.text


def test_canary_rate_limit_logging_settings_and_schema(monkeypatch) -> None:
    todo_mod = load_todo_module("todo_app_contracts")
    monkeypatch.setattr(todo_mod.SUMMARY_RATE_LIMIT, "acquire", lambda cost=1: (False, 3.0))
    client = TestClient(todo_mod.fastapi_app)
    resp = client.post("/api/todos/summary", json={"limit": 5})
    assert resp.status_code == 429 and resp.headers["Retry-After"] == "3"

    # Logging order: uvicorn.access suppresses probes while httpx logs stay filtered to WARNING+.
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    # Settings manifest & shared_env contract via validate_offline().
    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    assert manifest.validate_offline() == []

    # Schema metadata exposes enum & all 5 columns of todos.
    assert "todos" in canary_schema.METADATA.tables
    assert len(canary_schema.METADATA.tables["todos"].columns) == 5
    cap_col = next(
        c for c in canary_schema.METADATA.tables["todos"].columns if c.name == "capability"
    )
    assert cap_col.type.name == canary_schema.CANARY_CAPABILITY_ENUM_NAME
    assert tuple(cap_col.type.enums) == canary_schema.CANARY_CAPABILITY_LABELS

    # Served routes contract.
    routes = {r.path for r in todo_mod.fastapi_app.routes}
    assert {
        "/",
        "/index.html",
        "/health",
        "/api/health",
        "/api/canary/status",
        "/api/todos",
        "/api/todos/{todo_id}",
        "/api/todos/summary",
        "/api/auth/me",
    } <= routes


def test_canary_worker_and_hooks(monkeypatch, capsys) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test-worker")

    responses = [
        httpx.Response(
            503,
            json={"status": "unhealthy"},
            request=httpx.Request("GET", "http://127.0.0.1:8000/health"),
        ),
        httpx.Response(
            200,
            json={"status": "healthy", "service": "platform-todo"},
            request=httpx.Request("GET", "http://127.0.0.1:8000/health"),
        ),
    ]

    out = worker.run_once(
        health_url="http://127.0.0.1:8000/health",
        client=create_http_client(
            max_attempts=3,
            backoff_base=0.0,
            transport=httpx.MockTransport(lambda _req: responses.pop(0)),
        ),
        tracer=tracer,
    )
    assert out["ok"] is True and out["service"] == "platform-todo"
    spans = exporter.get_finished_spans()
    assert len(spans) == 1 and spans[0].attributes["canary.worker.ok"] is True

    monkeypatch.setattr(
        worker, "run_once", lambda *, health_url: {"ok": True, "health_url": health_url}
    )
    assert worker.main(["--once", "--health-url", "http://127.0.0.1:8000/health"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    hooks = RuntimeHooksManifest.from_file(Path(TODO_DIR) / "runtime-hooks.manifest.json")
    by_id = {c.id: set(c.resolve_cells()) for c in hooks.checks}
    assert hooks.service == "todo/app" and not hooks.required_env
    # The Canary inherits the default checks of the SDK: it writes no smoke of its own.
    assert hooks.inherit == "sdk"
    assert by_id["smoke"] == {"staging.operation", "prod.operation"}
    assert by_id["health"] == {"preview.post", "staging.post", "prod.post", "scheduled_audit"}
    # One manifest for each stage: the pipeline of the repository and the gates after a deploy.
    assert {"local.pre", "ci.pre"} <= by_id["unit"]
    assert {"local.pre", "ci.pre"} <= by_id["env_manifest"]
    assert [c.id for c in hooks.checks if "local.pre" in c.resolve_cells()] == [
        "env_manifest",
        "unit",
    ], "the cheapest check runs first"
    assert "ci.pre" in by_id["stack"] and "local.pre" not in by_id["stack"]
    assert by_id["preview_gate"] == {"preview.post"}
    assert by_id["staging_gate"] == {"staging.post"}
    assert by_id["prod_gate"] == {"prod.post"}
    assert by_id["scheduled_audit"] == {"scheduled_audit"}
    # The deployed gates check SSO on the LLM route; the preview gate also runs on a local
    # stack, which has no SSO.
    argv = {c.id: " ".join(c.argv) for c in hooks.checks}
    assert all("--sso" in argv[g] for g in ("staging_gate", "prod_gate", "scheduled_audit"))
    assert "--sso" not in argv["preview_gate"]
    # The release gates check that the slot serves the release (APP_VERSION_REF).
    assert all(
        '--expected-version "${APP_VERSION_REF:?APP_VERSION_REF is not set}"' in argv[g]
        for g in ("staging_gate", "prod_gate")
    )
    assert "--expected-version" not in argv["preview_gate"] + argv["scheduled_audit"]
    # The gates check the service key that the platform sets in the hook, not a literal.
    gates = [g for g in argv if "gate" in g] + ["scheduled_audit"]
    assert len(gates) == 4
    assert all(
        '--service "${INFRA_SERVICE_ID:?INFRA_SERVICE_ID is not set}"' in argv[g] for g in gates
    )
    import subprocess
    import sys

    cli_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-hooks",
            str(Path(TODO_DIR) / "runtime-hooks.manifest.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode == 0
    shown = json.loads(cli_proc.stdout)
    assert "staging.operation" in shown["checks"]["smoke"]
    assert shown["inherited"] == ["smoke", "health"]


def test_canary_slot_parameterization_and_sse_streaming(monkeypatch) -> None:
    monkeypatch.setenv("INFRA_SERVICE_ID", "todo_v4_14/app")
    monkeypatch.setenv("CANARY_SERVICE_NAME", "platform-todo-slot-a")
    monkeypatch.setenv("CANARY_DOMAIN", "todo-slot-a.zitian.party")
    monkeypatch.setenv("REDIS_KEY_PREFIX", "canary:slot-a:probe:")
    monkeypatch.setenv("S3_KEY_PREFIX", "canary/slot-a/")

    todo_mod = load_todo_module("todo_app_slot_a")
    wire_fake_todo_pg(monkeypatch)
    seen_prefixes: list[str] = []
    monkeypatch.setattr(
        todo_mod.Redis,
        "probe",
        lambda _self, **kw: (
            seen_prefixes.append(str(kw.get("key_prefix"))),
            ProbeResult(name="redis", ok=True, detail="ok", duration_ms=1.0),
        )[1],
    )
    monkeypatch.setattr(
        todo_mod.S3,
        "probe",
        lambda _self, **kw: (
            seen_prefixes.append(str(kw.get("key_prefix"))),
            ProbeResult(name="s3", ok=True, detail="ok", duration_ms=1.0),
        )[1],
    )
    monkeypatch.setattr(
        todo_mod.S3,
        "client",
        lambda _self, **_k: (_ for _ in ()).throw(OSError("offline")),
    )
    monkeypatch.setattr(
        todo_mod,
        "_check_postgres",
        lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod,
        "create_async_http_client",
        lambda **_k: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200))
        ),
    )
    monkeypatch.setenv("REDIS_URL", "redis://:secret@redis:6379/0")
    monkeypatch.setenv("S3_ENDPOINT", "http://s3:9000")
    monkeypatch.setenv("S3_BUCKET", "canary")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("S3_SECRET_KEY", "sk")

    client = TestClient(todo_mod.fastapi_app)
    status_body = client.get("/api/canary/status").json()
    assert status_body["service"] == "todo_v4_14/app"
    assert client.get("/api/health").json()["service"] == "todo_v4_14/app"
    assert status_body["domain"] == "todo-slot-a.zitian.party"
    assert "canary:slot-a:probe:" in seen_prefixes and "canary/slot-a/" in seen_prefixes
    assert "todo-slot-a.zitian.party" in client.get("/").text

    # Streaming fails closed before headers (503 JSON) when LLM_API_KEY is missing.
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    err_stream = client.post("/api/todos/summary", json={"limit": 3, "stream": True})
    assert err_stream.status_code == 503
    assert err_stream.json()["detail"] == "Missing LLM_API_KEY"

    # Real SSE streaming emits meta, delta, and done frames.
    async def _fake_chunks(*_a: Any, **_k: Any):
        for piece in ("open ", "summary"):
            yield piece

    monkeypatch.setenv("LLM_PROVIDER", "zai")
    monkeypatch.setenv("LLM_SMALL_MODEL", "glm-5.3-flash")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(todo_mod, "stream_text", _fake_chunks)
    sse = client.post("/api/todos/summary", json={"limit": 3, "stream": True})
    assert sse.status_code == 200
    assert sse.headers["content-type"].startswith("text/event-stream")
    assert "event: meta" in sse.text and "event: delta" in sse.text and "event: done" in sse.text
    assert "open " in sse.text and "summary" in sse.text


def test_the_postgres_check_fails_without_the_table_and_runs_no_ddl(monkeypatch) -> None:
    todo_mod = load_todo_module("todo_app_no_table")
    statements: list[str] = []

    class _Rows:
        def fetchone(self) -> tuple[None]:
            return (None,)

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def execute(self, sql: str, *_args: object) -> _Rows:
            statements.append(sql)
            return _Rows()

    class _Postgres:
        def __init__(self, **_kwargs: object) -> None:
            return None

        def probe(self, *, write: bool = False, pooled: bool = False) -> ProbeResult:
            assert write is True and pooled is True
            return ProbeResult(name="postgres", ok=True, detail="ok")

        def connection(self, **_kwargs: object) -> _Conn:
            return _Conn()

        def close(self) -> None:
            return None

    monkeypatch.setattr(todo_mod, "Postgres", _Postgres)
    outcome = todo_mod._check_postgres("postgresql://u:p@db:5432/todo")
    assert outcome["status"] == "fail" and "alembic" in outcome["detail"]
    assert statements == ["SELECT to_regclass('public.todos')"]


def test_the_names_of_the_schema_load_no_sqlalchemy() -> None:
    """The app needs only the names; SQLAlchemy costs about 16 MB in a 256 MB container."""
    import subprocess
    import sys

    code = (
        "import sys, canary_schema\n"
        "assert 'sqlalchemy' not in sys.modules\n"
        "assert canary_schema.CANARY_CAPABILITY_ENUM_NAME == 'canary_todo_capability'\n"
        "assert list(canary_schema.METADATA.tables) == ['todos']\n"
        "assert 'sqlalchemy' in sys.modules\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=TODO_DIR, capture_output=True, timeout=60
    )
    assert done.returncode == 0, done.stderr.decode()[-400:]


def test_the_schema_compiles_to_the_postgres_ddl_of_the_platform() -> None:
    """A string server default is a quoted literal: the enum default is 'general'."""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    ddl = " ".join(
        str(CreateTable(canary_schema.TODOS).compile(dialect=postgresql.dialect())).split()
    )
    assert "capability canary_todo_capability DEFAULT 'general' NOT NULL" in ddl
    assert "completed BOOLEAN DEFAULT false NOT NULL" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl


def test_the_migrations_refuse_a_database_url_that_is_not_postgres() -> None:
    import os
    import subprocess
    import sys

    alembic = [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"]
    for url in ("not-a-url", "mysql://u:p@db/x"):
        env = {**os.environ, "DATABASE_URL": url}
        done = subprocess.run(alembic, cwd=TODO_DIR, env=env, capture_output=True, timeout=60)
        assert done.returncode != 0
        assert b"DATABASE_URL must be a postgresql:// URL" in done.stderr, done.stderr[-300:]


def test_cross_origin_requests_only_for_a_local_run(monkeypatch) -> None:
    wire_fake_todo_pg(monkeypatch)
    preflight = {
        "Origin": "https://elsewhere.example",
        "Access-Control-Request-Method": "POST",
    }
    for environment, allowed in (
        ("local_dev", True),
        ("local_test", True),
        ("staging", False),
        ("production", False),
        ("", False),
    ):
        monkeypatch.setenv("ENVIRONMENT", environment)
        todo_mod = load_todo_module(f"todo_app_cors_{environment or 'unset'}")
        client = TestClient(todo_mod.fastapi_app)
        answer = client.options("/api/todos", headers=preflight)
        has_header = "access-control-allow-origin" in answer.headers
        assert has_header is allowed, (environment, answer.status_code, dict(answer.headers))


def test_run_all_checks_reuses_http_client_and_records_stall_metrics(monkeypatch) -> None:
    """#374: share one AsyncClient per run and record thread CPU and loop-lag telemetry."""
    todo_mod = load_todo_module("todo_app_stall_metrics")
    wire_fake_todo_pg(monkeypatch)
    monkeypatch.setattr(
        todo_mod,
        "_check_postgres",
        lambda _u: (time.sleep(0.01), {"status": "pass", "latency_ms": 1.0, "detail": "ok"})[1],
    )
    monkeypatch.setattr(
        todo_mod,
        "_check_redis",
        lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod,
        "_check_s3",
        lambda _c: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setenv("AUTHENTIK_ENDPOINT", "https://auth.zitian.party/-/health/ready/")
    monkeypatch.setenv("OPENPANEL_HEALTH_URL", "http://platform-openpanel-api:3000/healthcheck")
    monkeypatch.setenv("SIGNOZ_OTEL_COLLECTOR", "http://signoz-otel-collector:4318")

    client_creations = 0
    seen_urls: list[str] = []

    def _fake_async_client(**_k: Any) -> httpx.AsyncClient:
        nonlocal client_creations
        client_creations += 1
        return httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: (seen_urls.append(str(req.url)), httpx.Response(200))[1]
            )
        )

    monkeypatch.setattr(todo_mod, "create_async_http_client", _fake_async_client)

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(todo_mod.otel_trace, "get_tracer", provider.get_tracer)

    verdict = todo_mod.run_all_checks()
    assert verdict["ok"] is True
    assert client_creations == 1
    assert len(seen_urls) == 3

    spans_by_name = {
        span.name: dict(span.attributes or {}) for span in exporter.get_finished_spans()
    }
    assert "canary.run" in spans_by_name
    run_attrs = spans_by_name["canary.run"]
    for key in ("canary.max_loop_lag_ms", "canary.loop_cpu_ms"):
        assert isinstance(run_attrs[key], float) and math.isfinite(run_attrs[key]), key
    for name in ("postgres", "redis", "s3", "signoz", "openpanel", "authentik"):
        check_attrs = spans_by_name[f"canary.check.{name}"]
        for key in ("canary.wall_ms", "canary.cpu_ms"):
            assert math.isfinite(check_attrs[key]) and check_attrs[key] >= 0.0, (name, key)
    # The postgres fake sleeps 10 ms in its thread: the wall time measures the probe.
    assert spans_by_name["canary.check.postgres"]["canary.wall_ms"] >= 10.0


def test_check_s3_executes_real_http_get_on_presigned_url_and_cleans_up(
    monkeypatch,
) -> None:
    """_check_s3 puts a real object, GETs its presigned URL over HTTP, and deletes it."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    todo_mod = load_todo_module("todo_app_s3_presign_get")
    objects: dict[str, bytes] = {}
    deleted: list[str] = []
    http_gets: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            key = self.path.lstrip("/").split("?", 1)[0]
            http_gets.append(key)
            data = objects.get(key)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    class FakeClient:
        def put_object(self, *, Bucket: str, Key: str, Body: bytes, **_k: Any) -> None:
            objects[f"{Bucket}/{Key}"] = Body

        def delete_object(self, *, Bucket: str, Key: str) -> None:
            deleted.append(Key)
            objects.pop(f"{Bucket}/{Key}", None)

    class FakeS3:
        bucket = "canary"

        @classmethod
        def from_env(cls, *_a: Any, **_k: Any) -> FakeS3:
            return cls()

        def __enter__(self) -> FakeS3:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def probe(self, **_k: Any) -> ProbeResult:
            return ProbeResult(name="s3", ok=True, detail="ok")

        def client(self, **_k: Any) -> FakeClient:
            return FakeClient()

        def presign_get(self, key: str, **_k: Any) -> str:
            return f"{base}/canary/{key}?X-Amz-Signature=deadbeef"

    try:
        monkeypatch.setattr(todo_mod, "S3", FakeS3)
        monkeypatch.setenv("S3_ENDPOINT", base)
        monkeypatch.setenv("S3_BUCKET", "canary")
        monkeypatch.setenv("S3_ACCESS_KEY", "ak")
        monkeypatch.setenv("S3_SECRET_KEY", "sk")
        outcome = todo_mod._check_s3(
            CanarySettings.from_environ({"INFRA_SERVICE_ID": SERVICE_KEY, **todo_mod.os.environ})
        )
    finally:
        server.shutdown()

    assert outcome["status"] == "pass", outcome
    assert len(http_gets) == 1
    assert len(deleted) == 1
    assert objects == {}


def test_worker_interval_stops_cleanly_on_sigterm(monkeypatch) -> None:
    """worker.py --interval runs ticks and exits 0 cleanly on SIGTERM."""
    import os
    import signal
    import threading

    calls = 0

    def _tick(*, health_url: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            threading.Timer(0.02, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        return {"ok": True, "health_url": health_url}

    monkeypatch.setattr(worker, "run_once", _tick)
    assert worker.main(["--interval", "1.0", "--health-url", "http://127.0.0.1:8000/health"]) == 0
    assert calls >= 1


def test_attachments_presign_endpoint(monkeypatch) -> None:
    """Business S3 presign route validates keys, fails 503 when unconfigured, and signs URLs."""
    todo_mod = load_todo_module("todo_app_presign_route")
    client = TestClient(todo_mod.fastapi_app)

    bad = client.get("/api/attachments/presign", params={"key": "../secret.txt"})
    assert bad.status_code == 400

    for key in ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    unconfigured = client.get("/api/attachments/presign", params={"key": "docs/a.pdf"})
    assert unconfigured.status_code == 503

    class _FakeS3:
        @classmethod
        def from_env(cls, *_a: Any, **_k: Any) -> _FakeS3:
            return cls()

        def __enter__(self) -> _FakeS3:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def presign_get(self, key: str, *, expires_in: int, public: bool) -> str:
            assert expires_in == 300 and public is True
            return f"https://files.example/bucket/{key}?X-Amz-Signature=ok"

    monkeypatch.setattr(todo_mod, "S3", _FakeS3)
    monkeypatch.setenv("S3_ENDPOINT", "http://s3:9000")
    monkeypatch.setenv("S3_PUBLIC_ENDPOINT", "https://files.example")
    monkeypatch.setenv("S3_BUCKET", "canary")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("S3_SECRET_KEY", "sk")
    monkeypatch.setenv("S3_KEY_PREFIX", "uploads/")
    ok = client.get("/api/attachments/presign", params={"key": "docs/a.pdf"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["key"] == "uploads/docs/a.pdf"
    assert body["url"].startswith("https://files.example/bucket/uploads/docs/a.pdf?")
    assert body["expires_in"] == 300


def test_negative_status_cache_ttl_expires_faster_than_healthy_ttl(monkeypatch) -> None:
    """Healthy verdicts cache for status_cache_ttl_seconds (30s); failures expire after 3s."""
    todo_mod = load_todo_module("todo_app_neg_cache")
    clock = [100.0]
    outcomes = iter(
        [
            {"ok": False, "status": "fail", "checks": {}},
            {"ok": True, "status": "healthy", "checks": {}},
            {"ok": True, "status": "healthy", "checks": {}},
        ]
    )
    calls = 0

    def _fake_run() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return next(outcomes)

    monkeypatch.setattr(todo_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(todo_mod, "run_all_checks", _fake_run)
    todo_mod._STATUS_CACHE = None

    assert todo_mod.cached_canary_status()["ok"] is False
    assert calls == 1

    # Within negative TTL (3s): serves cached failure without re-probing.
    clock[0] = 102.0
    assert todo_mod.cached_canary_status()["ok"] is False
    assert calls == 1

    # Past negative TTL (3s): refreshes even though healthy TTL is 30s.
    clock[0] = 103.5
    assert todo_mod.cached_canary_status()["ok"] is True
    assert calls == 2

    # Healthy verdict stays cached past 3s up to 30s, then refreshes at +30s.
    clock[0] = 120.0
    assert todo_mod.cached_canary_status()["ok"] is True
    assert calls == 2

    clock[0] = 133.5
    assert todo_mod.cached_canary_status()["ok"] is True
    assert calls == 3


def test_canary_app_module_import_skips_pydantic_ai_eager_load() -> None:
    """#380: importing canary/todo/app.py must not eagerly load pydantic_ai at boot."""
    import subprocess
    import sys

    script = (
        "import sys; sys.path.insert(0, str(sys.argv[1])); "
        "import app; "
        "assert 'pydantic_ai' not in sys.modules, 'pydantic_ai imported eagerly'; "
        "assert 'pydantic_ai.exceptions' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(TODO_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_a_hung_sync_probe_fails_at_the_deadline_and_does_not_hold_the_run(monkeypatch) -> None:
    """#374: a blocked driver call fails its check at the deadline; the run returns at once.

    `asyncio.to_thread` would join the blocked thread when `asyncio.run()` returns.
    """
    todo_mod = load_todo_module("todo_app_hung_probe")
    monkeypatch.setattr(todo_mod, "CHECK_DEADLINE_SECONDS", 0.2)
    release = threading.Event()

    def _hung_postgres(_url: str) -> dict[str, Any]:
        release.wait(5.0)
        return {"status": "pass", "latency_ms": 1.0, "detail": "late"}

    monkeypatch.setattr(todo_mod, "_check_postgres", _hung_postgres)
    for name in ("_check_redis", "_check_s3"):
        monkeypatch.setattr(
            todo_mod, name, lambda _a: {"status": "pass", "latency_ms": 1.0, "detail": "ok"}
        )
    monkeypatch.setattr(
        todo_mod,
        "create_async_http_client",
        lambda **_k: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200))
        ),
    )
    started = time.monotonic()
    try:
        verdict = todo_mod.run_all_checks()
        elapsed = time.monotonic() - started
        second = todo_mod.run_all_checks()
    finally:
        release.set()
    assert elapsed < 2.0, elapsed
    assert verdict["ok"] is False and verdict["failed"] == ["postgres"]
    assert "timed out" in verdict["checks"]["postgres"]["detail"]
    assert second["ok"] is False and second["failed"] == ["postgres"]
    assert "previous probe thread" in second["checks"]["postgres"]["detail"]


def test_the_app_does_not_start_without_database_url(monkeypatch) -> None:
    todo_mod = load_todo_module("todo_app_startup_env")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="DATABASE_URL"):
        todo_mod.validate_startup_environment()
    monkeypatch.setenv("DATABASE_URL", "postgresql://todo:pw@db:5432/todo")
    todo_mod.validate_startup_environment()


def test_a_redis_url_without_a_password_is_unconfigured_not_pass() -> None:
    todo_mod = load_todo_module("todo_app_redis_no_password")
    outcome = todo_mod._check_redis("redis://platform-redis:6379/0")
    assert outcome["status"] == "unconfigured", outcome
    assert "no password" in outcome["detail"]


def test_the_worker_validates_its_environment_only_with_validate_env(monkeypatch) -> None:
    monkeypatch.setattr(
        worker, "run_once", lambda *, health_url: {"ok": True, "health_url": health_url}
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    args = ["--once", "--health-url", "http://127.0.0.1:9/health"]
    assert worker.main(args) == 0, "the worker reads no database without --validate-env"
    with pytest.raises(ValueError, match="DATABASE_URL"):
        worker.main([*args, "--validate-env"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://todo:pw@db:5432/todo")
    assert worker.main([*args, "--validate-env"]) == 0


def test_storage_singletons_reuse_pooled_adapters_and_close_on_lifespan_shutdown(
    monkeypatch,
) -> None:
    """#374: Postgres and Redis checks/queries reuse module singletons and close on shutdown."""
    todo_mod = load_todo_module("todo_app_pooled_storage")
    pg_created: list[Any] = []
    pg_closed: list[Any] = []
    pg_pools_closed = 0
    rds_created: list[Any] = []
    rds_closed: list[Any] = []
    probe_calls: list[tuple[str, bool]] = []

    class _FakeRows:
        def __init__(self, row: tuple[Any, ...] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._row

        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def execute(self, sql: str, *_args: object) -> _FakeRows:
            if "to_regclass" in sql:
                return _FakeRows(("todos",))
            if "::text" in sql:
                return _FakeRows(("postgres",))
            if "count(*)" in sql:
                return _FakeRows((0,))
            return _FakeRows(None)

    class _FakePostgres:
        def __init__(self, *, url: str, **_kwargs: object) -> None:
            self.url = url
            pg_created.append(self)

        def probe(self, *, write: bool = False, pooled: bool = False) -> ProbeResult:
            probe_calls.append(("postgres", write and pooled))
            return ProbeResult(name="postgres", ok=True, detail="ok")

        def connection(self, **_kwargs: object) -> _FakeConn:
            return _FakeConn()

        def close(self) -> None:
            pg_closed.append(self)

        @classmethod
        def close_pools(cls) -> None:
            nonlocal pg_pools_closed
            pg_pools_closed += 1

    class _FakeRedis:
        def __init__(self, *, url: str, **_kwargs: object) -> None:
            self.url = url
            rds_created.append(self)

        def probe(
            self, *, write: bool = False, key_prefix: str = "", pooled: bool = False
        ) -> ProbeResult:
            del key_prefix
            probe_calls.append(("redis", write and pooled))
            return ProbeResult(name="redis", ok=True, detail="ok")

        def close(self) -> None:
            rds_closed.append(self)

    monkeypatch.setattr(todo_mod, "Postgres", _FakePostgres)
    monkeypatch.setattr(todo_mod, "Redis", _FakeRedis)
    monkeypatch.setenv("DATABASE_URL", "postgresql://todo:pw@db:5432/todo")

    with TestClient(todo_mod.fastapi_app) as client:
        assert todo_mod._check_postgres("postgresql://todo:pw@db:5432/todo")["status"] == "pass"
        assert client.get("/api/todos").status_code == 200
        assert todo_mod._check_postgres("postgresql://todo:pw@db:5432/todo")["status"] == "pass"
        assert todo_mod._check_redis("redis://:pw@redis:6379/0")["status"] == "pass"
        assert todo_mod._check_redis("redis://:pw@redis:6379/0")["status"] == "pass"

    assert len(pg_created) == 1
    assert len(rds_created) == 1
    assert probe_calls == [
        ("postgres", True),
        ("postgres", True),
        ("redis", True),
        ("redis", True),
    ]
    assert pg_closed == pg_created
    assert rds_closed == rds_created
    assert pg_pools_closed == 1


def test_concurrent_async_cpu_ms_does_not_double_count_or_drop_on_error(monkeypatch) -> None:
    """#374: async cpu_ms isolates each coroutine and preserves CPU time on timeout/error."""
    import asyncio as _asyncio

    todo_mod = load_todo_module("todo_app_async_cpu_isolation")
    monkeypatch.setattr(todo_mod, "CHECK_DEADLINE_SECONDS", 0.15)
    monkeypatch.setattr(
        todo_mod,
        "_check_postgres",
        lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod,
        "_check_redis",
        lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod,
        "_check_s3",
        lambda _c: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setenv("SIGNOZ_OTEL_COLLECTOR", "http://signoz.invalid")
    monkeypatch.setenv("OPENPANEL_HEALTH_URL", "http://openpanel.invalid")
    monkeypatch.setenv("AUTHENTIK_ENDPOINT", "http://authentik.invalid")

    def _burn_cpu(target_seconds: float) -> None:
        end = time.thread_time() + target_seconds
        while time.thread_time() < end:
            pass

    async def _fake_check_http(
        label: str, _url: str, *, client: Any | None = None
    ) -> dict[str, Any]:
        del client
        if label == "SIGNOZ_OTEL_COLLECTOR":
            # Burn CPU while OPENPANEL sleeps, then return normally.
            _burn_cpu(0.03)
            return {"status": "pass", "latency_ms": 30.0, "detail": "HTTP 200"}
        if label == "OPENPANEL_API_URL":
            # Sleeps across SIGNOZ's CPU burn without doing CPU work itself.
            await _asyncio.sleep(0.06)
            return {"status": "pass", "latency_ms": 60.0, "detail": "HTTP 200"}
        # Burn CPU, then time out past CHECK_DEADLINE_SECONDS.
        _burn_cpu(0.02)
        await _asyncio.sleep(1.0)
        return {"status": "pass", "latency_ms": 1000.0, "detail": "HTTP 200"}

    monkeypatch.setattr(todo_mod, "_check_http", _fake_check_http)

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(todo_mod.otel_trace, "get_tracer", provider.get_tracer)

    verdict = todo_mod.run_all_checks()
    assert verdict["checks"]["authentik"]["status"] == "fail"
    assert "timed out" in verdict["checks"]["authentik"]["detail"]

    spans = {s.name: dict(s.attributes or {}) for s in exporter.get_finished_spans()}
    signoz_cpu = spans["canary.check.signoz"]["canary.cpu_ms"]
    openpanel_cpu = spans["canary.check.openpanel"]["canary.cpu_ms"]
    authentik_cpu = spans["canary.check.authentik"]["canary.cpu_ms"]

    assert signoz_cpu >= 20.0
    assert openpanel_cpu < 10.0, f"sleeping coroutine double-counted sibling CPU: {openpanel_cpu}"
    assert authentik_cpu >= 12.0, f"timed-out coroutine lost CPU time: {authentik_cpu}"


def test_sync_probe_exception_preserves_thread_cpu_ms(monkeypatch) -> None:
    """#374: a sync probe raising after CPU work still records non-zero canary.cpu_ms."""
    todo_mod = load_todo_module("todo_app_sync_cpu_on_error")
    monkeypatch.setattr(
        todo_mod,
        "_check_redis",
        lambda _u: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod,
        "_check_s3",
        lambda _c: {"status": "pass", "latency_ms": 1.0, "detail": "ok"},
    )
    monkeypatch.setattr(
        todo_mod,
        "create_async_http_client",
        lambda **_k: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200))
        ),
    )

    def _burn_then_raise(_url: str) -> dict[str, Any]:
        end = time.thread_time() + 0.025
        while time.thread_time() < end:
            pass
        raise RuntimeError("sync probe exploded")

    monkeypatch.setattr(todo_mod, "_check_postgres", _burn_then_raise)

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(todo_mod.otel_trace, "get_tracer", provider.get_tracer)

    verdict = todo_mod.run_all_checks()
    assert verdict["checks"]["postgres"]["status"] == "fail"
    spans = {s.name: dict(s.attributes or {}) for s in exporter.get_finished_spans()}
    assert spans["canary.check.postgres"]["canary.cpu_ms"] >= 15.0
