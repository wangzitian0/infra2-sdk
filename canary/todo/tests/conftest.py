"""Shared fixtures and fake PostgreSQL store for Canary Todo tests."""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import fakeredis
import psycopg
import pytest
import redis.asyncio
import sqlalchemy.event
import sqlalchemy.ext.asyncio
from fastapi_users.password import PasswordHelper
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from sqlalchemy.pool import NullPool

from infra2_sdk.auth import AuthUser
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
def _cheap_password_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Argon2 at its least cost. The tests check who may do what, not how slow a guess is, and at
    full cost the sign-ins take the suite past the 25 s of the check `unit`."""
    cheap = PasswordHash((Argon2Hasher(time_cost=1, memory_cost=8, parallelism=1),))
    build = PasswordHelper.__init__
    monkeypatch.setattr(
        PasswordHelper, "__init__", lambda self, given=None: build(self, given or cheap)
    )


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
    "remind_at",
    "reminded_at",
    "owner_id",
)
CREATED_AT = datetime(2026, 11, 17, 5, 0, 0, tzinfo=UTC)


def _utc(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


sqlite3.register_adapter(datetime, _utc)
sqlite3.register_adapter(uuid.UUID, str)
sqlite3.register_converter("TIMESTAMPTZ", lambda raw: datetime.fromisoformat(raw.decode()))
sqlite3.register_converter("FLAG", lambda raw: bool(int(raw)))

SCHEMA = f"""
CREATE TABLE users (
    id TEXT PRIMARY KEY, email TEXT NOT NULL, hashed_password TEXT NOT NULL,
    is_active FLAG NOT NULL, is_superuser FLAG NOT NULL, is_verified FLAG NOT NULL,
    display_name TEXT NOT NULL, avatar_key TEXT);
CREATE UNIQUE INDEX users_email ON users (lower(email));
CREATE TABLE api_keys (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    name TEXT NOT NULL, prefix TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
    scope TEXT, expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT '{CREATED_AT.isoformat()}',
    revoked_at TIMESTAMPTZ);
CREATE INDEX ix_api_keys_user_id ON api_keys (user_id);
CREATE TABLE oauth_accounts (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    oauth_name TEXT NOT NULL, account_id TEXT NOT NULL, account_email TEXT NOT NULL);
CREATE INDEX ix_oauth_accounts_user_id ON oauth_accounts (user_id);
CREATE UNIQUE INDEX ix_oauth_accounts_oauth_name_account_id
    ON oauth_accounts (oauth_name, account_id);
CREATE TABLE todos (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, completed FLAG NOT NULL DEFAULT 0,
    capability TEXT NOT NULL DEFAULT 'general',
    created_at TIMESTAMPTZ NOT NULL DEFAULT '{CREATED_AT.isoformat()}', project TEXT,
    due_at TIMESTAMPTZ, completed_at TIMESTAMPTZ, remind_at TIMESTAMPTZ,
    reminded_at TIMESTAMPTZ, owner_id TEXT REFERENCES users (id) ON DELETE CASCADE);
"""


class FakeRedis:
    """A Redis in memory (fakeredis), for the App, its accounts and the reminders process."""

    def __init__(self) -> None:
        self.server = fakeredis.FakeServer()

    def client(self) -> fakeredis.FakeStrictRedis:
        return fakeredis.FakeStrictRedis(server=self.server)

    def keys(self, pattern: str = "*") -> list[str]:
        return sorted(key.decode() for key in self.client().keys(pattern))


def wire_fake_redis(monkeypatch, module: ModuleType, fake: FakeRedis | None = None) -> FakeRedis:
    """Send the App's own Redis calls and the session store of its accounts to one fake."""
    fake = fake or FakeRedis()
    monkeypatch.setattr(module, "_get_redis", lambda _url: fake)
    monkeypatch.setattr(
        redis.asyncio.Redis,
        "from_url",
        lambda _url, **_k: fakeredis.FakeAsyncRedis(server=fake.server),
    )
    return fake


class FakeTodoCursor:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeTodoPgConnection:
    """The SQL of the App on SQLite, as written: `%s` is `?` and `FOR UPDATE` is dropped."""

    def __init__(self, store: FakeTodoPgStore) -> None:
        self._store = store

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params: tuple = ()) -> FakeTodoCursor:
        normalized = " ".join(sql.split())
        if normalized.startswith(("DO ", "CREATE ", "ALTER ", "DROP ")):
            # The migrations make the schema; the app runs no DDL.
            raise AssertionError(f"the app ran DDL: {normalized[:60]}")
        translated = normalized.replace("%s", "?").replace(" FOR UPDATE", "")
        try:
            return FakeTodoCursor(self._store.db.execute(translated, tuple(params)).fetchall())
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" in str(exc):
                raise psycopg.errors.UniqueViolation(str(exc)) from None
            raise psycopg.IntegrityError(str(exc)) from None


class _Rows(list):
    """A copy of the todos, oldest first; `append` writes a row to the table too."""

    def __init__(self, store: FakeTodoPgStore, rows: list[dict]) -> None:
        super().__init__(rows)
        self._store = store

    def append(self, row: dict) -> None:
        names = [name for name in COLUMNS if name in row]
        self._store.db.execute(
            f"INSERT INTO todos ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            tuple(row[name] for name in names),
        )
        super().append(row)


class FakeTodoPgStore:
    def __init__(self, *, migrated: bool = True) -> None:
        # True: the migrations ran, as a deploy runs them before the app.
        self.table_created = migrated
        self.next_id = 0
        # A file, not memory: the accounts of the SDK open it with a driver of their own.
        self._directory = tempfile.TemporaryDirectory()
        self.path = str(Path(self._directory.name) / "todo.db")
        self.db = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.create_function("now", 0, lambda: _utc(datetime.now(UTC)))
        self.db.create_function(
            "to_regclass", 1, lambda _name: "todos" if self.table_created else None
        )

    @property
    def rows(self) -> _Rows:
        cursor = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM todos ORDER BY id")
        return _Rows(self, [dict(zip(COLUMNS, row, strict=True)) for row in cursor.fetchall()])

    def add_user(self, email: str = "owner@example.com", name: str = "Owner") -> uuid.UUID:
        user_id = uuid.uuid5(uuid.NAMESPACE_URL, email)
        self.db.execute(
            "INSERT OR IGNORE INTO users VALUES (?, ?, 'unused', 1, 0, 0, ?, NULL)",
            (user_id, email, name),
        )
        return user_id

    def connect(self, *args, **kwargs) -> FakeTodoPgConnection:
        return FakeTodoPgConnection(self)


_CREATE_ENGINE = sqlalchemy.ext.asyncio.create_async_engine


def _cascade(connection: Any, _record: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")  # a deleted account takes its todos
    cursor.close()


def _accounts_on(monkeypatch, path: str) -> None:
    """The accounts of the SDK use SQLAlchemy: send them to the same database."""

    def engine(_url: Any, **_options: Any) -> Any:
        made = _CREATE_ENGINE(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
        sqlalchemy.event.listen(made.sync_engine, "connect", _cascade)
        return made

    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", engine)


def wire_fake_todo_pg(monkeypatch, store: FakeTodoPgStore | None = None) -> FakeTodoPgStore:
    pg_store = store or FakeTodoPgStore()
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://todo_app:test_todo_pg_pass_1234@platform-postgres:5432/postgres",
    )
    monkeypatch.setattr(psycopg, "connect", pg_store.connect)
    _accounts_on(monkeypatch, pg_store.path)
    return pg_store


def signed_in(module: ModuleType, store: FakeTodoPgStore) -> AuthUser:
    """Answer each guarded route as one user of ``store``, without the sign-in itself."""
    user = AuthUser(
        id=store.add_user(),
        email="owner@example.com",
        hashed_password="unused",
        is_active=True,
        is_superuser=False,
        is_verified=False,
        display_name="Owner",
    )
    module.fastapi_app.dependency_overrides[module.AUTH.current_user] = lambda: user
    return user


def sign_in(client: Any, email: str = "ada@example.com", name: str = "Ada") -> str:
    """Register and sign in through the routes; the client keeps the cookie. Returns the id.

    The client's base URL is ``https://``: the session cookie is ``Secure``."""
    account = {"email": email, "password": "correct horse", "display_name": name}
    made = client.post("/api/users/register", json=account)
    assert made.status_code == 201, made.text
    form = {"username": email, "password": account["password"]}
    assert client.post("/api/users/login", data=form).status_code == 204
    return made.json()["id"]
