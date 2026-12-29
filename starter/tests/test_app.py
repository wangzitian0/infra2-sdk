"""Starter App contract tests (#392)."""

from __future__ import annotations

import os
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
    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def execute(self, _stmt: object) -> SimpleNamespace:
            return SimpleNamespace(all=lambda: [(1, "hello")])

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
        assert closed is True
    finally:
        starter_app.get_db.cache_clear()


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
