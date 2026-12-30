"""Lean end-to-end unit and contract tests for Canary Todo."""

from __future__ import annotations

import concurrent.futures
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
from conftest import (
    COLUMNS,
    SERVICE_KEY,
    TODO_DIR,
    load_todo_module,
    signed_in,
    wire_fake_redis,
    wire_fake_todo_pg,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import TestClient

import infra2_sdk
from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.http import create_http_client
from infra2_sdk.service import HealthResponse, ProbeResult


def test_canary_endpoints_and_probes(monkeypatch) -> None:
    todo_mod = load_todo_module("todo_app_unit")
    store = wire_fake_todo_pg(monkeypatch)
    signed_in(todo_mod, store)
    wire_fake_redis(monkeypatch, todo_mod)
    client = TestClient(todo_mod.fastapi_app, base_url="https://testserver")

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
        "prefect_configured": False,
        "schema_enum": "canary_todo_capability",
    }

    assert client.get("/livez").status_code == 404
    assert client.get("/readyz").status_code == 404
    assert client.get("/health").status_code == 200
    api_health = client.get("/api/health", headers={"X-Request-ID": "req-99"})
    assert api_health.status_code == 200 and api_health.headers["X-Request-ID"] == "req-99"
    assert api_health.json()["status"] == "healthy"
    assert api_health.json()["infra_service_id"] == SERVICE_KEY, "the health reports the key"

    # /api/canary/status fails closed to 503 on the next request: it keeps no result.
    monkeypatch.setattr(
        todo_mod, "_check_redis", lambda _u: {"status": "fail", "latency_ms": 1.0, "detail": "down"}
    )
    assert client.get("/api/canary/status").status_code == 503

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

    cf_me = client.get(
        "/api/auth/me", headers={"Cf-Access-Authenticated-User-Email": "cf-user@example.invalid"}
    )
    assert cf_me.status_code == 200 and cf_me.json() == {
        "authenticated": True,
        "username": "cf-user@example.invalid",
        "name": None,
        "email": "cf-user@example.invalid",
        "groups": [],
    }
    cf_ui = client.get("/", headers={"Cf-Access-Authenticated-User-Email": "<cf@example.invalid>"})
    assert cf_ui.status_code == 200 and "SSO: &lt;cf@example.invalid&gt;" in cf_ui.text

    cf_svc = client.get("/api/auth/me", headers={"Cf-Access-Client-Id": "svc-token-id"})
    assert cf_svc.status_code == 200 and cf_svc.json() == {
        "authenticated": True,
        "username": "svc-token-id",
        "name": None,
        "email": None,
        "groups": [],
    }
    cf_jwt_only = client.get("/api/auth/me", headers={"Cf-Access-Jwt-Assertion": "eyJ.jwt.sig"})
    assert cf_jwt_only.status_code == 200 and cf_jwt_only.json() == {
        "authenticated": True,
        "username": "cf-access-service-token",
        "name": None,
        "email": None,
        "groups": [],
    }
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
    signed_in(todo_mod, wire_fake_todo_pg(monkeypatch))
    client = TestClient(todo_mod.fastapi_app)
    resp = client.post("/api/todos/summary", json={"limit": 5})
    assert resp.status_code == 429 and resp.headers["Retry-After"] == "3"

    # Logging order: uvicorn.access suppresses probes while httpx logs stay filtered to WARNING+.
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    # Settings manifest & shared_env contract via validate_offline().
    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    assert manifest.validate_offline() == []

    # Schema metadata exposes the enum and each column of todos; the added ones are nullable.
    assert "todos" in canary_schema.METADATA.tables
    columns = canary_schema.METADATA.tables["todos"].columns
    # `attachment_key` stays in the table, unused: the release before this one selects it.
    assert [c.name for c in columns] == [*COLUMNS[:8], "attachment_key", *COLUMNS[8:]]
    assert all(c.nullable for c in list(columns)[5:])
    cap_col = next(
        c for c in canary_schema.METADATA.tables["todos"].columns if c.name == "capability"
    )
    assert cap_col.type.name == canary_schema.CANARY_CAPABILITY_ENUM_NAME
    assert tuple(cap_col.type.enums) == canary_schema.CANARY_CAPABILITY_LABELS

    # Served routes contract.
    routes = {getattr(r, "path", None) for r in todo_mod.fastapi_app.routes}
    routes |= set(todo_mod.fastapi_app.openapi()["paths"])
    assert {
        "/api/todos/mine",
        "/api/users/register",
        "/api/users/me/avatar",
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

    # The hooks manifest that infra2 reads: the gates after a deploy. infra2 adds its own default
    # checks for the line `inherit`.
    hooks = json.loads((Path(TODO_DIR) / "runtime-hooks.manifest.json").read_text("utf-8"))
    assert hooks["service"] == "todo/app" and not hooks["required_env"]
    assert hooks["inherit"] == "sdk"
    assert {c["id"]: c["cells"] for c in hooks["checks"]} == {
        "preview_gate": ["preview.post"],
        "staging_gate": ["staging.post"],
        "prod_gate": ["prod.post"],
        "scheduled_audit": ["scheduled_audit"],
        "sso": ["staging.post", "prod.post", "scheduled_audit"],
    }
    # The deployed cells check SSO on the LLM route (the row `sso`); `preview.post` also runs on a
    # local stack, which has no SSO. No gate reads the route itself.
    argv = {c["id"]: " ".join(c["argv"]) for c in hooks["checks"]}
    assert all("--sso" not in argv[g] for g in argv)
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


def test_canary_slot_parameterization_and_sse_streaming(monkeypatch) -> None:
    monkeypatch.setenv("INFRA_SERVICE_ID", "todo_v4_14/app")
    monkeypatch.setenv("CANARY_SERVICE_NAME", "platform-todo-slot-a")
    monkeypatch.setenv("CANARY_DOMAIN", "todo-slot-a.zitian.party")
    monkeypatch.setenv("REDIS_KEY_PREFIX", "canary:slot-a:probe:")
    monkeypatch.setenv("S3_KEY_PREFIX", "canary/slot-a/")

    todo_mod = load_todo_module("todo_app_slot_a")
    signed_in(todo_mod, wire_fake_todo_pg(monkeypatch))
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
    health = client.get("/api/health").json()
    assert health["infra_service_id"] == "todo_v4_14/app"
    assert health["service"] == "platform-todo-slot-a", "the SDK reports the telemetry name"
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
        "assert list(canary_schema.METADATA.tables) == ['users', 'api_keys', 'oauth_accounts', 'todos']\n"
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
        assert (
            math.isfinite(check_attrs["canary.wall_ms"]) and check_attrs["canary.wall_ms"] >= 0.0
        ), name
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
    """worker.py --interval runs ticks and exits 0 cleanly on SIGTERM (during tick or init)."""
    import contextlib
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

    # SIGTERM arriving during Telemetry.init must still be caught and exit 0.
    init_calls = 0

    @contextlib.contextmanager
    def _sigterm_during_init(*_args: Any, **_kwargs: Any):
        os.kill(os.getpid(), signal.SIGTERM)
        yield

    def _no_tick(*, health_url: str) -> dict[str, Any]:
        nonlocal init_calls
        init_calls += 1
        return {"ok": True, "health_url": health_url}

    monkeypatch.setattr(worker.Telemetry, "init", _sigterm_during_init)
    monkeypatch.setattr(worker, "run_once", _no_tick)
    assert worker.main(["--interval", "1.0", "--health-url", "http://127.0.0.1:8000/health"]) == 0
    assert init_calls == 0


def _stub_gating(monkeypatch, todo_mod, *, delay: float = 0.05, **outcomes: str) -> list[str]:
    """Each gating probe answers `pass`, unless `outcomes` names another status. The informational
    probes get HTTP 200. Returns the names of the probes that ran, in order. Each probe must get
    the setting that it reads."""
    ran: list[str] = []
    urls = {
        "postgres": "postgresql://todo:pw@db:5432/todo",
        "redis": "redis://:pw@cache:6379/0",
    }
    monkeypatch.setenv("DATABASE_URL", urls["postgres"])
    monkeypatch.setenv("REDIS_URL", urls["redis"])

    def _answer(name: str, arg: object) -> dict[str, Any]:
        ran.append(name)
        time.sleep(delay)  # a probe takes time: the deadline of the check is not a few ms
        if name == "s3":
            assert isinstance(arg, CanarySettings), arg
        else:
            assert arg == urls[name], (name, arg)
        status = outcomes.get(name, "pass")
        return {"status": status, "latency_ms": 1.0, "detail": "ok" if status == "pass" else status}

    monkeypatch.setattr(todo_mod, "_check_postgres", lambda u: _answer("postgres", u))
    monkeypatch.setattr(todo_mod, "_check_redis", lambda u: _answer("redis", u))
    monkeypatch.setattr(todo_mod, "_check_s3", lambda c: _answer("s3", c))
    monkeypatch.setattr(
        todo_mod,
        "create_async_http_client",
        lambda **_k: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200))
        ),
    )
    return ran


def test_the_health_routes_are_the_sdk_routes_with_one_check_for_each_gating_dependency(
    monkeypatch,
) -> None:
    todo_mod = load_todo_module("todo_app_health_routes")
    _stub_gating(monkeypatch, todo_mod)
    app = todo_mod.fastapi_app
    own = [
        r.path
        for r in app.routes
        if getattr(r, "path", None) in ("/health", "/api/health")
        and r.endpoint.__module__ != "infra2_sdk.service"
    ]
    assert own == [], "the Canary has no health route of its own"
    client = TestClient(app)
    for path in ("/health", "/api/health"):
        resp = client.get(path)
        body = resp.json()
        assert resp.status_code == 200 and body["status"] == "healthy", (path, body)
        assert body["reasons"] == []
        assert {n: c["ok"] for n, c in body["checks"].items()} == {
            n: True for n in todo_mod.GATING_CHECKS
        }
        parsed = HealthResponse.model_validate(body)
        assert parsed.checks["postgres"].critical is True
        assert parsed.checks["redis"].critical is False
        assert parsed.checks["s3"].critical is False
        assert parsed.critical_failures() == ()
        assert body["service"] == "platform-todo", "the telemetry name"
        assert body["infra_service_id"] == SERVICE_KEY
        assert body["sdk_version"] == infra2_sdk.__version__, "the gate reads it"


@pytest.mark.parametrize("outcome", ["fail", "unconfigured"])
@pytest.mark.parametrize("dep", ["postgres", "redis", "s3"])
def test_a_gating_dependency_that_does_not_pass_turns_its_probe_red(
    monkeypatch, dep: str, outcome: str
) -> None:
    """Only this probe is red. `/health` and `/api/health` answer 200 and say `degraded`; the
    status route gives 503 and names the dependency under its own state."""
    todo_mod = load_todo_module(f"todo_app_red_{dep}_{outcome}")
    _stub_gating(monkeypatch, todo_mod, **{dep: outcome})
    client = TestClient(todo_mod.fastapi_app)
    for path in ("/health", "/api/health"):
        resp = client.get(path)
        body = resp.json()
        assert resp.status_code == 200 and body["status"] == "degraded", (path, body)
        assert {n: c["ok"] for n, c in body["checks"].items()} == {
            n: n != dep for n in todo_mod.GATING_CHECKS
        }
        parsed = HealthResponse.model_validate(body)
        assert parsed.critical_failures() == (("postgres",) if dep == "postgres" else ())
        assert any(v.name == "todo_store_contract" and v.critical and v.ok for v in parsed.verdicts)
        failing_verdict = HealthResponse.model_validate(
            {
                **body,
                "verdicts": [{"name": "todo_store_contract", "ok": False, "critical": True}],
            }
        )
        assert "todo_store_contract" in failing_verdict.critical_failures()
        unknown_verdict = HealthResponse.model_validate(
            {
                **body,
                "verdicts": [{"name": "todo_store_contract", "ok": None, "critical": True}],
            }
        )
        assert "todo_store_contract" in unknown_verdict.critical_failures()
        assert body["reasons"] == [f"{dep}: failed"]
    status = client.get("/api/canary/status")
    assert status.status_code == 503
    assert status.json()["failed" if outcome == "fail" else "unconfigured"] == [dep]


def test_the_status_route_runs_each_probe_on_each_request(monkeypatch) -> None:
    """The Canary keeps no second result of the checks: the SDK keeps the one of `/health`."""
    todo_mod = load_todo_module("todo_app_no_status_cache")
    ran = _stub_gating(monkeypatch, todo_mod)
    client = TestClient(todo_mod.fastapi_app)
    assert client.get("/api/canary/status").status_code == 200
    assert sorted(ran) == ["postgres", "redis", "s3"]
    assert client.get("/api/canary/status").status_code == 200
    assert sorted(ran) == ["postgres", "postgres", "redis", "redis", "s3", "s3"]


def test_requests_that_arrive_together_share_one_run_of_the_probes(monkeypatch) -> None:
    """The probe guard answers a second simultaneous run with a red "still blocked": two healthy
    requests at once must not give 503. The followers take the answer of the run in flight, and
    the answer is not kept."""
    todo_mod = load_todo_module("todo_app_shared_status_run")
    ran = _stub_gating(monkeypatch, todo_mod, delay=0.4)
    client = TestClient(todo_mod.fastapi_app)
    start = threading.Barrier(4)

    def _get(_: int) -> Any:
        start.wait()
        return client.get("/api/canary/status")

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(_get, range(4)))
    assert [r.status_code for r in responses] == [200] * 4, [r.json() for r in responses]
    assert sorted(ran) == ["postgres", "redis", "s3"], "one run of the probes for the four requests"
    assert client.get("/api/canary/status").status_code == 200
    assert len(ran) == 6, "the answer of a run is not kept for the next request"


def test_a_run_of_the_status_probes_that_raises_does_not_block_the_next_request(
    monkeypatch,
) -> None:
    todo_mod = load_todo_module("todo_app_status_run_raises")
    _stub_gating(monkeypatch, todo_mod)
    real = todo_mod.run_all_checks
    calls: list[int] = []

    def _run() -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("probe run broke")
        return real()

    monkeypatch.setattr(todo_mod, "run_all_checks", _run)
    client = TestClient(todo_mod.fastapi_app, raise_server_exceptions=False)
    assert client.get("/api/canary/status").status_code == 500
    assert client.get("/api/canary/status").status_code == 200


def test_a_run_of_the_status_probes_that_raises_fails_the_requests_that_wait_for_it(
    monkeypatch,
) -> None:
    """A follower takes the failure of the run it waits for; it does not wait for ever."""
    todo_mod = load_todo_module("todo_app_status_run_raises_for_followers")

    def _run() -> dict[str, Any]:
        time.sleep(0.4)
        raise RuntimeError("probe run broke")

    monkeypatch.setattr(todo_mod, "run_all_checks", _run)
    client = TestClient(todo_mod.fastapi_app, raise_server_exceptions=False)
    start = threading.Barrier(3)
    codes: list[int | None] = [None] * 3

    def _get(i: int) -> None:
        start.wait()
        codes[i] = client.get("/api/canary/status").status_code

    # Daemon threads: a request that waits for ever must fail the test, not block the exit.
    threads = [threading.Thread(target=_get, args=(i,), daemon=True) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(t.is_alive() for t in threads), "a request waits for ever for a run that failed"
    assert codes == [500, 500, 500]


def test_a_run_that_stops_with_a_base_exception_fails_the_requests_that_wait_for_it(
    monkeypatch,
) -> None:
    class Stop(BaseException):
        pass

    todo_mod = load_todo_module("todo_app_status_run_base_exception")

    def _run() -> dict[str, Any]:
        time.sleep(0.4)
        raise Stop

    monkeypatch.setattr(todo_mod, "run_all_checks", _run)
    start = threading.Barrier(3)
    seen: list[BaseException | None] = [None] * 3

    def _call(i: int) -> None:
        start.wait()
        try:
            todo_mod._shared_status_run()
        except BaseException as exc:  # noqa: BLE001
            seen[i] = exc

    threads = [threading.Thread(target=_call, args=(i,), daemon=True) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(t.is_alive() for t in threads), "a request waits for ever"
    assert all(isinstance(e, Stop) for e in seen), seen
    assert todo_mod._STATUS_RUN is None, "the failed run is not kept"


def test_the_image_runs_as_the_user_of_the_platform_and_migrates_before_the_app() -> None:
    dockerfile = (TODO_DIR / "Dockerfile").read_text()
    assert "\nUSER 65532:65532\n" in dockerfile
    assert "chown" not in dockerfile, "a chown of /app copies the 150 MB venv into a new layer"
    assert (
        'CMD ["sh", "-c", "python -m infra2_sdk.config assert /app/env.manifest.json '
        "&& python -m infra2_sdk.delivery start-schema "
        '--manifest /app/runtime-hooks.manifest.json && exec python /app/app.py"]' in dockerfile
    )


def test_the_stack_check_lists_each_gating_dependency_of_the_app() -> None:
    """`stack_check.py` is not a test module: it expects a health check for each dependency that it
    lists, so the list must be the gating dependencies of the App."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("todo_stack_check", TODO_DIR / "stack_check.py")
    assert spec is not None and spec.loader is not None
    stack_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stack_check)
    todo_mod = load_todo_module("todo_app_stack_check_names")
    assert set(stack_check.GATING) == set(todo_mod.GATING_CHECKS) == {"postgres", "redis", "s3"}


def test_the_stack_check_leaves_a_half_written_record_for_the_next_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The collector appends to its file while `stack_check.py` reads it (#471)."""
    import importlib.util
    import subprocess
    import sys

    spec = importlib.util.spec_from_file_location(
        "todo_stack_check_tail", TODO_DIR / "stack_check.py"
    )
    assert spec is not None and spec.loader is not None
    stack_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stack_check)

    signals = tmp_path / "signals.jsonl"
    real_run = subprocess.run

    def in_the_container(command: list[str], **kwargs: Any) -> Any:
        """Runs the code that `_records` sends into the container, on a local file."""
        code = command[-1].replace("/data/signals.jsonl", str(signals))
        return real_run([sys.executable, "-c", code], **kwargs)

    monkeypatch.setattr(stack_check.subprocess, "run", in_the_container)

    def read(written: bytes) -> list[dict]:
        signals.write_bytes(written)
        return stack_check._records(["docker", "compose"])

    assert read(b'{"a": 1}\n{"b": 2}\n{"c": "unterm') == [{"a": 1}, {"b": 2}]
    assert read(b'{"a": 1}\n{"c": "\xe4\xb8') == [{"a": 1}], "cut inside a character"
    assert read(b'{"a": 1}\n') == [{"a": 1}]
    assert read(b"") == []
    with pytest.raises(json.JSONDecodeError):
        read(b'{"a": "broken\n{"b": 2}\n')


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

        def async_session_factory(self, **_kwargs: object) -> Any:
            class _FakeSession:
                async def __aenter__(self) -> Any:
                    return self

                async def __aexit__(self, *_exc: object) -> bool:
                    return False

                def get_bind(self) -> Any:
                    return type(
                        "_Bind", (), {"dialect": type("_Dialect", (), {"name": "postgresql"})()}
                    )()

                async def scalar(self, _stmt: Any, params: dict[str, Any]) -> str:
                    return str(params["name"])

            return lambda: _FakeSession()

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
    monkeypatch.setenv("REDIS_URL", "redis://:pw@redis:6379/0")  # the feed reads it too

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


def test_store_outages_bubble_to_init_service_503_handler(monkeypatch) -> None:
    import psycopg
    import sqlalchemy.exc

    todo_mod = load_todo_module("todo_app_store_outage_503")
    store = wire_fake_todo_pg(monkeypatch)
    wire_fake_redis(monkeypatch, todo_mod)
    client = TestClient(todo_mod.fastapi_app, base_url="https://testserver")
    signed_in(todo_mod, store)
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "zai")
    monkeypatch.setenv("LLM_SMALL_MODEL", "glm-4.5-air")
    monkeypatch.setenv("S3_ENDPOINT", "http://s3:9000")
    monkeypatch.setenv("S3_BUCKET", "canary")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("S3_SECRET_KEY", "sk")

    class _DownPg:
        def connection(self) -> Any:
            raise psycopg.OperationalError("connection refused")

        def async_session(self) -> Any:
            raise sqlalchemy.exc.OperationalError(
                "SELECT 1", {}, psycopg.OperationalError("connection refused")
            )

    monkeypatch.setattr(todo_mod, "_get_postgres", lambda _url: _DownPg())

    for resp in (
        client.get("/api/todos"),
        client.post("/api/todos/summary", json={"limit": 5, "stream": False}),
    ):
        assert resp.status_code == 503, (resp.status_code, resp.text)
        assert resp.json() == {"detail": "postgres_unavailable"}, resp.json()

    class _FakeS3:
        bucket = "canary"

        @classmethod
        def from_env(cls, *_a: Any, **_k: Any) -> _FakeS3:
            return cls()

        def __enter__(self) -> _FakeS3:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        async def aput_bytes(self, *_a: Any, **_k: Any) -> None:
            return None

    monkeypatch.setattr(todo_mod, "S3", _FakeS3)
    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00"
        b"\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    avatar_resp = client.put(
        "/api/users/me/avatar", content=png, headers={"Content-Type": "image/png"}
    )
    assert avatar_resp.status_code == 503, (avatar_resp.status_code, avatar_resp.text)
    assert avatar_resp.json() == {"detail": "postgres_unavailable"}, avatar_resp.json()

    # DELETE /api/users/me invokes _AccountHooks.on_before_delete -> _avatar_key -> psycopg error.
    todo_mod.fastapi_app.dependency_overrides.clear()
    import asyncio

    user = type("_U", (), {"id": store.add_user("del@example.com", "Del")})()
    with pytest.raises(psycopg.OperationalError):
        asyncio.run(todo_mod._AccountHooks().on_before_delete(user))


def test_delete_me_returns_503_on_postgres_outage_via_hook(monkeypatch) -> None:
    import psycopg

    todo_mod = load_todo_module("todo_app_delete_me_503")
    wire_fake_todo_pg(monkeypatch)
    wire_fake_redis(monkeypatch, todo_mod)
    client = TestClient(todo_mod.fastapi_app, base_url="https://testserver")
    account = {"email": "down@example.com", "password": "correct horse", "display_name": "Down"}
    assert client.post("/api/users/register", json=account).status_code == 201
    assert (
        client.post(
            "/api/users/login", data={"username": account["email"], "password": account["password"]}
        ).status_code
        == 204
    )

    def _boom(_user_id: Any) -> str | None:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(todo_mod, "_avatar_key", _boom)
    resp = client.request("DELETE", "/api/users/me", json={"password": account["password"]})
    assert resp.status_code == 503, (resp.status_code, resp.text)
    assert resp.json() == {"detail": "postgres_unavailable"}, resp.json()


def test_check_scheduled_job_fails_when_runs_stay_scheduled(monkeypatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "todo_stack_check_sched", TODO_DIR / "stack_check.py"
    )
    assert spec is not None and spec.loader is not None
    stack_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stack_check)

    monkeypatch.setattr(stack_check, "_json_get", lambda _url: {"id": "dep-1"})
    monkeypatch.setattr(
        stack_check,
        "_json_post",
        lambda _url, _body: [
            {"id": "run-1", "auto_scheduled": True, "state": {"type": "SCHEDULED"}}
        ],
    )
    with pytest.raises(SystemExit, match="did not complete"):
        stack_check.check_scheduled_job(
            ["docker", "compose"], timeout_seconds=0.01, dump_logs_on_failure=False
        )

    monkeypatch.setattr(
        stack_check,
        "_json_post",
        lambda _url, _body: [
            {"id": "run-1", "auto_scheduled": False, "state": {"type": "COMPLETED"}}
        ],
    )
    with pytest.raises(SystemExit, match="did not complete"):
        stack_check.check_scheduled_job(
            ["docker", "compose"], timeout_seconds=0.01, dump_logs_on_failure=False
        )

    monkeypatch.setattr(
        stack_check,
        "_json_post",
        lambda _url, _body: [
            {"id": "run-1", "auto_scheduled": True, "state": {"type": "COMPLETED"}}
        ],
    )
    seen = stack_check.check_scheduled_job(
        ["docker", "compose"], timeout_seconds=0.1, dump_logs_on_failure=False
    )
    assert seen == {"run-1"}
    with pytest.raises(SystemExit, match="did not complete"):
        stack_check.check_scheduled_job(
            ["docker", "compose"],
            timeout_seconds=0.01,
            seen_completed_ids=seen,
            dump_logs_on_failure=False,
        )
