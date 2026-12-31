"""Starter App contract tests (#392, #677)."""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("ENVIRONMENT", "local_dev")

from infra2_sdk.service import ProbeResult  # noqa: E402

import app as starter_app  # noqa: E402


def test_health_routes_and_items_route(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[tuple[int, str]] = [(1, "hello")]

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def execute(self, _stmt: object) -> SimpleNamespace:
            return SimpleNamespace(all=lambda: list(rows))

    closed: list[str] = []

    class _Postgres:
        url = ""

        @classmethod
        def from_env(cls) -> _Postgres:
            return cls()

        @classmethod
        async def aclose_engines(cls) -> None:
            closed.append("engines")

        @classmethod
        def close_pools(cls) -> None:
            closed.append("pools")

        def probe(self, *, pooled: bool = False) -> ProbeResult:
            assert pooled is True
            return ProbeResult(name="postgres", ok=True, detail="ok")

        def async_session(self) -> _Session:
            return _Session()

        def async_session_factory(self, *, unpooled: bool = False) -> type[_Session]:
            del unpooled
            return _Session

    class _Redis:
        @classmethod
        def from_env(cls) -> _Redis:
            return cls()

        def probe(self) -> ProbeResult:
            return ProbeResult(name="redis", ok=True, detail="ok")

        def close(self) -> None:
            closed.append("redis")

    starter_app.get_db.cache_clear()
    starter_app.get_redis.cache_clear()
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:26379/0")
    monkeypatch.setattr(starter_app, "Postgres", _Postgres)
    monkeypatch.setattr(starter_app, "Redis", _Redis)
    try:
        with TestClient(starter_app.app) as client:
            for route in ("/health", "/api/health"):
                resp = client.get(route)
                assert resp.status_code == 200, route
                body = resp.json()
                assert body["status"] == "healthy"
                assert set(body["checks"]) == {"postgres", "redis"}
            items = client.get("/api/items")
            assert items.status_code == 200
            assert items.json() == [{"id": 1, "title": "hello"}]
            rejected = client.post("/api/items", json={"title": "second"})
            assert rejected.status_code == 401
        assert closed == ["engines", "pools", "redis"]
    finally:
        starter_app.get_db.cache_clear()
        starter_app.get_redis.cache_clear()


def _standin_port(var: str, default: str) -> int:
    return int(os.environ.get(var, "").strip() or default)


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _standins_reachable() -> bool:
    pg_ok = bool(os.environ.get("DATABASE_URL", "").strip()) or _port_open(
        _standin_port("TESTKIT_POSTGRES_PORT", "25432")
    )
    redis_ok = bool(os.environ.get("REDIS_URL", "").strip()) or _port_open(
        _standin_port("TESTKIT_REDIS_PORT", "26379")
    )
    return pg_ok and redis_ok


def test_migrate_write_and_read_on_standin(monkeypatch: pytest.MonkeyPatch) -> None:
    if not _standins_reachable():
        pytest.skip("no DATABASE_URL/REDIS_URL and testkit stand-ins are not listening")
    from infra2_sdk.storage import Postgres
    from infra2_sdk.testkit import test_database

    redis_url = (
        os.environ.get("REDIS_URL", "").strip()
        or f"redis://:testkit-redis@127.0.0.1:{_standin_port('TESTKIT_REDIS_PORT', '26379')}/0"
    )
    migrate_cmd = [
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(ROOT / "alembic.ini"),
        "upgrade",
        "head",
    ]
    with test_database(migrate=migrate_cmd) as db_url:
        monkeypatch.setenv("DATABASE_URL", db_url)
        monkeypatch.setenv("REDIS_URL", redis_url)
        starter_app.get_db.cache_clear()
        starter_app.get_redis.cache_clear()
        try:
            with TestClient(starter_app.app, base_url="https://testserver") as client:
                empty = client.get("/api/items")
                assert empty.status_code == 200
                assert empty.json() == []
                anon_write = client.post("/api/items", json={"title": "anon"})
                assert anon_write.status_code == 401
                assert client.get("/api/auth/me").status_code == 401

                registered = client.post(
                    "/api/auth/register",
                    json={
                        "email": "starter-test@example.com",
                        "password": "StrongPassword123!",
                        "display_name": "Starter",
                    },
                )
                assert registered.status_code == 201, registered.text
                logged_in = client.post(
                    "/api/auth/login",
                    data={"username": "starter-test@example.com", "password": "StrongPassword123!"},
                )
                assert 200 <= logged_in.status_code < 300, logged_in.text
                me = client.get("/api/auth/me")
                assert me.status_code == 200
                assert me.json()["email"] == "starter-test@example.com"

                created = client.post("/api/items", json={"title": "from-auth"})
                assert created.status_code == 201, created.text
                body = created.json()
                assert body["title"] == "from-auth"
                assert isinstance(body["id"], int)
                listed = client.get("/api/items")
                assert listed.status_code == 200
                assert listed.json() == [body]
                pool = starter_app.get_db().pool()
                assert pool.closed is False
            assert pool.closed is True
        finally:
            starter_app.get_db.cache_clear()
            starter_app.get_redis.cache_clear()
            Postgres.close_pools()


def test_startup_environment_enforces_required_and_required_in() -> None:
    db_url = "postgresql://starter:pw@db:5432/starter"
    redis_url = "redis://:pw@redis:6379/0"
    manifest_names = {f.env for f in starter_app.MANIFEST.fields}
    assert {
        "ENVIRONMENT",
        "DATABASE_URL",
        "REDIS_URL",
        "WEBHOOK_SECRET",
        "AUTH_TOKEN_SECRET",
        "APP_PUBLIC_URL",
        "NOTIFY_URLS",
    } <= manifest_names

    with pytest.raises(ValueError, match="DATABASE_URL"):
        starter_app.validate_startup_environment(
            {"ENVIRONMENT": "local_dev", "REDIS_URL": redis_url}
        )
    with pytest.raises(ValueError, match="REDIS_URL"):
        starter_app.validate_startup_environment(
            {"ENVIRONMENT": "local_dev", "DATABASE_URL": db_url}
        )

    starter_app.validate_startup_environment(
        {"ENVIRONMENT": "local_dev", "DATABASE_URL": db_url, "REDIS_URL": redis_url}
    )

    deployed_env = {
        "DATABASE_URL": db_url,
        "REDIS_URL": redis_url,
        "WEBHOOK_SECRET": "signed-secret",
        "AUTH_TOKEN_SECRET": "auth-token-secret-at-least-32-chars-long",
        "APP_PUBLIC_URL": "https://app.example.com",
    }
    for tier in ("staging", "production"):
        for missing_key in ("WEBHOOK_SECRET", "AUTH_TOKEN_SECRET", "APP_PUBLIC_URL"):
            partial = {k: v for k, v in deployed_env.items() if k != missing_key}
            with pytest.raises(ValueError, match=missing_key):
                starter_app.validate_startup_environment({"ENVIRONMENT": tier, **partial})
        starter_app.validate_startup_environment({"ENVIRONMENT": tier, **deployed_env})
