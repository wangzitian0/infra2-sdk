"""`infra2_sdk.auth` through its routes: on SQLite and a fake Redis, or on real stores."""

import asyncio
import contextlib
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit

import fakeredis
import httpx
import psycopg
import pytest
import redis
import redis.asyncio
import sqlalchemy.event
import sqlalchemy.ext.asyncio
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from fastapi_users.password import PasswordHelper

from infra2_sdk.auth import Auth, AuthUser

# With both set, each test runs on real stores, on a database of its own that it drops after:
#   AUTH_TEST_DATABASE_URL=postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit
#   AUTH_TEST_REDIS_URL=redis://:testkit-redis@127.0.0.1:26379/0
REAL_DATABASE = os.environ.get("AUTH_TEST_DATABASE_URL", "")
REAL_REDIS = os.environ.get("AUTH_TEST_REDIS_URL", "")
# Nothing listens on port 1: a store at this address does not answer.
DEAD_DATABASE = "postgresql://app:secret@127.0.0.1:1/app"
DEAD_REDIS = "redis://:secret@127.0.0.1:1/0"

USERS = (
    "CREATE TABLE users (id {uuid} PRIMARY KEY, email TEXT NOT NULL, hashed_password TEXT NOT NULL,"
    " is_active BOOLEAN NOT NULL, is_superuser BOOLEAN NOT NULL, is_verified BOOLEAN NOT NULL,"
    " display_name TEXT NOT NULL)",
    "CREATE UNIQUE INDEX users_email ON users (lower(email))",
)


class Stores:
    """The database and the Redis of one test."""

    def __init__(self, tmp_path: Path) -> None:
        self.prefix = f"test-{uuid.uuid4().hex}:"
        self.redis = fakeredis.FakeServer()
        if REAL_DATABASE:
            self.name = f"auth_test_{uuid.uuid4().hex}"
            with psycopg.connect(REAL_DATABASE, autocommit=True) as conn:
                conn.execute(f"CREATE DATABASE {self.name}")
            self.database_url = urlunsplit(urlsplit(REAL_DATABASE)._replace(path=f"/{self.name}"))
        else:
            self.file = tmp_path / "users.db"
            self.database_url = "postgresql://app:secret@db:5432/app"
        self.redis_url = REAL_REDIS or "redis://redis:6379/0"
        for statement in USERS:
            self.rows(statement.format(uuid="UUID" if REAL_DATABASE else "CHAR(36)"))

    def rows(self, sql: str) -> list[tuple[Any, ...]]:
        if REAL_DATABASE:
            with psycopg.connect(self.database_url, autocommit=True) as conn:
                cursor = conn.execute(sql)
                return cursor.fetchall() if cursor.description else []
        with contextlib.closing(sqlite3.connect(self.file, isolation_level=None)) as db:
            return db.execute(sql).fetchall()

    def keys(self, part: str = "") -> list[str]:
        client = (
            redis.Redis.from_url(REAL_REDIS, decode_responses=True)
            if REAL_REDIS
            else fakeredis.FakeStrictRedis(server=self.redis, decode_responses=True)
        )
        return sorted(client.scan_iter(f"{self.prefix}{part}*"))

    def close(self) -> None:
        if REAL_DATABASE:
            with psycopg.connect(REAL_DATABASE, autocommit=True) as conn:
                conn.execute(f"DROP DATABASE {self.name} WITH (FORCE)")
        if REAL_REDIS:
            for key in self.keys():
                redis.Redis.from_url(REAL_REDIS).delete(key)


def _refuse_to_connect(*_a: Any) -> None:
    raise sqlite3.OperationalError("connection refused to app:secret")


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Stores]:
    state = Stores(tmp_path)
    if not REAL_DATABASE:
        create = sqlalchemy.ext.asyncio.create_async_engine

        def on_sqlite(url: Any, **options: Any) -> Any:
            engine = create(f"sqlite+aiosqlite:///{state.file}", poolclass=options["poolclass"])
            if url.port == 1:
                sqlalchemy.event.listen(engine.sync_engine, "do_connect", _refuse_to_connect)
            return engine

        monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", on_sqlite)
    if not REAL_REDIS:
        dead = fakeredis.FakeServer()
        dead.connected = False
        monkeypatch.setattr(
            redis.asyncio.Redis,
            "from_url",
            lambda url, **_k: fakeredis.FakeAsyncRedis(
                server=dead if url == DEAD_REDIS else state.redis
            ),
        )
    yield state
    state.close()


def _app(stores: Stores) -> FastAPI:
    auth = Auth(
        database_url=lambda: stores.database_url,
        redis_url=lambda: stores.redis_url,
        key_prefix=lambda: stores.prefix,
        session_seconds=600,
    )
    app = FastAPI()
    app.include_router(auth.router, prefix="/api/users")

    @app.api_route("/api/private", methods=["GET", "POST", "PUT"])
    def private(user: Annotated[AuthUser, Depends(auth.current_user)]) -> dict[str, str]:
        return {"name": user.display_name}

    return app


@pytest.fixture
def client(stores: Stores) -> Iterator[TestClient]:
    with TestClient(_app(stores), base_url="https://testserver") as made:
        yield made


ACCOUNT = {"email": "ada@example.com", "password": "correct horse", "display_name": "Ada"}


def _register(client: TestClient, **changes: Any) -> Any:
    return client.post("/api/users/register", json=ACCOUNT | changes)


def _login(client: TestClient, email: str = "ada@example.com", password: str = "correct horse"):
    return client.post("/api/users/login", data={"username": email, "password": password})


def test_an_account_registers_signs_in_and_signs_out(client, stores) -> None:
    made = _register(client, display_name="  Ada  ")
    assert made.status_code == 201, made.text
    assert made.json()["display_name"] == "Ada"
    assert "password" not in made.text and "hashed" not in made.text
    assert client.get("/api/private").status_code == 401

    signed_in = _login(client, email="ADA@example.com")
    assert signed_in.status_code == 204, signed_in.text
    cookie = signed_in.headers["set-cookie"].lower()
    for flag in ("session=", "httponly", "secure", "samesite=lax", "max-age=600"):
        assert flag in cookie
    (key,) = stores.keys()
    assert key.startswith(f"{stores.prefix}session:")
    assert client.get("/api/private").json() == {"name": "Ada"}
    assert client.get("/api/users/me").json()["email"] == "ada@example.com"

    token = client.cookies["session"]
    assert client.post("/api/users/logout").status_code == 204
    assert stores.keys() == []
    # A kept copy of the cookie is worth nothing after the sign-out.
    client.cookies.set("session", token)
    assert client.get("/api/private").status_code == 401


def test_the_password_is_stored_as_a_hash(client, stores) -> None:
    _register(client)
    ((stored,),) = stores.rows("SELECT hashed_password FROM users")
    assert stored.startswith("$argon2") and ACCOUNT["password"] not in stored


def test_a_wrong_password_and_an_unknown_email_answer_alike(client) -> None:
    _register(client)
    wrong = _login(client, password="wrong horse")
    unknown = _login(client, email="bob@example.com")
    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json())
    assert wrong.status_code == 400 and "set-cookie" not in wrong.headers


@pytest.mark.parametrize(
    "changes",
    [
        {"password": "short"},
        {"password": "x" * 129},
        {"password": "ada@example.com"},
    ],
)
def test_a_weak_password_makes_no_account(client, stores, changes) -> None:
    assert _register(client, **changes).status_code == 400
    assert stores.rows("SELECT count(*) FROM users") == [(0,)]


@pytest.mark.parametrize("name", ["", "   ", "x" * 41, "a\nb"])
def test_a_display_name_that_cannot_be_shown_is_refused(client, name) -> None:
    assert _register(client, display_name=name).status_code == 422


def test_one_email_has_one_account(client) -> None:
    assert _register(client).status_code == 201
    again = _register(client, email="Ada@Example.com")
    assert (again.status_code, again.json()["detail"]) == (400, "REGISTER_USER_ALREADY_EXISTS")


def test_nobody_grants_themselves_a_role(client, stores) -> None:
    made = _register(client, is_superuser=True, is_verified=True, is_active=False)
    assert made.status_code == 201
    _login(client)
    client.patch("/api/users/me", json={"is_superuser": True, "is_verified": True})
    assert stores.rows("SELECT is_active, is_superuser, is_verified FROM users") == [(1, 0, 0)]


def test_a_user_renames(client) -> None:
    _register(client)
    _login(client)
    renamed = client.patch("/api/users/me", json={"display_name": "  Ada L "})
    assert renamed.json()["display_name"] == "Ada L"
    assert client.get("/api/private").json() == {"name": "Ada L"}


@pytest.mark.parametrize(
    "changes",
    [
        {"password": "a longer secret"},
        {"email": "eve@example.com"},
        {"display_name": "Ada", "password": "a longer secret"},
        {"display_name": None},
    ],
)
def test_a_session_changes_no_password_and_no_email(client, stores, changes) -> None:
    """A stolen session must not become a taken account."""
    _register(client)
    _login(client)
    before = stores.rows("SELECT email, hashed_password FROM users")
    assert client.patch("/api/users/me", json=changes).status_code == 422
    assert stores.rows("SELECT email, hashed_password FROM users") == before


def test_a_password_check_does_not_stop_the_other_requests(stores, monkeypatch) -> None:
    hashing, answered = threading.Event(), threading.Event()
    held = []

    def slow(_self: Any, _password: str) -> str:  # the hash that an unknown e-mail costs
        hashing.set()
        held.append(answered.wait(5))  # False: the other request waited for this hash
        return "unused"

    monkeypatch.setattr(PasswordHelper, "hash", slow)

    async def both() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=_app(stores))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as made:
            form = {"username": "nobody@example.com", "password": "correct horse"}
            login = asyncio.create_task(made.post("/api/users/login", data=form))
            while not hashing.is_set():
                await asyncio.sleep(0.01)
            other = await made.get("/api/private")
            answered.set()
            return other.status_code, (await login).status_code

    assert asyncio.run(both()) == (401, 400)
    assert held == [True]


def test_bytes_that_no_store_takes_are_a_refusal_not_an_outage(client) -> None:
    _register(client)
    assert _login(client, email="ada\x00@example.com").status_code == 400
    surrogate = (
        b'{"email": "eve@example.com", "display_name": "E", "password": "long enough \\ud800"}'
    )
    made = client.post(
        "/api/users/register", content=surrogate, headers={"Content-Type": "application/json"}
    )
    assert made.status_code in (400, 422), made.text


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "https://testserver.evil"])
def test_a_page_of_another_origin_changes_nothing(client, stores, origin) -> None:
    headers = {"Origin": origin}
    assert client.post("/api/users/register", json=ACCOUNT, headers=headers).status_code == 403
    _register(client)
    form = {"username": ACCOUNT["email"], "password": ACCOUNT["password"]}
    assert client.post("/api/users/login", data=form, headers=headers).status_code == 403
    _login(client)
    assert client.post("/api/private", headers=headers).status_code == 403
    assert client.put("/api/private", headers=headers).status_code == 403
    assert client.post("/api/users/logout", headers=headers).status_code == 403
    assert client.get("/api/private", headers=headers).status_code == 200


def test_the_page_of_the_app_changes_data(client) -> None:
    headers = {"Origin": "https://testserver"}
    assert client.post("/api/users/register", json=ACCOUNT, headers=headers).status_code == 201
    _login(client)
    assert client.post("/api/private", headers=headers).status_code == 200


@pytest.mark.parametrize("store", ["database_url", "redis_url"])
def test_without_an_address_accounts_answer_503(stores, store) -> None:
    setattr(stores, store, "")
    with TestClient(_app(stores), base_url="https://testserver") as client:
        answer = _login(client)
    assert (answer.status_code, answer.json()["detail"]) == (503, "Account store unavailable")


@pytest.mark.parametrize("store", ["database_url", "redis_url"])
def test_a_store_that_does_not_answer_is_503_and_names_no_password(stores, caplog, store) -> None:
    with TestClient(_app(stores), base_url="https://testserver") as client:
        assert _register(client).status_code == 201
        assert _login(client).status_code == 204
        setattr(stores, store, DEAD_DATABASE if store == "database_url" else DEAD_REDIS)
        assert client.get("/api/private").status_code == 503
        assert _login(client).status_code == 503
    assert "secret" not in caplog.text


def test_many_requests_at_once_on_a_fresh_database_are_all_answered(stores) -> None:
    """The first connections open from the loop of the requests and from the hashing threads."""

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=_app(stores))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as made:
            accounts = [ACCOUNT | {"email": f"user{number}@example.com"} for number in range(6)]
            registered = await asyncio.gather(
                *(made.post("/api/users/register", json=account) for account in accounts)
            )
            signed_in = await asyncio.gather(
                *(
                    made.post(
                        "/api/users/login",
                        data={"username": account["email"], "password": account["password"]},
                    )
                    for account in accounts
                )
            )
            answers = await asyncio.gather(*(made.get("/api/private") for _ in range(12)))
            return [response.status_code for response in [*registered, *signed_in, *answers]]

    assert asyncio.run(asyncio.wait_for(run(), 60)) == [201] * 6 + [204] * 6 + [200] * 12
