"""Black-box tests for `infra2_sdk.service`: FastAPI init, SSE responses, and serve."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from infra2_sdk.config import EnvironmentField, EnvironmentManifest
from infra2_sdk.service import ProbeResult, init_service, serve, sse_response


def test_probe_result_contract_validation() -> None:
    ok_res = ProbeResult(name="redis", ok=True, detail="ok", duration_ms=1.5)
    assert ok_res.to_dict() == {"name": "redis", "ok": True, "detail": "ok", "duration_ms": 1.5}
    with pytest.raises(ValueError, match="probe name"):
        ProbeResult(name="   ", ok=True)
    with pytest.raises(ValueError, match="duration_ms"):
        ProbeResult(name="redis", ok=True, duration_ms=-1.0)
    with pytest.raises(ValueError, match="duration_ms"):
        ProbeResult(name="redis", ok=True, duration_ms=float("nan"))


def test_init_service_checks_timeouts_redaction_and_health_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    monkeypatch.setenv("DATABASE_URL", "postgres://app:dbsecret99@db:5432/app")

    with pytest.raises(ValueError, match="blank"):
        init_service(FastAPI(), "bad", checks={"  ": lambda: True}, log_level=None)
    with pytest.raises(TypeError, match="callable"):
        init_service(FastAPI(), "bad2", checks={"x": "not-callable"}, log_level=None)  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="Mapping"):
        init_service(FastAPI(), "bad3", checks=[("x", lambda: True)], log_level=None)  # type: ignore[arg-type]

    app = FastAPI()
    manifest = EnvironmentManifest(
        source="svc",
        fields=(EnvironmentField(field="db", env="DATABASE_URL", sensitive=True, required=True),),
    )

    def _failing_db() -> ProbeResult:
        raise RuntimeError("failed connecting to postgres://app:dbsecret99@db:5432/app")

    def _slow_cache() -> bool:
        time.sleep(0.25)
        return True

    init_service(
        app,
        "orders-api",
        manifest=manifest,
        checks={"postgres": _failing_db, "slow_cache": _slow_cache},
        health_extra=lambda: {"custom_flag": True},
        check_timeout_seconds=0.05,
        log_level=logging.INFO,
    )

    with pytest.raises(RuntimeError, match="already called"):
        init_service(app, "orders-api")

    with TestClient(app) as client:
        assert client.get("/livez").status_code == 200
        unhealthy = client.get("/health", headers={"X-Request-ID": "req-abc-123"})
        assert unhealthy.status_code == 503
        assert unhealthy.headers["X-Request-ID"] == "req-abc-123"
        assert any("postgres" in reason for reason in unhealthy.json()["reasons"])

        health = unhealthy.json()
        assert health["status"] == "unhealthy"
        assert health["custom_flag"] is True
        assert health["checks"]["postgres"]["ok"] is False
        assert "dbsecret99" not in health["checks"]["postgres"]["detail"]
        assert health["checks"]["slow_cache"]["ok"] is False
        assert "timed out" in health["checks"]["slow_cache"]["detail"]

    failing_extra_app = FastAPI()
    init_service(
        failing_extra_app,
        "extra-fail-api",
        checks={"db": lambda: ProbeResult(name="db", ok=True, detail="ok")},
        health_extra=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        log_level=None,
    )
    with TestClient(failing_extra_app) as client:
        resp = client.get("/health")
        assert resp.status_code == 503
        assert resp.json()["status"] == "unhealthy"
        assert "health_extra:RuntimeError" in resp.json()["reasons"]

    ok_app = FastAPI()
    init_service(
        ok_app,
        "healthy-api",
        checks={"db": lambda: ProbeResult(name="db", ok=True, detail="ok")},
        log_level=None,
    )
    exclude_fn = ok_app._telemetry.get("exclude")
    assert callable(exclude_fn)
    assert exclude_fn({"path": "/livez"}) is True
    assert exclude_fn({"path": "/readyz"}) is True
    assert exclude_fn({"path": "/health"}) is True
    assert exclude_fn({"path": "/api/health"}) is True
    assert exclude_fn({"path": "/api/todos"}) is False

    @ok_app.get("/boom")
    def _boom() -> dict[str, str]:
        raise RuntimeError("unhandled boom")

    with TestClient(ok_app, raise_server_exceptions=False) as client:
        assert client.get("/readyz").status_code == 404
        health_body = client.get("/health").json()
        assert health_body["status"] == "healthy"
        assert health_body["checks"]["db"]["duration_ms"] > 0
        boom_resp = client.get("/boom", headers={"X-Request-ID": "outer-500-rid"})
        assert boom_resp.status_code == 500
        assert boom_resp.headers["X-Request-ID"] == "outer-500-rid"


async def test_sse_response_ok_429_503_midstream_and_custom_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-sse-secret-999")
    closed = {"n": 0}

    class UsageLimitExceeded(Exception):
        pass

    async def _ok_chunks():
        yield "hello "
        yield "world"

    async def _fail_limit():
        raise UsageLimitExceeded("limit exceeded")
        yield "never"

    async def _fail_secret():
        raise RuntimeError("upstream failed Bearer sk-sse-secret-999")
        yield "never"

    async def _fail_midstream():
        try:
            yield "hello "
            raise RuntimeError("midstream failure")
        finally:
            closed["n"] += 1

    def _custom_error(exc: BaseException) -> tuple[int, str, str]:
        return 502, "custom_err", f"scrubbed:{type(exc).__name__}"

    app = FastAPI()

    @app.get("/sse-ok")
    async def _sse_ok():
        return await sse_response(
            _ok_chunks(),
            meta={"model": "m"},
            done=lambda: {"output_tokens": 2},
        )

    def _limit_error(exc: BaseException) -> tuple[int, str, str]:
        assert isinstance(exc, UsageLimitExceeded)
        return 429, "Usage limit exceeded", type(exc).__name__

    @app.get("/sse-429")
    async def _sse_429():
        return await sse_response(_fail_limit(), meta={"model": "m"}, on_error=_limit_error)

    @app.get("/sse-limit-default")
    async def _sse_limit_default():
        return await sse_response(_fail_limit(), meta={"model": "m"})

    @app.get("/sse-503")
    async def _sse_503():
        return await sse_response(_fail_secret(), meta={"model": "m"})

    @app.get("/sse-mid")
    async def _sse_mid():
        return await sse_response(_fail_midstream(), on_error=_custom_error)

    @app.get("/sse-pre")
    async def _sse_pre():
        return await sse_response(_fail_secret(), on_error=_custom_error)

    with TestClient(app) as client:
        r_ok = client.get("/sse-ok")
        assert r_ok.status_code == 200
        assert (
            "event: meta" in r_ok.text
            and "hello " in r_ok.text
            and "world" in r_ok.text
            and '"output_tokens": 2' in r_ok.text
        )

        r_429 = client.get("/sse-429")
        assert r_429.status_code == 429 and "UsageLimitExceeded" in r_429.text
        # The SDK knows no exception class of another library: the default is 503.
        assert client.get("/sse-limit-default").status_code == 503

        r_503 = client.get("/sse-503")
        assert r_503.status_code == 503 and "sk-sse-secret-999" not in r_503.text

        r_mid = client.get("/sse-mid")
        assert "event: error" in r_mid.text and "scrubbed:RuntimeError" in r_mid.text
        assert closed["n"] == 1

        r_pre = client.get("/sse-pre")
        assert r_pre.status_code == 502 and r_pre.json()["detail"] == "scrubbed:RuntimeError"


def test_health_result_is_cached_and_shared_with_the_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    calls = {"check": 0, "extra": 0}

    def _count() -> bool:
        calls["check"] += 1
        return True

    async def _extra() -> dict[str, Any]:
        calls["extra"] += 1
        return {"nested": {"n": calls["extra"]}}

    for bad in (-1, float("nan"), float("inf"), True, "5"):
        with pytest.raises(ValueError, match="cache_seconds"):
            init_service(FastAPI(), "bad-cache", cache_seconds=bad, log_level=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="duplicate check name 'db'"):
        init_service(FastAPI(), "dup", checks={"db": _count, " db ": _count}, log_level=None)

    app = FastAPI()
    init_service(
        app,
        "cache-api",
        checks={"count": _count},
        health_extra=_extra,
        cache_seconds=60.0,
        log_level=None,
    )

    @app.get("/api/status")
    async def _status() -> dict[str, Any]:
        code, body = await app.state.health_report()
        keys = sorted(body)
        body["checks"]["count"]["detail"] = "changed by the caller"
        body["nested"]["n"] = -1
        return {"code": code, "keys": keys}

    with TestClient(app) as client:
        for _ in range(10):
            assert client.get("/health").status_code == 200
        # The application gets the status code and the body of /health.
        status = client.get("/api/status").json()
        assert status == {"code": 200, "keys": sorted(client.get("/health").json())}
        # Ten requests and one route of the application: one run of the check and the extra.
        assert calls == {"check": 1, "extra": 1}
        # A caller that changes its copy does not change the cached result.
        body = client.get("/health").json()
        assert body["checks"]["count"]["detail"] == "ok"
        assert body["nested"] == {"n": 1}
        assert {"service", "version", "git_sha", "status", "checks", "reasons"} <= set(body)
        assert client.get("/readyz").status_code == 404
    # A second event loop serves the same result.
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert calls == {"check": 1, "extra": 1}

    for cache_seconds, pause, runs in ((0.2, 0.25, 2), (0, 0.0, 2), (60.0, 0.0, 1)):
        calls["check"] = 0
        other = FastAPI()
        init_service(
            other,
            "other-api",
            checks={"count": _count},
            cache_seconds=cache_seconds,
            log_level=None,
        )
        with TestClient(other) as client:
            assert client.get("/health").status_code == 200
            time.sleep(pause)
            assert client.get("/health").status_code == 200
        assert calls["check"] == runs, cache_seconds


async def test_callers_at_the_same_time_share_one_run_of_a_sync_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    calls = {"check": 0, "extra": 0}

    def _slow() -> bool:
        calls["check"] += 1
        time.sleep(0.2)
        return True

    def _slow_extra() -> dict[str, Any]:
        calls["extra"] += 1
        time.sleep(0.2)
        return {"extra": True}

    # No cache: each caller evaluates, and the callers share the thread of each function.
    app = FastAPI()
    init_service(
        app,
        "share-api",
        checks={"slow": _slow},
        health_extra=_slow_extra,
        cache_seconds=0,
        log_level=None,
    )
    results = await asyncio.gather(*(app.state.health_report() for _ in range(5)))
    assert [(code, body["checks"]["slow"]["ok"], body["extra"]) for code, body in results] == [
        (200, True, True)
    ] * 5
    assert calls == {"check": 1, "extra": 1}

    # A sync check that returns a coroutine: the callers share one evaluation.
    awaited = {"n": 0}

    async def _answer() -> bool:
        awaited["n"] += 1
        await asyncio.sleep(0.1)
        return True

    def _returns_coroutine() -> Any:
        time.sleep(0.1)
        return _answer()

    wrapped = FastAPI()
    init_service(
        wrapped, "wrapped-api", checks={"db": _returns_coroutine}, cache_seconds=0, log_level=None
    )
    results = await asyncio.gather(*(wrapped.state.health_report() for _ in range(3)))
    assert [(code, body["reasons"]) for code, body in results] == [(200, [])] * 3
    assert awaited["n"] == 1

    # A caller that comes late into an evaluation gets its result: no new time.
    def _too_slow() -> bool:
        time.sleep(0.3)
        return True

    slow = FastAPI()
    init_service(
        slow,
        "slow-api",
        checks={"db": _too_slow},
        check_timeout_seconds=0.2,
        cache_seconds=0,
        log_level=None,
    )

    async def _late() -> tuple[int, dict[str, Any]]:
        await asyncio.sleep(0.02)
        return await slow.state.health_report()

    results = await asyncio.gather(slow.state.health_report(), _late())
    assert [(code, body["reasons"]) for code, body in results] == [
        (503, ["db: probe timed out after 0.2s"])
    ] * 2

    # A returned coroutine that does not end is cancelled at the timeout. The next
    # evaluation runs the check again.
    cancelled = {"n": 0}

    async def _hang() -> bool:
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            cancelled["n"] += 1
            raise
        return True

    hanging = FastAPI()
    init_service(
        hanging,
        "hang-api",
        checks={"db": lambda: _hang()},
        check_timeout_seconds=0.2,
        cache_seconds=0,
        log_level=None,
    )
    for expected in (1, 2):
        code, body = await hanging.state.health_report()
        assert (code, body["reasons"]) == (503, ["db: probe timed out after 0.2s"])
        assert cancelled["n"] == expected

    # A health_extra that does not end is cancelled at the timeout.
    async def _extra_hangs() -> dict[str, Any]:
        await asyncio.sleep(100)
        return {}

    extra_app = FastAPI()
    init_service(
        extra_app,
        "extra-hang-api",
        health_extra=_extra_hangs,
        check_timeout_seconds=0.2,
        cache_seconds=0,
        log_level=None,
    )
    code, body = await asyncio.wait_for(extra_app.state.health_report(), timeout=5)
    assert (code, body["reasons"]) == (503, ["health_extra:TimeoutError"])

    # The caller that runs the checks is cancelled: the caller that waits gets the result.
    calls["check"] = 0
    cached = FastAPI()
    init_service(cached, "cancel-api", checks={"slow": _slow}, cache_seconds=60.0, log_level=None)
    first = asyncio.create_task(cached.state.health_report())
    await asyncio.sleep(0.05)
    second = asyncio.create_task(cached.state.health_report())
    await asyncio.sleep(0.01)
    first.cancel()
    code, body = await second
    assert (code, body["checks"]["slow"]["ok"]) == (200, True)
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await cached.state.health_report())[0] == 200
    assert calls["check"] == 1


def test_a_probe_that_has_not_returned_gets_no_second_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    calls = {"stuck": 0}
    release = threading.Event()

    def _stuck() -> bool:
        calls["stuck"] += 1
        release.wait(20)
        return True

    app = FastAPI()
    init_service(
        app,
        "stuck-api",
        checks={"stuck": _stuck, "fast": lambda: True},
        check_timeout_seconds=0.3,
        cache_seconds=0,
        log_level=None,
    )
    try:
        with TestClient(app) as client:
            first = client.get("/health").json()["checks"]
            assert "timed out" in first["stuck"]["detail"]
            assert first["fast"]["ok"] is True
            for _ in range(3):
                checks = client.get("/health").json()["checks"]
                assert "ago and has not returned" in checks["stuck"]["detail"]
                assert checks["fast"]["ok"] is True
            assert calls["stuck"] == 1
            assert sum(t.name == "infra2-probe-stuck" for t in threading.enumerate()) == 1

            release.set()
            for _ in range(100):
                checks = client.get("/health").json()["checks"]
                if checks["stuck"]["ok"]:
                    break
                time.sleep(0.02)
            assert checks["stuck"]["ok"] is True
            assert calls["stuck"] == 2
    finally:
        release.set()


def test_serve_port_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update({"app": app, **kw}))
    monkeypatch.setenv("PORT", "9123")
    app = FastAPI()
    serve(app)
    assert captured["port"] == 9123
    assert captured["host"] == "0.0.0.0"
    assert captured["log_config"] is None

    monkeypatch.setenv("PORT", "")
    serve(app)
    assert captured["port"] == 8000

    serve(app, environ={"PORT": "9099"})
    assert captured["port"] == 9099

    with pytest.raises(ValueError, match="between 1 and 65535"):
        serve(app, port=0)


def test_init_service_attaches_fastapi_telemetry_excludes_probes_and_filters_access() -> None:
    class _OkHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        app = FastAPI()
        init_service(
            app,
            "otel-service-test",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "otel-service-test",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=staging,"
                    "infra.service.id=platform/test-svc,"
                    "service.version=4.15.1,"
                    "infra.iac.ref=0123456789abcdef0123456789abcdef01234567"
                ),
            },
            strict_otel=True,
            log_level=logging.INFO,
        )
        providers = app.state.telemetry_providers
        assert app._telemetry["tracer_provider"] is providers.tracer_provider
        assert app._telemetry["meter_provider"] is providers.meter_provider
        assert app._telemetry["logger_provider"] is providers.logger_provider
        assert app._telemetry["auto_configure"] is False

        span_exporter = InMemorySpanExporter()
        providers.tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))

        @app.get("/ping")
        def _ping() -> dict[str, bool]:
            return {"ok": True}

        with TestClient(app) as client:
            assert client.get("/livez").status_code == 200
            assert client.get("/health").status_code == 200
            assert span_exporter.get_finished_spans() == ()

            ping = client.get("/ping", headers={"X-Request-ID": "svc-trace-rid"})
            assert ping.status_code == 200
            assert ping.headers["X-Request-ID"] == "svc-trace-rid"
            finished = span_exporter.get_finished_spans()
            assert any("/ping" in s.name for s in finished)
            assert any(
                dict(s.attributes or {}).get("request_id") == "svc-trace-rid" for s in finished
            )
            assert providers.force_flush() is True

        access_logger = logging.getLogger("uvicorn.access")
        probe_rec = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1", "GET", "/health", "1.1", 200),
            None,
        )
        api_rec = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1", "GET", "/ping", "1.1", 200),
            None,
        )
        assert access_logger.filter(probe_rec) is False
        assert bool(access_logger.filter(api_rec)) is True
    finally:
        srv.shutdown()
        srv.server_close()
