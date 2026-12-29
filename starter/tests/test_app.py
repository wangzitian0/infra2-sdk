"""Starter App contract tests (#392)."""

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

    class _Tx:
        async def __aenter__(self) -> _Tx:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        def begin(self) -> _Tx:
            return _Tx()

        async def execute(self, stmt: object) -> SimpleNamespace:
            if getattr(stmt, "is_insert", False):
                title = stmt.compile().params["title"]
                row = (len(rows) + 1, title)
                rows.append(row)
                return SimpleNamespace(one=lambda: row)
            return SimpleNamespace(all=lambda: list(rows))

    closed = False

    class _Postgres:
        @classmethod
        def from_env(cls) -> _Postgres:
            return cls()

        @classmethod
        async def aclose_engines(cls) -> None:
            nonlocal closed
            closed = True

        def probe(self, *, pooled: bool = False) -> ProbeResult:
            assert pooled is True
            return ProbeResult(name="postgres", ok=True, detail="ok")

        def async_session(self) -> _Session:
            return _Session()

    starter_app.get_db.cache_clear()
    monkeypatch.setattr(starter_app, "Postgres", _Postgres)
    try:
        with TestClient(starter_app.app) as client:
            for route in ("/health", "/api/health"):
                resp = client.get(route)
                assert resp.status_code == 200, route
                assert resp.json()["status"] == "healthy"
            items = client.get("/api/items")
            assert items.status_code == 200
            assert items.json() == [{"id": 1, "title": "hello"}]
            created = client.post("/api/items", json={"title": "second"})
            assert created.status_code == 201
            assert created.json() == {"id": 2, "title": "second"}
            after = client.get("/api/items")
            assert after.status_code == 200
            assert after.json() == [{"id": 1, "title": "hello"}, {"id": 2, "title": "second"}]
        assert closed is True
    finally:
        starter_app.get_db.cache_clear()


def _standin_reachable() -> bool:
    if os.environ.get("DATABASE_URL", "").strip():
        return True
    try:
        with socket.create_connection(("127.0.0.1", 25432), timeout=0.5):
            return True
    except OSError:
        return False


def test_migrate_write_and_read_on_standin(monkeypatch: pytest.MonkeyPatch) -> None:
    if not _standin_reachable():
        pytest.skip("no DATABASE_URL and 127.0.0.1:25432 stand-in not listening")
    from infra2_sdk.storage import Postgres
    from infra2_sdk.testkit import test_database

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
        starter_app.get_db.cache_clear()
        try:
            with TestClient(starter_app.app) as client:
                empty = client.get("/api/items")
                assert empty.status_code == 200
                assert empty.json() == []
                created = client.post("/api/items", json={"title": "from-session"})
                assert created.status_code == 201
                body = created.json()
                assert body["title"] == "from-session"
                assert isinstance(body["id"], int)
                listed = client.get("/api/items")
                assert listed.status_code == 200
                assert listed.json() == [body]
        finally:
            starter_app.get_db.cache_clear()
            Postgres.close_pools()


def test_startup_environment_enforces_required_and_required_in() -> None:
    db_url = "postgresql://starter:pw@db:5432/starter"
    with pytest.raises(ValueError, match="DATABASE_URL"):
        starter_app.validate_startup_environment({"ENVIRONMENT": "local_dev"})

    starter_app.validate_startup_environment({"ENVIRONMENT": "local_dev", "DATABASE_URL": db_url})

    for tier in ("staging", "production"):
        with pytest.raises(ValueError, match="WEBHOOK_SECRET"):
            starter_app.validate_startup_environment({"ENVIRONMENT": tier, "DATABASE_URL": db_url})
        starter_app.validate_startup_environment(
            {"ENVIRONMENT": tier, "DATABASE_URL": db_url, "WEBHOOK_SECRET": "signed-secret"}
        )
