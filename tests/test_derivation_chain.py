"""End-to-end single-direction derivation tests across all seven `infra2_sdk` modules."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import boto3
import httpx
import openai
import psycopg
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient

import infra2_sdk
from infra2_sdk import delivery
from infra2_sdk.config import (
    SHARED_ENV,
    EnvironmentField,
    EnvironmentManifest,
    EnvironmentTier,
    RuntimeEnvKey,
    assert_env,
    resolve_tier,
)
from infra2_sdk.delivery import CheckRow, RuntimeHooksManifest
from infra2_sdk.http import create_http_client
from infra2_sdk.llm import DecodingSpec, LlmSettings, create_llm_agent
from infra2_sdk.service import ProbeResult, init_service
from infra2_sdk.storage import S3, Postgres, Redis
from infra2_sdk.telemetry import Telemetry, redact


class _Ok200Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def test_single_direction_derivation_from_one_environ_across_all_modules(monkeypatch) -> None:
    """One environ + EnvironmentManifest drives telemetry, HTTP, service, storage, LLM, delivery."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    environ = {
        "ENVIRONMENT": "staging",
        "OTEL_SERVICE_NAME": "chain-svc",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
        "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer chain-otel-secret-42",
        "OTEL_RESOURCE_ATTRIBUTES": (
            "deployment.environment.name=staging,"
            "infra.service.id=platform/chain,"
            "service.version=4.15.0,"
            "infra.iac.ref=0123456789abcdef0123456789abcdef01234567"
        ),
        "DATABASE_URL": "postgresql+asyncpg://app:pgpass99@db.internal:5432/app",
        "REDIS_URL": "redis://:redispass99@cache.internal:6379/0",
        "S3_ENDPOINT": "http://s3.internal:9000",
        "S3_PUBLIC_ENDPOINT": "https://s3.example.test",
        "S3_BUCKET": "chain-bucket",
        "S3_ACCESS_KEY": "ak-chain",
        "S3_SECRET_KEY": "s3secret99",
        "LLM_PROVIDER": "zai",
        "LLM_API_KEY": "llmpass99",
        "LLM_SMALL_MODEL": "glm-5.3-flash",
        "APP_URL": "https://chain.example.test",
    }

    manifest = EnvironmentManifest(
        source="chain-test",
        fields=(
            EnvironmentField(
                field="service_name", env=RuntimeEnvKey.OTEL_SERVICE_NAME.value, required=True
            ),
            EnvironmentField(
                field="database_url",
                env=RuntimeEnvKey.DATABASE_URL.value,
                sensitive=bool(SHARED_ENV[RuntimeEnvKey.DATABASE_URL.value]["sensitive"]),
                required=True,
            ),
            EnvironmentField(
                field="redis_url",
                env=RuntimeEnvKey.REDIS_URL.value,
                sensitive=True,
                required=True,
            ),
            EnvironmentField(
                field="s3_secret",
                env=RuntimeEnvKey.S3_SECRET_KEY.value,
                sensitive=True,
                required=True,
            ),
            EnvironmentField(
                field="llm_api_key",
                env=RuntimeEnvKey.LLM_API_KEY.value,
                sensitive=True,
                required=True,
            ),
        ),
    )

    try:
        # 1. config: tier resolution + env assertion + shared secret snapshot registration.
        assert resolve_tier(environ["ENVIRONMENT"]) is EnvironmentTier.STAGING
        assert_env(manifest, environ)
        for leaked in (
            "chain-otel-secret-42",
            "pgpass99",
            "redispass99",
            "s3secret99",
            "llmpass99",
        ):
            assert leaked not in redact(f"leaked value: {leaked}")

        # 2. telemetry: Telemetry lifecycle derives issued identity and snapshot.
        telemetry = Telemetry.init("chain-svc", environ=environ, manifest=manifest)
        assert telemetry.enabled is True
        assert telemetry.tracer_provider is not None
        res_attrs = dict(telemetry.tracer_provider.resource.attributes)
        assert res_attrs["service.name"] == "chain-svc"
        assert res_attrs["deployment.environment.name"] == "staging"
        assert res_attrs["infra.service.id"] == "platform/chain"
        assert res_attrs["service.version"] == "4.15.0"
        telemetry.shutdown()

        # 3. http + 4. service: httpx UA and FastAPI health derive cleanly.
        for k, v in environ.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
        app = FastAPI()
        init_service(
            app,
            "chain-svc",
            manifest=manifest,
            checks={"self": lambda: ProbeResult(name="self", ok=True, detail="ok")},
            log_level=None,
        )
        with TestClient(app) as client:
            assert client.get("/health").json()["status"] == "healthy"

        expected_ua = f"infra2-sdk/{infra2_sdk.__version__}"
        with create_http_client() as http_client:
            assert http_client.headers["user-agent"] == expected_ua

        # 5. storage: Postgres/Redis/S3 derive client args from the same environ and redact secrets.
        pg = Postgres.from_env(environ)
        rds = Redis.from_env(environ)
        s3 = S3.from_env(environ)
        assert pg.dsn == "postgresql://app:pgpass99@db.internal:5432/app"
        captured_boto: list[dict[str, Any]] = []
        monkeypatch.setattr(
            boto3, "client", lambda _svc, **kw: captured_boto.append(kw) or _DummyClient()
        )
        assert s3.client(public=True) is not None
        s3.presign_get("k.txt", public=True)
        assert captured_boto[0]["endpoint_url"] == "https://s3.example.test"
        monkeypatch.setattr(
            psycopg, "connect", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError(pg.dsn))
        )
        monkeypatch.setattr(
            redis.Redis,
            "from_url",
            staticmethod(lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError(rds.url))),
        )
        assert "pgpass99" not in pg.probe().detail
        assert "redispass99" not in rds.probe().detail

        # 6. llm: LlmSettings & Agent derive http client (propagate_trace=False) + DecodingSpec.
        openai_kw: dict[str, Any] = {}
        monkeypatch.setattr(
            openai,
            "AsyncOpenAI",
            lambda **kw: (
                openai_kw.update(kw),
                type(
                    "_C",
                    (),
                    {
                        "base_url": kw.get("base_url", ""),
                        "chat": type("_Chat", (), {"completions": object()})(),
                    },
                )(),
            )[1],
        )
        llm_cfg = LlmSettings.from_env(environ)
        create_llm_agent("chain.summary", settings=llm_cfg, decoding=DecodingSpec(timeout=9.0))
        hc = openai_kw["http_client"]
        assert isinstance(hc, httpx.AsyncClient)
        assert hc.headers["user-agent"] == expected_ua
        assert hc.timeout.read == 9.0
        assert hc.follow_redirects is False
        assert hc.event_hooks["request"] == []

        # 7. delivery: manifest + resolve_cells + poll reject leaked secrets & resolve cells.
        hooks_manifest = RuntimeHooksManifest(
            service="chain-svc",
            required_env=("APP_URL",),
            checks=(CheckRow(id="smoke", argv=("echo", "ok"), needs=("running_service",)),),
        )
        assert "staging.operation" in hooks_manifest.checks[0].resolve_cells()
        poll_res = delivery._poll_until_healthy(
            "https://chain.example.test/api/health",
            timeout_seconds=0.05,
            interval_seconds=0.02,
            http_get=lambda _u, _t: (_ for _ in ()).throw(RuntimeError(environ["LLM_API_KEY"])),
            sleep=lambda _s: None,
        )
        assert poll_res.ok is False and "llmpass99" not in poll_res.detail
    finally:
        srv.shutdown()
        srv.server_close()


class _DummyClient:
    def generate_presigned_url(self, _op: str, *, Params: dict[str, Any], ExpiresIn: int) -> str:
        return f"https://s3.example.test/{Params['Bucket']}/{Params['Key']}"

    def close(self) -> None:
        return None
