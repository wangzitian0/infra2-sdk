"""Shared fixtures and fake PostgreSQL store for Canary Todo tests."""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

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
SERVICE_KEY = "todo_v4_16/app"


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


# The columns of `todos`, in the order that the App selects them.
COLUMNS = (
    "id",
    "title",
    "completed",
    "capability",
    "created_at",
    "project",
    "due_at",
    "completed_at",
    "attachment_key",
    "remind_at",
    "reminded_at",
)
CREATED_AT = datetime(2026, 11, 17, 5, 0, 0, tzinfo=UTC)


def _tuple(row: dict) -> tuple:
    return tuple(row.get(column) for column in COLUMNS)


class FakeRedis:
    """The calls of the App on its sessions: get, setex, delete."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def client(self) -> FakeRedis:
        return self

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def setex(self, key: str, ttl: int, value: str) -> None:
        self.values[key], self.ttls[key] = value, ttl

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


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
        if normalized.startswith(f"SELECT {', '.join(COLUMNS)} FROM todos"):
            values = list(params)
            rows = sorted(
                self._store.rows, key=lambda r: r["id"], reverse="ORDER BY id DESC" in normalized
            )
            if "WHERE project = %s" in normalized:
                project = values.pop(0)
                rows = [r for r in rows if r["project"] == project]
            if "LIMIT %s" in normalized:
                rows = rows[: values.pop(0)]
            return FakeTodoCursor([_tuple(r) for r in rows])
        if normalized == "SELECT remind_at, reminded_at FROM todos WHERE id = %s FOR UPDATE":
            rows = [r for r in self._store.rows if r["id"] == params[0]]
            return FakeTodoCursor([(r["remind_at"], r["reminded_at"]) for r in rows])
        if normalized.startswith("INSERT INTO todos"):
            names = [n.strip() for n in normalized.split("(", 1)[1].split(")", 1)[0].split(",")]
            self._store.next_id += 1
            row = dict.fromkeys(COLUMNS)
            row |= dict(zip(names, params, strict=True))
            row |= {"id": self._store.next_id, "created_at": CREATED_AT}
            self._store.rows.append(row)
            return FakeTodoCursor([_tuple(row)])
        if normalized.startswith("UPDATE todos SET"):
            set_clause, where = normalized.split("UPDATE todos SET ", 1)[1].split(" WHERE ", 1)
            values = list(params)
            tail = where.split(" RETURNING ", 1)[0].count("%s")
            matched = values[len(values) - tail :]
            del values[len(values) - tail :]
            target = next((r for r in self._store.rows if r["id"] == matched[0]), None)
            if (
                target is None
                or ("AND remind_at = %s" in where and target["remind_at"] != matched[1])
                or ("reminded_at IS NULL" in where and target["reminded_at"] is not None)
            ):
                return FakeTodoCursor([])
            before = dict(target)
            for assignment in (part.strip() for part in set_clause.split(",")):
                column, _, value = (word.strip() for word in assignment.partition("="))
                if value == "%s":
                    target[column] = values.pop(0)
                elif value == "NOT completed":
                    target[column] = not before["completed"]
                elif value == "CASE WHEN completed THEN NULL ELSE now() END":
                    target[column] = None if before["completed"] else datetime.now(UTC)
                elif value == "CASE WHEN completed THEN completed_at ELSE now() END":
                    target[column] = (
                        before["completed_at"] if before["completed"] else datetime.now(UTC)
                    )
                elif value == "now()":
                    target[column] = datetime.now(UTC)
                elif value == "NULL":
                    target[column] = None
                else:
                    raise AssertionError(f"Unexpected assignment in fake todo DB: {assignment}")
            assert not values, f"unused parameters: {sql}"
            answer = (target["id"],) if where.endswith("RETURNING id") else _tuple(target)
            return FakeTodoCursor([answer])
        if normalized.startswith("DELETE FROM todos WHERE id = %s"):
            todo_id = params[0]
            for pos, row in enumerate(self._store.rows):
                if row["id"] == todo_id:
                    return FakeTodoCursor([_tuple(self._store.rows.pop(pos))])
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


def wire_fake_todo_pg(monkeypatch, store: FakeTodoPgStore | None = None) -> FakeTodoPgStore:
    pg_store = store or FakeTodoPgStore()
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://todo_app:test_todo_pg_pass_1234@platform-postgres:5432/postgres",
    )
    monkeypatch.setattr(psycopg, "connect", pg_store.connect)
    return pg_store
