#!/usr/bin/env python3
"""No-network wheel smoke checks executed inside isolated `uv venv` per extra."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_SUPPORTED = (
    "core",
    "telemetry",
    "http",
    "fastapi",
    "postgres",
    "redis",
    "s3",
    "auth",
    "llm",
    "jobs",
    "notify",
    "all",
)


class _Ok200Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _check_core() -> None:
    import infra2_sdk
    from infra2_sdk.analytics import flush_analytics, track_event
    from infra2_sdk.config import (
        EnvironmentManifest,
        EnvironmentTier,
        RuntimeEnvKey,
        assert_env,
        resolve_tier,
    )

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    if pyproject_path.is_file():
        expected_version = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"][
            "version"
        ]
        assert infra2_sdk.__version__ == expected_version

    assert resolve_tier("staging") is EnvironmentTier.STAGING
    # The packaged shared_env.yaml has content: offline validation knows the canonical spelling.
    spelled = EnvironmentManifest.from_dict(
        {
            "source": "wheel-smoke",
            "fields": [{"field": "db", "env": "database_url", "sensitive": False}],
        }
    ).validate_offline()
    assert any("DATABASE_URL" in issue for issue in spelled), spelled
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "wheel-smoke",
            "fields": [
                {
                    "field": "service_name",
                    "env": RuntimeEnvKey.OTEL_SERVICE_NAME.value,
                    "required": True,
                    "empty_ok": False,
                },
                {
                    "field": "api_secret",
                    "env": "API_SECRET",
                    "sensitive": True,
                    "required": True,
                },
            ],
        }
    )
    assert_env(
        manifest,
        {RuntimeEnvKey.OTEL_SERVICE_NAME.value: "wheel-smoke", "API_SECRET": "wheel-secret-1"},
    )
    assert track_event("smoke_noop", client_id="", api_url="") is False
    assert flush_analytics(timeout_seconds=1.0) is True
    from infra2_sdk.telemetry import redact

    assert "wheel-secret-1" not in redact("leaked: wheel-secret-1")
    # The command line of `delivery` runs with the core dependencies only.
    with tempfile.TemporaryDirectory() as work:
        declared = Path(work) / "tasks.manifest.json"
        task = {"name": "health_probe", "command": ["true"], "writes": False, "needs": []}
        declared.write_text(
            json.dumps({"tasks": [task | {"timeout_seconds": 1}]}), encoding="utf-8"
        )
        check = [sys.executable, "-m", "infra2_sdk.delivery", "check-tasks", str(declared)]
        subprocess.run(check, check=True)
    # The wheel ships the testkit: its compose files and the receivers.
    command = [sys.executable, "-m", "infra2_sdk.testkit", "compose-file"]
    compose = Path(subprocess.check_output(command, text=True).strip())
    shipped = (
        compose,
        compose.with_name("testkit_app.yaml"),
        compose.parents[1] / "testkit.py",
    )
    assert all(file.is_file() for file in shipped), shipped
    from infra2_sdk import testkit

    assert callable(testkit.standin_env) and callable(testkit.test_database)
    assert "DATABASE_URL" in testkit.standin_env({})


def _check_telemetry() -> None:
    from opentelemetry import _logs, metrics, trace

    from infra2_sdk.telemetry import Telemetry, bind_log_context, redact

    with trace.get_tracer("wheel-noop").start_as_current_span("s"):
        pass
    metrics.get_meter("wheel-noop").create_counter("c").add(1)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://127.0.0.1:{srv.server_port}"
    try:
        with Telemetry.init("wheel-smoke-worker", log_level=None) as tel:
            assert tel.enabled is True
            trace.get_tracer("wheel").start_span("smoke").end()
            with bind_log_context(smoke="ok"):
                scrubbed = redact("Bearer sk-smoke-secret-123456")
                assert "sk-smoke-secret" not in scrubbed
            assert tel.force_flush() is True
        # The pipeline is global: stop all three exports before the receiver closes.
        for provider in (
            trace.get_tracer_provider(),
            metrics.get_meter_provider(),
            _logs.get_logger_provider(),
        ):
            provider.shutdown()
    finally:
        del os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"]
        srv.shutdown()
        srv.server_close()


def _check_http() -> None:
    import asyncio

    import httpx

    from infra2_sdk.http import RateLimitWindow, create_async_http_client, create_http_client

    assert RateLimitWindow(max_requests=2, window_seconds=1.0).acquire()[0] is True
    with create_http_client(
        timeout=2.0,
        max_attempts=2,
        backoff_base=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, request=req)),
    ) as client:
        assert client.headers["user-agent"].startswith("infra2-sdk/")
        assert client.get("https://example.test/ok").status_code == 200
    async_client = create_async_http_client(
        timeout=2.0,
        max_attempts=2,
        backoff_base=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, request=req)),
    )
    try:
        assert async_client.headers["user-agent"].startswith("infra2-sdk/")
        resp = asyncio.run(async_client.get("https://example.test/ok"))
        assert resp.status_code == 200
    finally:
        asyncio.run(async_client.aclose())


def _check_fastapi() -> None:
    import uvicorn  # noqa: F401
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from infra2_sdk.service import ProbeResult, init_service, serve, sse_response

    assert callable(serve)
    assert ProbeResult(name="smoke", ok=True, detail="ok").ok is True
    app = FastAPI()
    init_service(
        app,
        "wheel-smoke-api",
        checks={"self": lambda: ProbeResult(name="self", ok=True, detail="ok")},
        log_level=None,
    )

    @app.get("/sse")
    async def _sse():
        async def _chunks():
            yield "stream-ok"

        return await sse_response(_chunks(), meta={"service": "wheel-smoke"})

    with TestClient(app) as client:
        assert client.get("/livez").status_code == 404
        assert client.get("/health").json()["status"] == "healthy"
        sse = client.get("/sse")
        assert sse.status_code == 200 and "stream-ok" in sse.text


def _check_postgres() -> None:
    import greenlet  # noqa: F401
    import psycopg  # noqa: F401
    import psycopg_pool  # noqa: F401
    import sqlalchemy.ext.asyncio  # noqa: F401

    from infra2_sdk.storage import Postgres

    with Postgres(url="postgresql+asyncpg://user:pass@127.0.0.1:5432/appdb") as pg:
        assert pg.dsn == "postgresql://user:pass@127.0.0.1:5432/appdb"
        assert callable(pg.async_engine)
    Postgres.close_pools()


def _check_redis() -> None:
    import redis  # noqa: F401

    from infra2_sdk.storage import Redis

    rds = Redis(url="redis://:secret@127.0.0.1:6379/0")
    client = rds.client()
    client.close()


def _check_s3() -> None:
    from infra2_sdk.storage import S3

    s3 = S3(
        endpoint_url="http://127.0.0.1:9000",
        bucket="smoke-bucket",
        access_key_id="minioadmin",
        secret_access_key="minioadmin",
        public_endpoint_url="https://files.example.test",
    )
    try:
        assert s3.client(public=True) is not None
        signed = s3.presign_get("health/probe.txt", public=True)
        assert signed.startswith("https://files.example.test/")
    finally:
        s3.close()


def _check_auth() -> None:
    from fastapi import FastAPI
    from fastapi_users.password import PasswordHelper

    from infra2_sdk.auth import Auth

    # No addresses: the App is built before its environment is read.
    auth = Auth(database_url=lambda: "", redis_url=lambda: "", key_prefix=lambda: "smoke:")
    app = FastAPI()
    app.include_router(auth.router, prefix="/api/users")
    routes = {(path, method) for path, item in app.openapi()["paths"].items() for method in item}
    wanted = {("register", "post"), ("login", "post"), ("logout", "post"), ("me", "get")}
    assert routes >= {(f"/api/users/{name}", method) for name, method in wanted}, routes
    helper = PasswordHelper()
    assert helper.verify_and_update("wheel smoke pass", helper.hash("wheel smoke pass"))[0]


def _check_llm() -> None:
    import asyncio

    from pydantic_ai.models.test import TestModel

    from infra2_sdk.llm import DecodingSpec, LlmSettings, create_llm_agent, stream_text

    settings = LlmSettings(
        provider="zai",
        api_key="test-key",
        small_model="glm-5.3-flash",
    )
    assert settings.role_model("small") == "glm-5.3-flash"
    decoding = DecodingSpec(decoding_version="v1", thinking=False, temperature=0.2, timeout=12.0)
    zai_agent = create_llm_agent("smoke.zai", role="small", settings=settings, decoding=decoding)
    assert zai_agent is not None
    agent = create_llm_agent("smoke.llm", model=TestModel(custom_output_text="ok"))
    assert agent.run_sync("ping").output == "ok"

    async def _collect() -> str:
        return "".join([c async for c in stream_text(agent, "ping")])

    assert asyncio.run(_collect()) == "ok"


def _check_jobs() -> None:
    import asyncio

    import prefect  # noqa: F401

    from infra2_sdk.jobs import Jobs, JobSchedule

    seen: list[dict[str, str]] = []

    async def _ping(payload: dict[str, str]) -> None:
        seen.append(payload)

    jobs = Jobs.in_process("wheel-smoke", handlers={"ping": _ping})
    asyncio.run(jobs.enqueue("ping", {"ok": "1"}))
    assert seen == [{"ok": "1"}]
    assert jobs.probe().ok is True
    sched = JobSchedule(kind="sweep", cron="0 * * * *")
    assert jobs.schedule_deployment_name(sched.kind) == "wheel-smoke-sched-sweep"


def _check_notify() -> None:
    import apprise

    from infra2_sdk.notify import Notify

    notifier = Notify("mail=mailto://user:pass@smtp.example.com:587?from=s@example.com")
    assert notifier.tags == ("mail",)
    assert "pass" not in repr(notifier)
    assert notifier.probe().ok is True
    assert apprise.Apprise().add("feishu://smoke-token-123456") is True


def _check_all() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pydantic_ai.models.test import TestModel

    from infra2_sdk.llm import create_llm_agent, stream_text
    from infra2_sdk.service import sse_response

    app = FastAPI()
    agent = create_llm_agent("smoke.all", model=TestModel(custom_output_text="stream-ok"))

    @app.get("/sse")
    async def _sse():
        return await sse_response(stream_text(agent, "ping"), meta={"model": "test"})

    with TestClient(app) as client:
        resp = client.get("/sse")
    assert resp.status_code == 200
    events = [block.split("\n", 1) for block in resp.text.strip().split("\n\n")]
    names = [name.removeprefix("event: ") for name, _data in events]
    # Each delta is its own event.
    deltas = [
        json.loads(data.removeprefix("data: "))["text"]
        for name, data in events
        if name == "event: delta"
    ]
    assert names[0] == "meta" and names[-1] == "done" and len(deltas) > 1, names
    assert "".join(deltas) == "stream-ok"


def main(extra: str) -> None:
    os.environ.setdefault("ENVIRONMENT", "local_test")
    if extra not in _SUPPORTED:
        raise SystemExit(f"Unsupported extra {extra!r}; expected one of {_SUPPORTED}")
    checks = {
        "core": (_check_core,),
        "telemetry": (_check_core, _check_telemetry),
        "http": (_check_core, _check_http),
        "fastapi": (_check_core, _check_fastapi),
        "postgres": (_check_core, _check_postgres),
        "redis": (_check_core, _check_redis),
        "s3": (_check_core, _check_s3),
        "auth": (_check_core, _check_auth),
        "llm": (_check_core, _check_llm),
        "jobs": (_check_core, _check_jobs),
        "notify": (_check_core, _check_notify),
        "all": (
            _check_core,
            _check_telemetry,
            _check_http,
            _check_fastapi,
            _check_postgres,
            _check_redis,
            _check_s3,
            _check_auth,
            _check_llm,
            _check_jobs,
            _check_notify,
            _check_all,
        ),
    }
    for fn in checks[extra]:
        fn()
    print(f"wheel smoke ok: {extra}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: wheel_smoke.py <extra>")
    main(sys.argv[1])
