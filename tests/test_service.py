"""Black-box tests for `infra2_sdk.service`: FastAPI init, SSE responses, and serve."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from opentelemetry import trace

from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.service import (
    CheckDetail,
    HealthResponse,
    HealthVerdict,
    ProbeResult,
    init_service,
    serve,
    sse_response,
)
from infra2_sdk.telemetry import redact


def test_probe_result_contract_validation() -> None:
    ok_res = ProbeResult(name="redis", ok=True, detail="ok", duration_ms=1.5)
    assert ok_res.to_dict() == {"name": "redis", "ok": True, "detail": "ok", "duration_ms": 1.5}
    with pytest.raises(ValueError, match="probe name"):
        ProbeResult(name="   ", ok=True)
    with pytest.raises(ValueError, match="duration_ms"):
        ProbeResult(name="redis", ok=True, duration_ms=-1.0)
    with pytest.raises(ValueError, match="duration_ms"):
        ProbeResult(name="redis", ok=True, duration_ms=float("nan"))


@dataclass
class _Holder:
    engine: Any


@dataclass
class _Build:
    sha: str


def test_health_extra_values_are_encoded_and_an_unencodable_one_degrades_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    built_at = datetime(2026, 12, 17, 8, 30, tzinfo=UTC)
    encodable = FastAPI()
    init_service(
        encodable,
        "extra-datetime-api",
        health_extra=lambda: {
            "built_at": built_at,
            "ratio": 0.5,
            "levels": (1, 2),
            "nested": {"when": built_at},
            "build": _Build(sha="abc123"),
        },
        log_level=None,
    )
    with TestClient(encodable) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "healthy"
        assert datetime.fromisoformat(body["built_at"]) == built_at
        assert datetime.fromisoformat(body["nested"]["when"]) == built_at
        assert body["ratio"] == 0.5 and body["levels"] == [1, 2]
        assert body["build"] == {"sha": "abc123"}

    class _Engine:
        def __init__(self) -> None:
            self._token = "ghs_engineSecret1234"

    for label, bad_extra in (
        ("object", {"handle": object()}),
        ("engine", {"engine": _Engine()}),
        ("holder", {"holder": [_Holder(engine=_Engine())]}),
        ("function", {"fn": lambda: 1}),
        ("nan", {"ratio": float("nan")}),
        ("surrogate", {"text": "\ud800"}),
    ):
        broken = FastAPI()
        init_service(
            broken, f"extra-{label}-api", health_extra=lambda e=bad_extra: e, log_level=None
        )
        with TestClient(broken) as client:
            resp = client.get("/health")
            assert resp.status_code == 200, label
            body = resp.json()
            assert body["status"] == "degraded", label
            assert "health_extra: failed" in body["reasons"], label
            assert not {"handle", "engine", "holder", "fn", "ratio", "text"} & body.keys(), label
            assert "engineSecret" not in resp.text, label


def test_init_service_registers_each_declared_variable_for_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://api.partner.example/v2"
    monkeypatch.setenv("UPSTREAM_API_URL", url)
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [{"field": "upstream", "env": "UPSTREAM_API_URL", "empty_ok": True}],
        }
    )
    init_service(FastAPI(), "declared-api", manifest=manifest, log_level=None)
    assert redact(f"to {url}") == "to [REDACTED:UPSTREAM_API_URL]"


def test_init_service_checks_timeouts_redaction_and_health_extra(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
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
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [
                {
                    "field": "db",
                    "env": "DATABASE_URL",
                    "sensitive": True,
                    "required": True,
                }
            ],
        }
    )

    def _failing_db() -> ProbeResult:
        raise RuntimeError("failed connecting to postgres://app:dbsecret99@db:5432/app")

    def _failing_probe_result() -> ProbeResult:
        return ProbeResult(
            name="graph",
            ok=False,
            detail="OperationalError: host platform-pg:5432 table public.users",
        )

    def _slow_cache() -> bool:
        time.sleep(0.25)
        return True

    init_service(
        app,
        "orders-api",
        manifest=manifest,
        checks={
            "postgres": _failing_db,
            "graph": _failing_probe_result,
            "slow_cache": _slow_cache,
        },
        health_extra=lambda: {"custom_flag": True},
        check_timeout_seconds=0.05,
        log_level=logging.INFO,
    )

    with pytest.raises(RuntimeError, match="already called"):
        init_service(app, "orders-api")

    with caplog.at_level(logging.WARNING, logger="infra2_sdk.service"), TestClient(app) as client:
        # There is no /livez route; /health answers 200 even when degraded.
        assert client.get("/livez").status_code == 404
        degraded = client.get("/health", headers={"X-Request-ID": "req-abc-123"})
        assert degraded.status_code == 200
        assert degraded.headers["X-Request-ID"] == "req-abc-123"

        health = degraded.json()
        assert health["status"] == "degraded"
        assert health["custom_flag"] is True
        assert health["checks"]["postgres"]["ok"] is False
        assert health["checks"]["postgres"]["detail"] == "failed"
        assert health["checks"]["graph"]["ok"] is False
        assert health["checks"]["graph"]["detail"] == "failed"
        assert health["checks"]["slow_cache"]["ok"] is False
        assert health["checks"]["slow_cache"]["detail"] == "timeout"
        assert health["reasons"] == [
            "graph: failed",
            "postgres: failed",
            "slow_cache: timeout",
        ]
        assert "dbsecret99" not in degraded.text
        assert "platform-pg" not in degraded.text
        assert "public.users" not in degraded.text

    warning_text = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "infra2_sdk.service"
    )
    assert "platform-pg:5432" in warning_text and "dbsecret99" not in warning_text

    code, detailed = asyncio.run(app.state.health_report(include_details=True))
    assert code == 200
    assert "platform-pg:5432" in detailed["checks"]["graph"]["detail"]
    assert "timed out" in detailed["checks"]["slow_cache"]["detail"]
    assert "dbsecret99" not in detailed["checks"]["postgres"]["detail"]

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
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert "health_extra: failed" in body["reasons"]
        assert "health_extra_error" not in body
        assert "RuntimeError" not in resp.text

    ok_app = FastAPI()
    init_service(
        ok_app,
        "healthy-api",
        checks={"db": lambda: ProbeResult(name="db", ok=True, detail="ok")},
        log_level=None,
    )
    exclude_fn = ok_app._telemetry.get("exclude")
    assert callable(exclude_fn)
    assert exclude_fn({"path": "/livez"}) is False
    assert exclude_fn({"path": "/readyz"}) is False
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
        api_health_resp = client.get("/api/health")
        assert api_health_resp.status_code == 200
        assert api_health_resp.json()["status"] == "healthy"
        assert "/api/health" not in ok_app.openapi()["paths"]
        boom_resp = client.get("/boom", headers={"X-Request-ID": "outer-500-rid"})
        assert boom_resp.status_code == 500
        assert boom_resp.headers["X-Request-ID"] == "outer-500-rid"

    custom_app = FastAPI()

    @custom_app.get("/api/health")
    def _custom_api_health() -> dict[str, str]:
        return {"custom": "route"}

    init_service(custom_app, "custom-api-health", log_level=None)
    with TestClient(custom_app) as client:
        assert client.get("/health").json()["status"] == "healthy"
        assert client.get("/api/health").json() == {"custom": "route"}
    assert [getattr(r, "path", None) for r in custom_app.routes].count("/api/health") == 1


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
    assert [(code, body["reasons"]) for code, body in results] == [(200, ["db: timeout"])] * 2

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
        assert (code, body["reasons"]) == (200, ["db: timeout"])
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
    assert (code, body["reasons"]) == (200, ["health_extra: timeout"])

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
            assert first["stuck"]["detail"] == "timeout"
            assert first["fast"]["ok"] is True
            for _ in range(3):
                checks = client.get("/health").json()["checks"]
                assert checks["stuck"]["detail"] == "in_progress"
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


def test_init_service_exports_requests_excludes_probes_and_filters_access(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.version=4.15.1")
    app = FastAPI(telemetry={"exclude": lambda scope: scope["path"] == "/quiet"})
    init_service(app, "otel-service-test", log_level=logging.INFO)

    @app.get("/ping")
    def _ping() -> dict[str, bool]:
        logging.getLogger("t").info("in the request")
        return {"ok": True}

    @app.get("/quiet")
    def _quiet() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/health").json()["version"] == "4.15.1"
        # The exclude function of the application stays.
        assert client.get("/quiet").status_code == 200
        ping = client.get("/ping", headers={"X-Request-ID": "svc-trace-rid"})
        assert ping.status_code == 200
        assert ping.headers["X-Request-ID"] == "svc-trace-rid"
        assert collector.bodies == {"traces": [], "metrics": [], "logs": []}
    # The shutdown of the application sends the buffered telemetry.
    assert collector.resource()["service.name"] == "otel-service-test"
    spans = collector.spans()
    assert any("/ping" in name for name in spans)
    assert not any(path in name for name in spans for path in ("/health", "/quiet"))
    request_ids = {a.value.string_value for s in spans.values() for a in s.attributes}
    assert "svc-trace-rid" in request_ids
    (record,) = [r for r in collector.logs() if r.body.string_value == "in the request"]
    assert record.trace_id in {span.trace_id for span in spans.values()}
    assert "process.uptime" in collector.metric_names()

    access_logger = logging.getLogger("uvicorn.access")

    def _access(path: str) -> logging.LogRecord:
        args = ("127.0.0.1", "GET", path, "1.1", 200)
        line = '%s - "%s %s HTTP/%s" %d'
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, line, args, None)

    assert access_logger.filter(_access("/health")) is False
    assert bool(access_logger.filter(_access("/ping"))) is True


def test_init_service_keeps_fastapi_from_adding_exporters(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FastAPI would add its own exporters: each span twice, one copy not redacted."""
    secret = "-".join(("svc", "secret", "4417"))
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("CUSTOM_TOKEN", secret)
    app = FastAPI()
    init_service(app, "auto-off", log_level=logging.INFO)

    @app.get("/work")
    def _work() -> dict[str, bool]:
        with trace.get_tracer("t").start_as_current_span("inner") as span:
            span.set_attribute("sql", f"pw {secret}")
        logging.getLogger("t").info("did work")
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/work").status_code == 200
    counts = collector.span_counts()
    assert counts["inner"] == 1
    assert sum(n for name, n in counts.items() if "/work" in name) == 1
    assert [r.body.string_value for r in collector.logs()].count("did work") == 1
    assert not any(secret.encode() in b for bodies in collector.bodies.values() for b in bodies)


def test_a_check_waits_2_s_by_default() -> None:
    """A container check has a few seconds: one slow dependency does not use them all."""
    app = FastAPI()
    init_service(app, "default-timeout", checks={"slow": lambda: time.sleep(3)}, log_level=None)
    started = time.monotonic()
    with TestClient(app) as client:
        answer = client.get("/health")
    assert answer.status_code == 200
    assert answer.json()["status"] == "degraded"
    assert answer.json()["checks"]["slow"]["detail"] == "timeout"
    assert time.monotonic() - started < 2.9


def test_init_service_mounts_hidden_probe_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    api_health_app = FastAPI()
    init_service(
        api_health_app,
        "dual-health-app",
        checks={"db": lambda: True},
        log_level=None,
    )
    schema = api_health_app.openapi()
    assert "/health" in schema["paths"]
    assert "/api/health" not in schema["paths"]

    exclude_fn = api_health_app._telemetry.get("exclude")
    assert callable(exclude_fn)
    assert exclude_fn({"path": "/api/health"}) is True

    with TestClient(api_health_app) as client:
        r_health = client.get("/health", headers={"X-Request-ID": "rid-h"})
        r_api = client.get("/api/health", headers={"X-Request-ID": "rid-ah"})
        assert r_health.status_code == 200 and r_api.status_code == 200
        assert r_health.headers["X-Request-ID"] == "rid-h"
        assert r_api.headers["X-Request-ID"] == "rid-ah"
        assert r_health.json() == r_api.json()
        assert r_api.json()["status"] == "healthy"
        assert r_api.json()["checks"]["db"]["ok"] is True

    # OpenAPI HealthResponse schema exposes optional image_digest, populated when IMAGE_DIGEST set.
    digest_props = api_health_app.openapi()["components"]["schemas"]["HealthResponse"]["properties"]
    assert "image_digest" in digest_props
    monkeypatch.setenv("IMAGE_DIGEST", "sha256:" + "a" * 64)
    digest_app = FastAPI()
    init_service(digest_app, "digest-app", log_level=None)
    with TestClient(digest_app) as client:
        assert client.get("/health").json()["image_digest"] == "sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("app_limit", "route_limit", "accepted"),
    [(None, None, False), (3 * 1024 * 1024, None, True), (None, 3 * 1024 * 1024, True)],
    ids=["default", "set on the application", "set on the route"],
)
def test_a_request_body_is_bounded_and_the_app_sets_its_own_limit(
    app_limit, route_limit, accepted
) -> None:
    """FastAPI reads a body before it asks who sends it, so an App with no limit of its own
    gets one; the framework's own setting is how it takes more."""
    app = FastAPI(max_body_size=app_limit)
    seen: list[int] = []

    @app.post("/upload", max_body_size=route_limit)
    def upload(body: dict[str, str]) -> dict[str, int]:
        seen.append(len(body["data"]))
        return {"size": seen[-1]}

    init_service(app, "bounded-api", log_level=None)
    data = "x" * (2 * 1024 * 1024)
    with TestClient(app) as client:
        assert client.post("/upload", json={"data": "small"}).status_code == 200
        answer = client.post("/upload", json={"data": data})
        chunked = client.post(
            "/upload",
            content=iter([b'{"data": "', data.encode(), b'"}']),
            headers={"content-type": "application/json"},
        )
    for response in (answer, chunked):
        assert response.status_code == (200 if accepted else 413), response.text
    assert seen == ([5, len(data), len(data)] if accepted else [5])


def test_a_middleware_that_reads_a_body_is_bounded_too() -> None:
    """``init_service`` cannot know what an App adds after it: the bound is outside that."""
    app = FastAPI()
    held: list[int] = []

    @app.post("/upload")
    def upload() -> dict[str, str]:
        return {}

    init_service(app, "bounded-api", log_level=None)

    @app.middleware("http")
    async def reads(request: Any, call_next: Any) -> Any:
        held.append(len(await request.body()))
        return await call_next(request)

    with TestClient(app) as client:
        chunks = iter([b"x" * 1024 * 1024] * 8)
        assert client.post("/upload", content=chunks).status_code == 413
        assert client.post("/upload", content=b"x" * (2 * 1024 * 1024)).status_code == 413
    assert held == []


def test_the_limit_of_the_application_holds_for_a_mounted_app_and_a_plain_route() -> None:
    app, inner = FastAPI(max_body_size=3 * 1024 * 1024), FastAPI()

    async def size(request: Request) -> JSONResponse:
        return JSONResponse({"size": len(await request.body())})

    inner.add_route("/upload", size, methods=["POST"])
    app.add_route("/plain", size, methods=["POST"])
    app.mount("/inner", inner)
    init_service(app, "bounded-api", log_level=None)
    with TestClient(app) as client:
        for path in ("/plain", "/inner/upload"):
            assert client.post(path, content=b"x" * (2 * 1024 * 1024)).status_code == 200, path
            assert client.post(path, content=b"x" * (4 * 1024 * 1024)).status_code == 413, path


def test_oversize_request_exports_no_error_record_while_real_crash_exports_error() -> None:
    """FastAPI's native AppBodyLimitMiddleware keeps 413 control-flow inside
    ExceptionTelemetryMiddleware, so oversize requests export no ERROR record while real
    unhandled exceptions still do."""
    from opentelemetry import _logs
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode

    log_exporter = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider()
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    _logs.set_logger_provider(logger_provider)

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    trace.set_tracer_provider(tracer_provider)

    app = FastAPI()

    @app.post("/upload")
    def upload(body: dict[str, str]) -> dict[str, int]:
        return {"size": len(body["data"])}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("boom")

    init_service(app, "bounded-telemetry-api", log_level=None)
    with TestClient(app, raise_server_exceptions=False) as client:
        r_content_length = client.post(
            "/upload",
            content=b'{"data": "' + b"x" * (2 * 1024 * 1024) + b'"}',
            headers={"content-type": "application/json"},
        )
        r_chunked = client.post(
            "/upload",
            content=iter([b'{"data": "', b"x" * (2 * 1024 * 1024), b'"}']),
            headers={"content-type": "application/json"},
        )
        assert r_content_length.status_code == 413
        assert r_chunked.status_code == 413

        logs_after_413 = list(log_exporter.get_finished_logs())
        spans_after_413 = list(span_exporter.get_finished_spans())
        error_logs_413 = [rec for rec in logs_after_413 if rec.log_record.severity_text == "ERROR"]
        assert error_logs_413 == []
        assert not any(
            "_RequestBodyLimitResponseSent" in repr(rec.log_record.attributes or {})
            for rec in logs_after_413
        )
        assert not any(span.status.status_code is StatusCode.ERROR for span in spans_after_413)
        assert not any(
            "_RequestBodyLimitResponseSent" in event.name
            or "_RequestBodyLimitResponseSent" in repr(event.attributes or {})
            for span in spans_after_413
            for event in (span.events or ())
        )

        r_boom = client.get("/boom")
        assert r_boom.status_code == 500

    all_logs = list(log_exporter.get_finished_logs())
    crash_logs = [
        rec
        for rec in all_logs
        if rec.log_record.severity_text == "ERROR"
        and (rec.log_record.attributes or {}).get("exception.type") == "RuntimeError"
    ]
    assert len(crash_logs) == 1
    assert any(
        span.name == "GET /boom"
        and span.status.status_code is StatusCode.ERROR
        and (span.attributes or {}).get("error.type") == "RuntimeError"
        for span in span_exporter.get_finished_spans()
    )


def test_oversize_request_to_mounted_sub_app_exports_no_error_record() -> None:
    """Mounted FastAPI sub-apps must not export Starlette's 413 control-flow signal as ERROR,
    whether mounted before or after ``init_service``, while real crashes still export ERROR."""
    from opentelemetry import _logs
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode

    log_exporter = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider()
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    _logs.set_logger_provider(logger_provider)

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    trace.set_tracer_provider(tracer_provider)

    app = FastAPI()
    sub = FastAPI()
    after_sub = FastAPI()

    @sub.post("/body")
    def sub_body() -> dict[str, bool]:
        return {"ok": True}

    @sub.get("/boom")
    def sub_boom() -> None:
        raise RuntimeError("sub-boom")

    @after_sub.post("/body")
    def after_body() -> dict[str, bool]:
        return {"ok": True}

    app.mount("/sub", sub)
    init_service(app, "mounted-telemetry-api", log_level=None)
    app.mount("/after", after_sub)

    oversize = b"x" * (2 * 1024 * 1024)
    with TestClient(app, raise_server_exceptions=False) as client:
        for path in ("/sub/body", "/after/body"):
            resp = client.post(path, content=oversize)
            assert resp.status_code == 413, (path, resp.status_code)

        logs_413 = list(log_exporter.get_finished_logs())
        spans_413 = list(span_exporter.get_finished_spans())
        assert [
            rec for rec in logs_413 if "exception.type" in (rec.log_record.attributes or {})
        ] == []
        assert [rec for rec in logs_413 if rec.log_record.severity_text == "ERROR"] == []
        assert not any(span.status.status_code is StatusCode.ERROR for span in spans_413)

        r_boom = client.get("/sub/boom")
        assert r_boom.status_code == 500

    crash_logs = [
        rec
        for rec in log_exporter.get_finished_logs()
        if rec.log_record.severity_text == "ERROR"
        and (rec.log_record.attributes or {}).get("exception.type") == "RuntimeError"
    ]
    assert len(crash_logs) == 1


def test_critical_health_verdicts_and_backward_compatible_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")

    # Old health bodies without `critical` parse cleanly with critical=False.
    old_body = {
        "status": "degraded",
        "service": "orders-api",
        "version": "1.0.0",
        "git_sha": "abc1234",
        "checks": {
            "postgres": {"ok": False, "detail": "failed", "duration_ms": 1.2},
            "cache": {"ok": True, "detail": "ok", "duration_ms": 0.4},
        },
        "reasons": ["postgres: failed"],
    }
    parsed_old = HealthResponse.model_validate(old_body)
    assert isinstance(parsed_old.checks["postgres"], CheckDetail)
    assert parsed_old.checks["postgres"].critical is False
    assert parsed_old.checks["cache"].critical is False
    assert parsed_old.critical_failures() == ()

    # Validation rejects non-collection, blank, or unknown critical check names.
    with pytest.raises(TypeError, match="collection"):
        init_service(
            FastAPI(),
            "bad-crit-str",
            checks={"db": lambda: True},
            critical_checks="db",  # type: ignore[arg-type]
            log_level=None,
        )
    with pytest.raises(ValueError, match="blank"):
        init_service(
            FastAPI(),
            "bad-crit-blank",
            checks={"db": lambda: True},
            critical_checks=("  ",),
            log_level=None,
        )
    with pytest.raises(ValueError, match="not in checks"):
        init_service(
            FastAPI(),
            "bad-crit-unknown",
            checks={"db": lambda: True},
            critical_checks=("missing",),
            log_level=None,
        )

    # Failing critical verdict parses as a critical failure; failing non-critical does not.
    app = FastAPI()
    init_service(
        app,
        "crit-api",
        checks={
            "postgres": lambda: False,
            "redis": lambda: False,
            "s3": lambda: True,
        },
        critical_checks=("postgres", "s3"),
        log_level=None,
    )
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        parsed = HealthResponse.model_validate(body)
        assert parsed.status == "degraded"
        assert parsed.checks["postgres"].critical is True
        assert parsed.checks["postgres"].ok is False
        assert parsed.checks["redis"].critical is False
        assert parsed.checks["redis"].ok is False
        assert parsed.checks["s3"].critical is True
        assert parsed.checks["s3"].ok is True
        assert parsed.critical_failures() == ("postgres",)

    # Passing critical verdict with failing non-critical verdict yields no critical failure.
    non_crit_app = FastAPI()
    init_service(
        non_crit_app,
        "non-crit-api",
        checks={
            "postgres": lambda: True,
            "redis": lambda: False,
        },
        critical_checks=("postgres",),
        log_level=None,
    )
    with TestClient(non_crit_app) as client:
        parsed = HealthResponse.model_validate(client.get("/health").json())
        assert parsed.status == "degraded"
        assert parsed.checks["postgres"].critical is True
        assert parsed.checks["redis"].critical is False
        assert parsed.critical_failures() == ()


def test_critical_failures_cover_non_probe_verdicts() -> None:
    base_body: dict[str, Any] = {
        "status": "healthy",
        "service": "truealpha",
        "version": "1.0.0",
        "git_sha": "abc1234",
        "checks": {
            "postgres": {"ok": True, "detail": "ok", "duration_ms": 1.0, "critical": True},
        },
        "reasons": [],
    }

    # SDK-owned verdicts list: critical+None and critical+False fail;
    # critical+True and non-critical+False are excluded.
    verdicts_body = {
        **base_body,
        "verdicts": [
            {"name": "v_null_crit", "ok": None, "critical": True, "summary": "missing run"},
            {"name": "v_false_crit", "ok": False, "critical": True},
            {"name": "v_true_crit", "ok": True, "critical": True},
            {"name": "v_false_noncrit", "ok": False, "critical": False},
        ],
    }
    parsed_verdicts = HealthResponse.model_validate(verdicts_body)
    assert all(isinstance(v, HealthVerdict) for v in parsed_verdicts.verdicts)
    assert parsed_verdicts.critical_failures() == ("v_false_crit", "v_null_crit")

    # Unknown extra fields still validate cleanly and are ignored by critical_failures().
    extra_body = {**base_body, "extra_info": "unknown"}
    parsed_extra = HealthResponse.model_validate(extra_body)
    assert parsed_extra.critical_failures() == ()


@pytest.mark.parametrize("bad_ok", [False, None])
def test_critical_verdict_degrades_health_and_non_critical_does_not(
    monkeypatch: pytest.MonkeyPatch, bad_ok: bool | None
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local_dev")

    crit_app = FastAPI()
    init_service(
        crit_app,
        "verdict-crit-api",
        checks={"db": lambda: True},
        health_extra=lambda: {
            "verdicts": [HealthVerdict(name="nightly", ok=bad_ok, critical=True)]
        },
        log_level=None,
    )
    with TestClient(crit_app) as client:
        for path in ("/health", "/api/health"):
            resp = client.get(path)
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "degraded"
            assert "verdict nightly: failed" in body["reasons"]
            assert HealthResponse.model_validate(body).critical_failures() == ("nightly",)

    noncrit_app = FastAPI()
    init_service(
        noncrit_app,
        "verdict-noncrit-api",
        checks={"db": lambda: True},
        health_extra=lambda: {
            "verdicts": [
                HealthVerdict(name="optional_llm", ok=None, critical=False),
                HealthVerdict(name="opt_false", ok=False, critical=False),
            ]
        },
        log_level=None,
    )
    with TestClient(noncrit_app) as client:
        for path in ("/health", "/api/health"):
            resp = client.get(path)
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "healthy"
            assert body["reasons"] == []


def test_delivery_poll_fails_on_failing_critical_verdict_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib
    import io
    import json
    import runpy
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    responses: dict[str, dict[str, Any]] = {
        "/crit/health": {
            "status": "healthy",
            "verdicts": [{"name": "contract", "ok": False, "critical": True}],
        },
        "/noncrit/health": {
            "status": "healthy",
            "verdicts": [{"name": "optional_llm", "ok": False, "critical": False}],
        },
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            payload = responses.get(self.path)
            if payload is None:
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path, expected_code, expected_detail in (
            ("/crit/health", 1, "critical verdict(s) failed: contract"),
            ("/noncrit/health", 0, "ok"),
        ):
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "infra2_sdk.delivery",
                    "poll",
                    "--url",
                    f"http://127.0.0.1:{port}{path}",
                    "--timeout-seconds",
                    "0.5",
                    "--interval-seconds",
                    "0.1",
                ],
            )
            with (
                contextlib.redirect_stdout(stdout_buf),
                contextlib.redirect_stderr(stderr_buf),
                pytest.raises(SystemExit) as exc_info,
            ):
                runpy.run_module("infra2_sdk.delivery", run_name="__main__")
            assert exc_info.value.code == expected_code, stderr_buf.getvalue()
            result = json.loads(stdout_buf.getvalue())
            assert expected_detail in result["detail"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_init_service_maps_store_unavailable_to_503_with_redacted_log(caplog) -> None:
    import socket

    import botocore.exceptions
    import psycopg
    import redis.exceptions
    import sqlalchemy
    import sqlalchemy.exc

    from infra2_sdk.storage import Postgres, S3NotFoundError, S3UnavailableError

    manifest = EnvironmentManifest.from_dict(
        {
            "source": "store-503-test",
            "fields": [{"field": "database_url", "env": "DATABASE_URL", "sensitive": True}],
        }
    )
    app = FastAPI()
    init_service(app, "store-503-api", manifest=manifest, log_level=None)

    # Pick a closed local TCP port so Postgres.async_session() hits a real refused connection.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    stopped_db = Postgres(
        url=f"postgresql://app:pg-top-secret@127.0.0.1:{closed_port}/app",
        connect_timeout=1.0,
    )

    @app.get("/pg-session")
    async def pg_session() -> dict[str, Any]:
        async with stopped_db.async_session() as session:
            await session.execute(sqlalchemy.text("SELECT 1"))
        return {"ok": True}

    @app.get("/pg-direct")
    def pg_direct() -> None:
        raise psycopg.OperationalError(
            "connection failed to postgresql://app:pg-top-secret@db:5432/app\nDETAIL: secret-row"
        )

    @app.get("/redis-down")
    def redis_down() -> None:
        raise redis.exceptions.ConnectionError("redis://:redis-top-secret@redis:6379/0 refused")

    @app.get("/s3-down")
    def s3_down() -> None:
        raise botocore.exceptions.EndpointConnectionError(endpoint_url="http://s3.internal:9000")

    @app.get("/s3-wrapped")
    def s3_wrapped() -> None:
        raise S3UnavailableError("S3 unavailable: secret=s3-top-secret")

    @app.get("/s3-503")
    def s3_503() -> None:
        raise botocore.exceptions.ClientError(
            {"Error": {"Code": "ServiceUnavailable"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
            "GetObject",
        )

    # Counter-examples: must NOT become 503.
    @app.get("/pg-missing-col")
    def pg_missing_col() -> None:
        raise sqlalchemy.exc.ProgrammingError(
            "SELECT missing FROM users", {}, psycopg.errors.UndefinedColumn("missing")
        )

    @app.get("/pg-integrity")
    def pg_integrity() -> None:
        raise sqlalchemy.exc.IntegrityError(
            "INSERT INTO users", {}, psycopg.errors.UniqueViolation("dup")
        )

    @app.get("/pg-stmt-timeout")
    def pg_stmt_timeout() -> None:
        raise sqlalchemy.exc.OperationalError(
            "SELECT pg_sleep(99)", {}, psycopg.errors.QueryCanceled("statement timeout")
        )

    @app.get("/pg-deadlock")
    def pg_deadlock() -> None:
        raise sqlalchemy.exc.OperationalError(
            "UPDATE users", {}, psycopg.errors.DeadlockDetected("deadlock")
        )

    @app.get("/s3-missing-key")
    def s3_missing_key() -> None:
        raise botocore.exceptions.ClientError(
            {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
            "GetObject",
        )

    @app.get("/s3-not-found")
    def s3_not_found() -> None:
        raise S3NotFoundError("no such key")

    @app.get("/redis-auth")
    def redis_auth() -> None:
        raise redis.exceptions.AuthenticationError("invalid password redis-top-secret")

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            for path, expected_detail in (
                ("/pg-session", "postgres_unavailable"),
                ("/pg-direct", "postgres_unavailable"),
                ("/redis-down", "redis_unavailable"),
                ("/s3-down", "s3_unavailable"),
                ("/s3-wrapped", "s3_unavailable"),
                ("/s3-503", "s3_unavailable"),
            ):
                caplog.clear()
                with caplog.at_level(logging.WARNING, logger="infra2_sdk.service"):
                    resp = client.get(path)
                assert resp.status_code == 503, f"{path}: {resp.status_code} {resp.text}"
                assert resp.json() == {"detail": expected_detail}
                warnings = [r for r in caplog.records if r.name == "infra2_sdk.service"]
                assert len(warnings) == 1, f"{path} logged {len(warnings)} warnings"
                msg = warnings[0].getMessage()
                assert "pg-top-secret" not in msg
                assert "redis-top-secret" not in msg
                assert "s3-top-secret" not in msg
                assert "secret-row" not in msg

            for path in (
                "/pg-missing-col",
                "/pg-integrity",
                "/pg-stmt-timeout",
                "/pg-deadlock",
                "/s3-missing-key",
                "/s3-not-found",
                "/redis-auth",
            ):
                caplog.clear()
                with caplog.at_level(logging.WARNING, logger="infra2_sdk.service"):
                    resp = client.get(path)
                assert resp.status_code == 500, f"{path}: expected 500, got {resp.status_code}"
                assert not [r for r in caplog.records if r.name == "infra2_sdk.service"]
    finally:
        stopped_db.close()


def test_init_service_store_error_handlers_can_be_disabled_and_respect_app_handlers() -> None:
    import psycopg

    disabled = FastAPI()
    init_service(disabled, "no-store-handlers", log_level=None, store_error_handlers=False)

    @disabled.get("/down")
    def disabled_down() -> None:
        raise psycopg.OperationalError("connection refused")

    with TestClient(disabled, raise_server_exceptions=False) as client:
        assert client.get("/down").status_code == 500

    custom = FastAPI()

    @custom.exception_handler(psycopg.OperationalError)
    async def _custom_pg(_request: Request, _exc: psycopg.OperationalError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "app_custom_pg"})

    seen_500: list[str] = []

    @custom.exception_handler(500)
    async def _custom_500(_request: Request, exc: Exception) -> JSONResponse:
        seen_500.append(type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "app_500"})

    init_service(custom, "custom-handlers", log_level=None)

    @custom.get("/pg-down")
    def custom_pg_down() -> None:
        raise psycopg.OperationalError("connection refused")

    @custom.get("/pg-bug")
    def custom_pg_bug() -> None:
        raise psycopg.errors.UndefinedColumn("missing")

    with TestClient(custom, raise_server_exceptions=False) as client:
        assert client.get("/pg-down").json() == {"detail": "app_custom_pg"}
        resp = client.get("/pg-bug")
        assert resp.status_code == 500
        assert resp.json() == {"detail": "app_500"}
        assert seen_500 == ["UndefinedColumn"]


@pytest.mark.parametrize("register_after_init", [False, True])
def test_init_service_delegates_non_outage_errors_to_app_parent_handler(
    register_after_init: bool,
) -> None:
    import psycopg
    import sqlalchemy.exc

    app = FastAPI()

    async def _sqlalchemy_handler(
        _request: Request, exc: sqlalchemy.exc.SQLAlchemyError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": f"sa:{type(exc).__name__}"})

    if not register_after_init:
        app.add_exception_handler(sqlalchemy.exc.SQLAlchemyError, _sqlalchemy_handler)

    init_service(app, "parent-handler-api", log_level=None)

    if register_after_init:
        app.add_exception_handler(sqlalchemy.exc.SQLAlchemyError, _sqlalchemy_handler)

    @app.get("/pg-programming")
    def pg_programming() -> None:
        raise sqlalchemy.exc.ProgrammingError(
            "SELECT missing FROM users", {}, psycopg.errors.UndefinedColumn("missing")
        )

    @app.get("/pg-stmt-timeout")
    def pg_stmt_timeout() -> None:
        raise sqlalchemy.exc.OperationalError(
            "SELECT pg_sleep(99)", {}, psycopg.errors.QueryCanceled("statement timeout")
        )

    @app.get("/pg-conn-down")
    def pg_conn_down() -> None:
        raise sqlalchemy.exc.OperationalError(
            "SELECT 1", {}, psycopg.OperationalError("connection refused")
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        r_prog = client.get("/pg-programming")
        assert r_prog.status_code == 409
        assert r_prog.json() == {"detail": "sa:ProgrammingError"}

        r_timeout = client.get("/pg-stmt-timeout")
        assert r_timeout.status_code == 409
        assert r_timeout.json() == {"detail": "sa:OperationalError"}

        r_down = client.get("/pg-conn-down")
        assert r_down.status_code == 409
        assert r_down.json() == {"detail": "sa:OperationalError"}


@pytest.mark.parametrize("register_after_init", [False, True])
def test_init_service_app_psycopg_parent_handler_wins_over_store_503(
    register_after_init: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import psycopg

    app = FastAPI()

    async def _psycopg_handler(_request: Request, _exc: psycopg.Error) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "database_unavailable"})

    if not register_after_init:
        app.add_exception_handler(psycopg.Error, _psycopg_handler)

    init_service(app, "psycopg-parent-handler-api", log_level=None)

    if register_after_init:
        app.add_exception_handler(psycopg.Error, _psycopg_handler)

    @app.get("/pg-conn-down")
    def pg_conn_down() -> None:
        raise psycopg.OperationalError("connection refused")

    with (
        TestClient(app, raise_server_exceptions=False) as client,
        caplog.at_level(logging.WARNING, logger="infra2_sdk.service"),
    ):
        resp = client.get("/pg-conn-down")
        assert resp.status_code == 503
        assert resp.json() == {"detail": "database_unavailable"}
        assert not [r for r in caplog.records if r.name == "infra2_sdk.service"]


def test_init_service_store_503_uses_http_exception_handler_not_catchall(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import psycopg
    import sqlalchemy.exc
    from starlette.exceptions import HTTPException as StarletteHTTPException

    app = FastAPI()

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error_id": "service_unavailable",
                "detail": exc.detail,
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(Exception)
    async def _exception_handler(request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "error_id": "internal_error",
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    init_service(app, "wealth-book-style-api", log_level=None)

    @app.get("/pg-conn-down")
    def pg_conn_down() -> None:
        raise psycopg.OperationalError("connection refused postgresql://u:pg-secret-pw@db:5432/app")

    @app.get("/sa-conn-down")
    def sa_conn_down() -> None:
        raise sqlalchemy.exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.OperationalError("connection refused postgresql://u:pg-secret-pw@db:5432/app"),
        )

    @app.get("/pg-undefined-col")
    def pg_undefined_col() -> None:
        raise psycopg.errors.UndefinedColumn("missing")

    @app.get("/sa-undefined-col")
    def sa_undefined_col() -> None:
        raise sqlalchemy.exc.ProgrammingError(
            "SELECT missing FROM users", {}, psycopg.errors.UndefinedColumn("missing")
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        for path in ("/pg-conn-down", "/sa-conn-down"):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="infra2_sdk.service"):
                resp = client.get(path, headers={"X-Request-ID": "rid-outage"})
            assert resp.status_code == 503, f"{path}: {resp.status_code} {resp.text}"
            assert resp.json() == {
                "error_id": "service_unavailable",
                "detail": "postgres_unavailable",
                "request_id": "rid-outage",
            }
            warnings = [r for r in caplog.records if r.name == "infra2_sdk.service"]
            assert len(warnings) == 1, f"{path} logged {len(warnings)} warnings"
            assert "pg-secret-pw" not in warnings[0].getMessage()

        for path in ("/pg-undefined-col", "/sa-undefined-col"):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="infra2_sdk.service"):
                resp = client.get(path, headers={"X-Request-ID": "rid-bug"})
            assert resp.status_code == 500, f"{path}: {resp.status_code} {resp.text}"
            assert resp.json() == {
                "error_id": "internal_error",
                "request_id": "rid-bug",
            }
            assert not [r for r in caplog.records if r.name == "infra2_sdk.service"]

    status_app = FastAPI()

    @status_app.exception_handler(503)
    def _status_503(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(status_code=503, content={"custom_503": exc.detail})

    init_service(status_app, "status-503-api", log_level=None)

    @status_app.get("/down")
    def status_down() -> None:
        raise psycopg.OperationalError("connection refused")

    with TestClient(status_app, raise_server_exceptions=False) as client:
        resp = client.get("/down")
        assert resp.status_code == 503
        assert resp.json() == {"custom_503": "postgres_unavailable"}


def test_serve_proxy_headers_default_untrusted_cidr_star_and_lazy_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    import uvicorn

    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update({"app": app, **kw}))

    def _capture_serve(environ: dict[str, str], **kwargs: Any) -> tuple[Any, list[tuple[str, str]]]:
        captured.clear()
        seen: list[tuple[str, str]] = []

        async def inner(scope: Any, _receive: Any, _send: Any) -> None:
            seen.append((scope.get("scheme", "http"), scope["client"][0]))

        serve(inner, environ=environ, **kwargs)
        return captured["app"], seen

    async def _invoke(
        wrapped: Any,
        seen: list[tuple[str, str]],
        peer: tuple[str, int],
        headers: list[tuple[bytes, bytes]],
    ) -> tuple[str, str]:
        seen.clear()
        scope = {"type": "http", "scheme": "http", "client": peer, "headers": headers}

        async def _recv() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(_msg: Any) -> None:
            return None

        await wrapped(scope, _recv, _send)
        assert len(seen) == 1
        return seen[0]

    # Default unset FORWARDED_ALLOW_IPS matches v4.19.8 ("127.0.0.1,::1") via uvicorn directly.
    _capture_serve({})
    assert captured["forwarded_allow_ips"] == "127.0.0.1,::1"
    assert "proxy_headers" not in captured

    # Explicit empty string trusts NO proxy.
    _capture_serve({"FORWARDED_ALLOW_IPS": ""})
    assert captured["forwarded_allow_ips"] == ""
    assert "proxy_headers" not in captured

    # Static CIDR + literal passed directly to uvicorn (app object untouched).
    sentinel_inner = FastAPI()
    captured.clear()
    serve(sentinel_inner, environ={"FORWARDED_ALLOW_IPS": "10.0.0.0/8, 192.0.2.1"})
    assert captured["app"] is sentinel_inner
    assert captured["forwarded_allow_ips"] == "10.0.0.0/8,192.0.2.1"

    # Wildcard `*` passed directly to uvicorn even alongside hostnames.
    captured.clear()
    serve("pkg:app", environ={"FORWARDED_ALLOW_IPS": "web, *"})
    assert captured["app"] == "pkg:app"
    assert "*" in captured["forwarded_allow_ips"].split(",")

    # proxy_headers=False is forwarded untouched to uvicorn, ignoring FORWARDED_ALLOW_IPS=*.
    captured.clear()
    serve("pkg:app", environ={"FORWARDED_ALLOW_IPS": "*"}, proxy_headers=False)
    assert captured["app"] == "pkg:app"
    assert captured["proxy_headers"] is False
    assert "forwarded_allow_ips" not in captured

    # Lazy short-TTL (2s) DNS hostname resolution updates BOTH scheme and client via uvicorn.
    clock = [100.0]
    dns_answers: list[str | None] = [None]
    dns_calls = [0]

    def _fake_monotonic() -> float:
        return clock[0]

    def _fake_getaddrinfo(host: str, _port: Any, **_kw: Any) -> list[Any]:
        assert host == "web"
        dns_calls[0] += 1
        ip = dns_answers[0]
        if ip is None:
            raise socket.gaierror("name not resolved")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr("infra2_sdk.service.time.monotonic", _fake_monotonic)
    monkeypatch.setattr("infra2_sdk.service.socket.getaddrinfo", _fake_getaddrinfo)

    wrapped, seen = _capture_serve({"FORWARDED_ALLOW_IPS": "web"})
    assert captured["proxy_headers"] is False
    hdrs = [
        (b"x-forwarded-proto", b"https"),
        (b"x-forwarded-for", b"198.51.100.1"),
    ]
    # Unresolved -> host gateway rejected, result cached for 2s.
    assert asyncio.run(_invoke(wrapped, seen, ("172.18.0.1", 4000), hdrs)) == (
        "http",
        "172.18.0.1",
    )
    assert dns_calls[0] == 1
    # Still within 2s TTL -> cache hit.
    dns_answers[0] = "172.18.0.5"
    clock[0] = 101.0
    assert asyncio.run(_invoke(wrapped, seen, ("::ffff:172.18.0.5", 4000), hdrs)) == (
        "http",
        "172.18.0.5",
    )
    assert dns_calls[0] == 1
    # Past 2s TTL -> re-resolves: trusts dual-stack web IP for BOTH scheme and client.
    clock[0] = 103.0
    assert asyncio.run(_invoke(wrapped, seen, ("::ffff:172.18.0.5", 4000), hdrs)) == (
        "https",
        "198.51.100.1",
    )
    assert dns_calls[0] == 2
    assert asyncio.run(_invoke(wrapped, seen, ("172.18.0.1", 4000), hdrs)) == (
        "http",
        "172.18.0.1",
    )
    assert dns_calls[0] == 2

    # Explicit forwarded_allow_ips kwarg overrides env.
    captured.clear()
    sentinel_app = FastAPI()
    serve(sentinel_app, environ={"FORWARDED_ALLOW_IPS": "*"}, forwarded_allow_ips="10.0.0.1")
    assert captured["app"] is sentinel_app
    assert captured["forwarded_allow_ips"] == "10.0.0.1"


def test_serve_real_server_proxy_headers_scheme_import_string_and_defaults(
    tmp_path: Any,
) -> None:
    """Real uvicorn TCP servers verify #671: scheme, import strings, proxy_headers, and default."""
    import os
    import socket
    import subprocess
    import sys

    import httpx

    mod_file = tmp_path / "sample_proxy_app.py"
    mod_file.write_text(
        "from fastapi import FastAPI, Request\n"
        "app = FastAPI()\n"
        "@app.get('/who')\n"
        "def who(request: Request) -> dict[str, str]:\n"
        "    return {\n"
        "        'scheme': request.url.scheme,\n"
        "        'client': request.client.host if request.client else '',\n"
        "    }\n",
        encoding="utf-8",
    )

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    cases: list[tuple[str, str, dict[str, str] | None, str, tuple[str, str]]] = [
        ("unset_default", "app", None, "", ("https", "203.0.113.7")),
        ("empty_untrusted", "app", {"FORWARDED_ALLOW_IPS": ""}, "", ("http", "127.0.0.1")),
        (
            "other_ip_untrusted",
            "app",
            {"FORWARDED_ALLOW_IPS": "192.0.2.1"},
            "",
            ("http", "127.0.0.1"),
        ),
        ("star_enabled", "app", {"FORWARDED_ALLOW_IPS": "*"}, "", ("https", "203.0.113.7")),
        (
            "star_proxy_headers_false",
            "app",
            {"FORWARDED_ALLOW_IPS": "*"},
            ", proxy_headers=False",
            ("http", "127.0.0.1"),
        ),
        (
            "star_proxy_headers_true",
            "app",
            {"FORWARDED_ALLOW_IPS": "*"},
            ", proxy_headers=True",
            ("https", "203.0.113.7"),
        ),
        (
            "import_str_star",
            "str",
            {"FORWARDED_ALLOW_IPS": "*"},
            "",
            ("https", "203.0.113.7"),
        ),
        (
            "import_str_hostname",
            "str",
            {"FORWARDED_ALLOW_IPS": "localhost"},
            "",
            ("https", "203.0.113.7"),
        ),
    ]

    procs: list[tuple[str, int, subprocess.Popen[str], tuple[str, str]]] = []
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"FORWARDED_ALLOW_IPS", "PORT", "OTEL_EXPORTER_OTLP_ENDPOINT"}
    }
    base_env["PYTHONPATH"] = str(tmp_path)
    try:
        for name, target_kind, env_override, extra_kw, expected in cases:
            port = _free_port()
            target = "sample_proxy_app.app" if target_kind == "app" else "'sample_proxy_app:app'"
            code = (
                "import sample_proxy_app\n"
                "from infra2_sdk.service import serve\n"
                f"serve({target}, host='127.0.0.1', port={port}{extra_kw})\n"
            )
            env = dict(base_env)
            if env_override is not None:
                env.update(env_override)
            proc = subprocess.Popen(
                [sys.executable, "-c", code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append((name, port, proc, expected))

        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.7"}
        with httpx.Client(trust_env=False, timeout=2.0) as client:
            for name, port, proc, expected in procs:
                deadline = time.monotonic() + 15.0
                last_err: Exception | None = None
                resp: httpx.Response | None = None
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        out = proc.stdout.read() if proc.stdout else ""
                        raise AssertionError(
                            f"{name} exited early ({proc.returncode}):\n{out[-800:]}"
                        )
                    try:
                        resp = client.get(f"http://127.0.0.1:{port}/who", headers=headers)
                        break
                    except httpx.TransportError as exc:
                        last_err = exc
                        time.sleep(0.05)
                assert resp is not None, f"{name} did not become ready: {last_err}"
                assert resp.status_code == 200, (name, resp.status_code, resp.text)
                body = resp.json()
                assert (body["scheme"], body["client"]) == expected, (name, body, expected)
    finally:
        for _name, _port, proc, _expected in procs:
            if proc.poll() is None:
                proc.terminate()
        for _name, _port, proc, _expected in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
