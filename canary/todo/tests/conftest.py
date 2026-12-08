"""Shared fixtures and fake PostgreSQL store for Canary Todo tests."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest

from infra2_sdk.config import RuntimeEnvKey

TODO_DIR = Path(__file__).resolve().parents[1]
TODO_APP = TODO_DIR / "app.py"

if str(TODO_DIR) not in sys.path:
    sys.path.insert(0, str(TODO_DIR))


def clear_telemetry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every SDK contract variable and OTEL_* name from the environment."""
    declared = {k.value for k in RuntimeEnvKey}
    for key in list(os.environ):
        if key in declared or key.startswith("OTEL_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_telemetry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_telemetry_env(monkeypatch)


DEPLOYMENT_ADDRESSES = {
    "REDIS_URL": "redis://platform-redis:6379/0",
    "SIGNOZ_OTEL_COLLECTOR": "http://platform-signoz-otel-collector:13133",
    "OPENPANEL_API_URL": "http://platform-openpanel-api:3000/healthcheck",
    "AUTHENTIK_ENDPOINT": "http://platform-authentik-server:9000/-/health/live/",
}


# The service key that the platform sets in each App container. It differs from the `service`
# of the hooks manifest (`todo/app`): the App reports the key of the environment.
SERVICE_KEY = "todo_v4_15/app"


@pytest.fixture(autouse=True)
def _deployment_addresses(_no_ambient_telemetry_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in DEPLOYMENT_ADDRESSES.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("INFRA_SERVICE_ID", SERVICE_KEY)


def load_todo_module(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, TODO_APP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeTodoCursor:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeTodoPgConnection:
    def __init__(self, store: FakeTodoPgStore) -> None:
        self._store = store

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params: tuple = ()) -> FakeTodoCursor:
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT to_regclass"):
            return FakeTodoCursor([("todos" if self._store.table_created else None,)])
        if normalized.startswith(("DO ", "CREATE ", "ALTER ", "DROP ")):
            # The migrations make the schema; the app runs no DDL.
            raise AssertionError(f"the app ran DDL: {normalized[:60]}")
        if normalized.startswith("SELECT id, title, completed, capability, created_at FROM todos"):
            reverse = "ORDER BY id DESC" in normalized
            rows = sorted(self._store.rows, key=lambda r: r["id"], reverse=reverse)
            return FakeTodoCursor(
                [
                    (r["id"], r["title"], r["completed"], r["capability"], r["created_at"])
                    for r in rows
                ]
            )
        if normalized.startswith("INSERT INTO todos"):
            title, completed, capability = params
            self._store.next_id += 1
            row = {
                "id": self._store.next_id,
                "title": title,
                "completed": bool(completed),
                "capability": capability,
                "created_at": datetime(2026, 11, 17, 5, 0, 0, tzinfo=UTC),
            }
            self._store.rows.append(row)
            return FakeTodoCursor(
                [(row["id"], row["title"], row["completed"], row["capability"], row["created_at"])]
            )
        if normalized.startswith("UPDATE todos SET"):
            set_clause = normalized.split("UPDATE todos SET ", 1)[1].split(" WHERE id = %s", 1)[0]
            todo_id = params[-1]
            values = list(params[:-1])
            target = next((r for r in self._store.rows if r["id"] == todo_id), None)
            if target is None:
                return FakeTodoCursor([])
            idx = 0
            for assignment in (part.strip() for part in set_clause.split(",")):
                if assignment == "completed = NOT completed":
                    target["completed"] = not target["completed"]
                elif assignment == "title = %s":
                    target["title"] = values[idx]
                    idx += 1
                elif assignment == "completed = %s":
                    target["completed"] = bool(values[idx])
                    idx += 1
                elif assignment == "capability = %s":
                    target["capability"] = values[idx]
                    idx += 1
            return FakeTodoCursor(
                [
                    (
                        target["id"],
                        target["title"],
                        target["completed"],
                        target["capability"],
                        target["created_at"],
                    )
                ]
            )
        if normalized.startswith("DELETE FROM todos WHERE id = %s"):
            todo_id = params[0]
            for pos, row in enumerate(self._store.rows):
                if row["id"] == todo_id:
                    removed = self._store.rows.pop(pos)
                    return FakeTodoCursor(
                        [
                            (
                                removed["id"],
                                removed["title"],
                                removed["completed"],
                                removed["capability"],
                                removed["created_at"],
                            )
                        ]
                    )
            return FakeTodoCursor([])
        raise AssertionError(f"Unexpected SQL in fake todo DB: {sql}")


class FakeTodoPgStore:
    def __init__(self, *, migrated: bool = True) -> None:
        # True: the migrations ran, as a deploy runs them before the app.
        self.table_created = migrated
        self.next_id = 0
        self.rows: list[dict] = []

    def connect(self, *args, **kwargs) -> FakeTodoPgConnection:
        return FakeTodoPgConnection(self)


def _match_zai_chat_body(r1: Any, r2: Any) -> None:
    """Assert Z.AI chat requests match recorded model, stream, and max_tokens wire fields."""
    b1 = json.loads((r1.body or b"{}").decode("utf-8"))
    b2 = json.loads((r2.body or b"{}").decode("utf-8"))
    assert b1.get("model") == b2.get("model"), (b1.get("model"), b2.get("model"))
    assert bool(b1.get("stream", False)) == bool(b2.get("stream", False)), (
        b1.get("stream"),
        b2.get("stream"),
    )
    expected_max = b2.get("max_tokens") or b2.get("max_completion_tokens")
    assert b1.get("max_tokens") == expected_max, (b1.get("max_tokens"), expected_max)


def pytest_recording_configure(config: pytest.Config, vcr: Any) -> None:
    del config
    vcr.register_matcher("zai_chat_body", _match_zai_chat_body)


def wire_fake_todo_pg(monkeypatch, store: FakeTodoPgStore | None = None) -> FakeTodoPgStore:
    pg_store = store or FakeTodoPgStore()
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://todo_app:test_todo_pg_pass_1234@platform-postgres:5432/postgres",
    )
    monkeypatch.setattr(psycopg, "connect", pg_store.connect)
    return pg_store
