"""Black-box tests for `infra2_sdk.service`: FastAPI init, SSE responses, and serve."""

from __future__ import annotations

import logging
import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace as otel_trace

from infra2_sdk.config import EnvironmentField, EnvironmentManifest
from infra2_sdk.service import init_service, serve, sse_response
from infra2_sdk.telemetry import ProbeResult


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
        ready = client.get("/readyz", headers={"X-Request-ID": "req-abc-123"})
        assert ready.status_code == 503
        assert ready.headers["X-Request-ID"] == "req-abc-123"
        assert any("postgres" in reason for reason in ready.json()["reasons"])

        health = client.get("/health").json()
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
    with TestClient(ok_app) as client:
        assert client.get("/readyz").status_code == 200
        health_body = client.get("/health").json()
        assert health_body["status"] == "healthy"
        assert health_body["checks"]["db"]["duration_ms"] > 0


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

    @app.get("/sse-429")
    async def _sse_429():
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

        r_503 = client.get("/sse-503")
        assert r_503.status_code == 503 and "sk-sse-secret-999" not in r_503.text

        r_mid = client.get("/sse-mid")
        assert "event: error" in r_mid.text and "scrubbed:RuntimeError" in r_mid.text
        assert closed["n"] == 1

        r_pre = client.get("/sse-pre")
        assert r_pre.status_code == 502 and r_pre.json()["detail"] == "scrubbed:RuntimeError"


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

    with pytest.raises(ValueError, match="between 1 and 65535"):
        serve(app, port=0)
    assert otel_trace.get_current_span() is not None
