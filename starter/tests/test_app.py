"""Starter App contract tests (#392)."""

from __future__ import annotations

import asyncio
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
            rejected = client.post("/api/items", json={"title": "second"})
            assert rejected.status_code == 405
        assert closed == ["engines", "pools"]
    finally:
        starter_app.get_db.cache_clear()


def _standin_port() -> int:
    return int(os.environ.get("TESTKIT_POSTGRES_PORT", "").strip() or "25432")


def _standin_reachable() -> bool:
    if os.environ.get("DATABASE_URL", "").strip():
        return True
    try:
        with socket.create_connection(("127.0.0.1", _standin_port()), timeout=0.5):
            return True
    except OSError:
        return False


def test_migrate_write_and_read_on_standin(monkeypatch: pytest.MonkeyPatch) -> None:
    if not _standin_reachable():
        pytest.skip(f"no DATABASE_URL and 127.0.0.1:{_standin_port()} stand-in not listening")
    from infra2_sdk.storage import Postgres
    from infra2_sdk.testkit import test_database
    from sqlalchemy import insert

    from schema import ITEMS

    async def _write_item(title: str) -> dict[str, object]:
        try:
            async with starter_app.get_db().async_session() as session, session.begin():
                result = await session.execute(
                    insert(ITEMS).values(title=title).returning(ITEMS.c.id, ITEMS.c.title)
                )
                row = result.one()
            return {"id": row[0], "title": row[1]}
        finally:
            await Postgres.aclose_engines()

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
                rejected = client.post("/api/items", json={"title": "from-route"})
                assert rejected.status_code == 405
                body = asyncio.run(_write_item("from-session"))
                assert body["title"] == "from-session"
                assert isinstance(body["id"], int)
                listed = client.get("/api/items")
                assert listed.status_code == 200
                assert listed.json() == [body]
                pool = starter_app.get_db().pool()
                assert pool.closed is False
            assert pool.closed is True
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
