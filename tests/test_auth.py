"""`infra2_sdk.auth` through its routes: on SQLite and a fake Redis, or on real stores."""

import asyncio
import contextlib
import io
import logging
import os
import runpy
import sqlite3
import sys
import threading
import uuid
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit

import bcrypt
import fakeredis
import httpx
import psycopg
import pytest
import redis
import redis.asyncio
import redis.exceptions
import sqlalchemy.engine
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
    "CREATE TABLE api_keys (id {uuid} PRIMARY KEY,"
    " user_id {uuid} NOT NULL REFERENCES users (id) ON DELETE CASCADE,"
    " name TEXT NOT NULL, prefix TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,"
    " scope TEXT, expires_at {ts}, created_at {ts} NOT NULL, revoked_at {ts})",
    "CREATE INDEX ix_api_keys_user_id ON api_keys (user_id)",
    "CREATE TABLE oauth_accounts (id {uuid} PRIMARY KEY,"
    " user_id {uuid} NOT NULL REFERENCES users (id) ON DELETE CASCADE,"
    " oauth_name TEXT NOT NULL, account_id TEXT NOT NULL, account_email TEXT NOT NULL)",
    "CREATE INDEX ix_oauth_accounts_user_id ON oauth_accounts (user_id)",
    "CREATE UNIQUE INDEX ix_oauth_accounts_oauth_name_account_id"
    " ON oauth_accounts (oauth_name, account_id)",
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
            self.rows(
                statement.format(
                    uuid="UUID" if REAL_DATABASE else "CHAR(36)",
                    ts="TIMESTAMPTZ" if REAL_DATABASE else "TIMESTAMP",
                )
            )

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


def _enforce_references(connection: Any, _record: Any) -> None:
    connection.cursor().execute("PRAGMA foreign_keys=ON")  # off by default in SQLite


def _refuse_to_connect(*_a: Any) -> None:
    raise psycopg.OperationalError("connection failed: connection refused to app:secret")


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Stores]:
    state = Stores(tmp_path)
    if not REAL_DATABASE:
        create = sqlalchemy.ext.asyncio.create_async_engine

        def on_sqlite(url: Any, **options: Any) -> Any:
            kwargs: dict[str, Any] = {"hide_parameters": options["hide_parameters"]}
            if "poolclass" in options:
                kwargs["poolclass"] = options["poolclass"]
            engine = create(f"sqlite+aiosqlite:///{state.file}", **kwargs)
            sqlalchemy.event.listen(engine.sync_engine, "connect", _enforce_references)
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


def _auth(stores: Stores, **options: Any) -> Auth:
    return Auth(
        database_url=lambda: stores.database_url,
        redis_url=lambda: stores.redis_url,
        key_prefix=lambda: stores.prefix,
        **{"session_seconds": 600, "register_limit": "100/hour"} | options,
    )


def _app(stores: Stores, auth: Auth | None = None, **options: Any) -> FastAPI:
    auth = auth or _auth(stores, **options)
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


@contextlib.contextmanager
def _browser(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url="https://testserver") as made:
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
    assert len(stores.keys("session:")) == 1
    assert client.get("/api/private").json() == {"name": "Ada"}
    assert client.get("/api/users/me").json()["email"] == "ada@example.com"

    token = client.cookies["session"]
    assert client.post("/api/users/logout").status_code == 204
    assert stores.keys("session") == []  # the session and the list that named it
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
    change = {"old_password": ACCOUNT["password"], "new_password": "a longer secret"}
    assert client.post("/api/users/me/password", json=change, headers=headers).status_code == 403
    for path in ("/api/users/logout", "/api/users/logout-all"):
        assert client.post(path, headers=headers).status_code == 403
    assert client.delete("/api/users/me", headers=headers).status_code == 403
    assert client.get("/api/private", headers=headers).status_code == 200


def test_the_page_of_the_app_changes_data(client) -> None:
    headers = {"Origin": "https://testserver"}
    assert client.post("/api/users/register", json=ACCOUNT, headers=headers).status_code == 201
    _login(client)
    assert client.post("/api/private", headers=headers).status_code == 200


@pytest.mark.parametrize("site", ["same-origin", "none", "SAME-ORIGIN", " None "])
def test_a_proxy_rewriting_host_passes_with_allowed_sec_fetch_site(client, site) -> None:
    headers = {
        "Host": "internal.service:8000",
        "Origin": "https://app.example",
        "Sec-Fetch-Site": site,
    }
    assert client.post("/api/users/register", json=ACCOUNT, headers=headers).status_code == 201
    _login(client)
    assert client.post("/api/private", headers=headers).status_code == 200


@pytest.mark.parametrize("site", ["cross-site", "same-site", "unknown", "CROSS-SITE"])
def test_a_disallowed_sec_fetch_site_is_refused_on_writes_and_exempt_on_reads(client, site) -> None:
    _register(client)
    _login(client)
    headers = {"Origin": "https://testserver", "Sec-Fetch-Site": site}
    assert client.post("/api/private", headers=headers).status_code == 403
    assert client.put("/api/private", headers=headers).status_code == 403
    assert client.get("/api/private", headers=headers).status_code == 200


def test_duplicate_sec_fetch_site_headers_are_refused(client) -> None:
    _register(client)
    _login(client)
    headers = [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")]
    assert client.post("/api/private", headers=headers).status_code == 403


def test_without_sec_fetch_site_foreign_origin_is_refused_even_with_x_forwarded_host(
    client,
) -> None:
    _register(client)
    _login(client)
    foreign = {
        "Origin": "https://evil.example",
        "X-Forwarded-Host": "evil.example",
    }
    assert client.post("/api/private", headers=foreign).status_code == 403
    matching = {"Origin": "https://testserver"}
    assert client.post("/api/private", headers=matching).status_code == 200
    blank_site = {"Sec-Fetch-Site": "   "} | foreign
    assert client.post("/api/private", headers=blank_site).status_code == 403


def test_an_account_deleted_between_the_read_and_the_write_is_401(client, stores) -> None:
    _register(client)
    _login(client)

    def delete_first(_conn: Any, _cursor: Any, statement: str, *_a: Any) -> None:
        if statement.startswith("UPDATE users"):
            stores.rows("DELETE FROM users")

    event, engines = "before_cursor_execute", sqlalchemy.engine.Engine
    sqlalchemy.event.listen(engines, event, delete_first)
    try:
        answer = client.patch("/api/users/me", json={"display_name": "Ada L"})
    finally:
        sqlalchemy.event.remove(engines, event, delete_first)
    assert answer.status_code == 401, answer.text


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


def _change(client: TestClient, old: str, new: str) -> Any:
    body = {"old_password": old, "new_password": new}
    return client.post("/api/users/me/password", json=body)


def _delete(client: TestClient, password: str = ACCOUNT["password"]) -> Any:
    return client.request("DELETE", "/api/users/me", json={"password": password})


def test_a_new_password_needs_the_old_one_and_ends_the_other_sessions(stores) -> None:
    app = _app(stores)
    with _browser(app) as here, _browser(app) as elsewhere:
        assert _register(here).status_code == 201
        assert _login(here).status_code == _login(elsewhere).status_code == 204
        assert _change(here, "wrong horse", "a longer secret").status_code == 400
        weak = _change(here, ACCOUNT["password"], "short")
        assert (weak.status_code, weak.json()["detail"]["code"]) == (
            400,
            "UPDATE_USER_INVALID_PASSWORD",
        )
        assert elsewhere.get("/api/private").status_code == 200  # nothing changed yet

        changed = _change(here, ACCOUNT["password"], "a longer secret")
        assert changed.status_code == 204, changed.text
        assert here.get("/api/private").status_code == 200  # a new session of its own
        assert elsewhere.get("/api/private").status_code == 401
        assert _login(elsewhere).status_code == 400
        assert _login(elsewhere, password="a longer secret").status_code == 204
    assert len(stores.keys("session:")) == 2


def test_sessions_that_cannot_be_ended_leave_the_password_as_it_was(client, monkeypatch) -> None:
    _register(client)
    _login(client)

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise redis.exceptions.ConnectionError("gone")

    monkeypatch.setattr(redis.asyncio.Redis, "zrange", refuse)
    assert _change(client, ACCOUNT["password"], "a longer secret").status_code == 503
    assert _login(client, password="a longer secret").status_code == 400
    assert _login(client).status_code == 204


def test_an_old_password_that_is_no_text_is_wrong_not_an_outage(client) -> None:
    _register(client)
    _login(client)
    for old in (b"\\ud800 and more", b"\\u0000 and more"):
        answer = client.post(
            "/api/users/me/password",
            content=b'{"old_password": "' + old + b'", "new_password": "a longer secret"}',
            headers={"content-type": "application/json"},
        )
        assert answer.status_code == 400, answer.text
    assert client.get("/api/private").status_code == 200


def test_signing_out_everywhere_ends_each_session_of_that_account_only(stores) -> None:
    app = _app(stores)
    with _browser(app) as here, _browser(app) as elsewhere, _browser(app) as other:
        assert _register(here).status_code == 201
        assert _register(other, email="bob@example.com").status_code == 201
        assert _login(here).status_code == _login(elsewhere).status_code == 204
        assert _login(other, email="bob@example.com").status_code == 204

        assert here.post("/api/users/logout-all").status_code == 204
        assert here.get("/api/private").status_code == 401
        assert elsewhere.get("/api/private").status_code == 401
        assert other.get("/api/private").status_code == 200


def test_a_deleted_account_takes_its_sessions_and_tells_the_app(stores) -> None:
    told: list[str] = []

    class Hooks:
        async def on_before_delete(self, user: Any, request: Any = None) -> None:
            told.append(f"before {user.email}")

        async def on_after_delete(self, user: Any, request: Any = None) -> None:
            told.append(f"after {user.email}")

    app = _app(stores, hooks=Hooks)
    with _browser(app) as here, _browser(app) as elsewhere:
        assert _register(here).status_code == 201
        assert _login(here).status_code == _login(elsewhere).status_code == 204
        refused = _delete(here, "not the password")  # a session alone deletes nothing
        assert (refused.status_code, refused.json()["detail"]) == (400, "Wrong password")
        assert told == [] and elsewhere.get("/api/private").status_code == 200
        deleted = _delete(here)
        assert deleted.status_code == 204, deleted.text
        assert 'session=""' in deleted.headers["set-cookie"]
        assert elsewhere.get("/api/private").status_code == 401
        assert _login(here).status_code == 400
        assert _register(here).status_code == 201  # the email is free again
    assert told == ["before ada@example.com", "after ada@example.com"]
    assert stores.keys("session") == []


def test_wrong_passwords_are_limited_by_email_and_caller(stores) -> None:
    app = _app(stores, login_limit="3/minute", client_address=lambda r: r.headers["x-caller"])
    with _browser(app) as client:
        client.headers["x-caller"] = "one"
        _register(client)
        for _ in range(3):
            assert _login(client, password="wrong horse").status_code == 400
        refused = _login(client)  # the right password too
        assert refused.status_code == 429
        assert 0 < int(refused.headers["retry-after"]) <= 60
        assert _login(client, email="ADA@example.com").status_code == 429  # one email
        assert _login(client, email="bob@example.com").status_code == 400  # another one
        client.headers["x-caller"] = "two"  # nobody locks another caller out
        assert _login(client).status_code == 204
    assert "@" not in " ".join(stores.keys())


def test_the_right_password_forgets_the_earlier_mistakes(stores) -> None:
    with _browser(_app(stores, login_limit="3/minute")) as client:
        _register(client)
        for _ in range(3):
            assert _login(client, password="wrong horse").status_code == 400
            assert _login(client, password="wrong horse").status_code == 400
            assert _login(client).status_code == 204


def test_guesses_sent_at_once_are_counted_before_any_password_is_read(stores) -> None:
    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=_app(stores, login_limit="3/minute"))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as made:
            assert (await made.post("/api/users/register", json=ACCOUNT)).status_code == 201
            form = {"username": ACCOUNT["email"], "password": "wrong horse"}
            answers = await asyncio.gather(
                *(made.post("/api/users/login", data=form) for _ in range(12))
            )
            return sorted(answer.status_code for answer in answers)

    assert asyncio.run(run()) == [400] * 3 + [429] * 9


def test_the_old_password_of_a_change_is_limited_like_a_sign_in(stores) -> None:
    with _browser(_app(stores, login_limit="2/minute")) as client:
        _register(client)
        _login(client)
        for _ in range(2):
            assert _change(client, "wrong horse", "a longer secret").status_code == 400
        assert _change(client, ACCOUNT["password"], "a longer secret").status_code == 429


def test_sign_ups_of_one_caller_are_limited(stores) -> None:
    with _browser(_app(stores, register_limit="2/hour")) as client:
        answers = [_register(client, email=f"u{n}@example.com").status_code for n in range(3)]
    assert answers == [201, 201, 429]
    assert stores.rows("SELECT count(*) FROM users") == [(2,)]


def test_a_closed_app_takes_no_sign_up(stores) -> None:
    with _browser(_app(stores, registration="closed")) as client:
        assert _register(client).status_code == 404
    assert stores.rows("SELECT count(*) FROM users") == [(0,)]


def test_the_first_account_is_the_only_one_that_signs_up(stores) -> None:
    with _browser(_app(stores, registration="first")) as client:
        assert _register(client).status_code == 201
        second = _register(client, email="bob@example.com")
        assert (second.status_code, second.json()["detail"]) == (403, "Registration is closed")
    assert stores.rows("SELECT count(*) FROM users") == [(1,)]


@pytest.mark.skipif(not REAL_DATABASE, reason="two writers at once need Postgres")
@pytest.mark.parametrize("isolation", ["read committed", "repeatable read"])
def test_two_first_accounts_at_once_make_one(stores, isolation) -> None:
    stores.rows(f"ALTER DATABASE {stores.name} SET default_transaction_isolation = '{isolation}'")

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=_app(stores, registration="first"))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as made:
            accounts = [ACCOUNT | {"email": f"u{n}@example.com"} for n in range(6)]
            answers = await asyncio.gather(
                *(made.post("/api/users/register", json=account) for account in accounts)
            )
            return sorted(answer.status_code for answer in answers)

    assert asyncio.run(run()) == [201] + [403] * 5


@pytest.mark.parametrize(
    "options",
    [
        {"registration": "invite"},
        {"login_limit": "often"},
        {"account_login_limit": "often"},
        {"account_login_limit": "10/minute;20/day"},
        {"register_limit": ""},
    ],
)
def test_a_policy_that_means_nothing_is_refused_at_the_start(stores, options) -> None:
    with pytest.raises(ValueError):
        _auth(stores, **options)


def test_what_happens_to_an_account_is_logged_without_its_email(stores, caplog) -> None:
    caplog.set_level(logging.INFO, logger="infra2_sdk.auth")
    with _browser(_app(stores, login_limit="1/minute")) as client:
        _register(client)
        _login(client, password="wrong horse")
        _login(client)
        _login(client, email="bob@example.com")
    for event in ("registered", "sign_in_failed", "login_limited"):
        assert f"auth event={event} " in caplog.text
    assert "example.com" not in caplog.text and "testclient" not in caplog.text


def test_the_reset_routes_of_the_library_end_the_sessions(stores) -> None:
    """The library's own feature, mounted by the App with its secret and its mail hook."""
    mailed: list[str] = []

    class Hooks:
        reset_password_token_secret = "a secret of the app, long enough for a signature"

        async def on_after_forgot_password(
            self, user: Any, token: str, request: Any = None
        ) -> None:
            mailed.append(token)

    auth = _auth(stores, hooks=Hooks)
    app = _app(stores, auth)
    app.include_router(auth.library.get_reset_password_router(), prefix="/api/users")
    with _browser(app) as client, _browser(app) as anyone:
        _register(client)
        _login(client)
        asked = anyone.post("/api/users/forgot-password", json={"email": ACCOUNT["email"]})
        assert asked.status_code == 202, asked.text
        body = {"token": mailed[0], "password": "a longer secret"}
        assert anyone.post("/api/users/reset-password", json=body).status_code == 200
        assert client.get("/api/private").status_code == 401
        assert _login(anyone, password="a longer secret").status_code == 204


def test_the_operator_makes_an_account_and_takes_its_access(stores, monkeypatch, capsys) -> None:
    auth = _auth(stores, registration="closed")  # the policy does not bind the operator
    monkeypatch.setattr(sys.modules[__name__], "OPERATED", auth, raising=False)

    def command(*args: str) -> None:
        """``python -m infra2_sdk.auth``, run in this process, where the stores of the test are."""
        monkeypatch.setattr(sys, "argv", ["auth", f"{__name__}:OPERATED", *args])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # the module is imported already
            runpy.run_module("infra2_sdk.auth", run_name="__main__")

    def operate(action: str, password: str = "", *more: str) -> None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
        command(action, "--email", ACCOUNT["email"], *more)

    operate("create", ACCOUNT["password"], "--name", "Ada")
    user_id = capsys.readouterr().out.split()[-1]
    assert uuid.UUID(user_id)
    with _browser(_app(stores, auth)) as client:
        assert _login(client).status_code == 204
        operate("password", "a longer secret")
        assert client.get("/api/private").status_code == 401
        assert _login(client, password="a longer secret").status_code == 204
        operate("disable")
        assert client.get("/api/private").status_code == 401
        assert _login(client, password="a longer secret").status_code == 400
        operate("enable")
        assert _login(client, password="a longer secret").status_code == 204

    with pytest.raises(SystemExit, match="already"):
        operate("create", ACCOUNT["password"], "--name", "Ada")
    with pytest.raises(SystemExit, match="characters"):
        operate("password", "short")
    with pytest.raises(SystemExit, match="No account"):
        command("disable", "--email", "bob@example.com")


def _hash(password: str) -> str:
    return PasswordHelper().hash(password)


def _set_hash(stores: Stores, password: str) -> None:
    """The password changes under the App: a reset elsewhere, or an operator without Redis."""
    stores.rows(f"UPDATE users SET hashed_password = '{_hash(password)}'")


def test_a_session_of_an_earlier_password_is_no_session(client, stores) -> None:
    _register(client)
    _login(client)
    assert client.get("/api/private").status_code == 200
    _set_hash(stores, "set by another path")  # the session and its list are still there
    assert len(stores.keys("session:")) == 1
    assert client.get("/api/private").status_code == 401


def test_a_change_that_another_change_passed_writes_nothing(stores) -> None:
    """Between the check of the old password and the write, another change is committed."""
    other = _hash("the other change")

    class Hooks:
        async def validate_password(self, password: str, user: Any) -> None:
            if password == "a longer secret":
                stores.rows(f"UPDATE users SET hashed_password = '{other}'")

    with _browser(_app(stores, hooks=Hooks)) as client:
        _register(client)
        _login(client)
        answer = _change(client, ACCOUNT["password"], "a longer secret")
        assert (answer.status_code, answer.json()["detail"]) == (400, "Wrong password")
    assert stores.rows("SELECT hashed_password FROM users") == [(other,)]


@pytest.mark.skipif(not REAL_DATABASE, reason="SQLite locks no row")
def test_of_two_changes_at_once_one_holds(stores, monkeypatch) -> None:
    app = _app(stores)
    with _browser(app) as client:
        _register(client)
    slow, both = PasswordHelper.hash, threading.Barrier(2, timeout=5)

    def together(self: Any, password: str) -> str:
        made = slow(self, password)
        both.wait()  # both have checked the old password; neither has written
        return made

    async def run() -> tuple[list[int], list[int]]:
        transport = httpx.ASGITransport(app=app)
        options = {"transport": transport, "base_url": "https://testserver"}
        async with httpx.AsyncClient(**options) as one, httpx.AsyncClient(**options) as two:
            form = {"username": ACCOUNT["email"], "password": ACCOUNT["password"]}
            for each in (one, two):
                assert (await each.post("/api/users/login", data=form)).status_code == 204
            monkeypatch.setattr(PasswordHelper, "hash", together)
            news = ("the first new secret", "the second new secret")
            changes = await asyncio.gather(
                *(
                    each.post(
                        "/api/users/me/password",
                        json={"old_password": ACCOUNT["password"], "new_password": new},
                    )
                    for each, new in zip((one, two), news, strict=True)
                )
            )
            monkeypatch.setattr(PasswordHelper, "hash", slow)
            logins = [
                await one.post("/api/users/login", data=form | {"password": new}) for new in news
            ]
            return [a.status_code for a in changes], [a.status_code for a in logins]

    changed, signs_in = asyncio.run(run())
    assert sorted(changed) == [204, 400]
    assert [204 if code == 204 else 400 for code in changed] == signs_in  # the one that was told so


@pytest.mark.skipif(not REAL_DATABASE, reason="SQLite lowers ASCII only")
def test_the_count_of_an_email_follows_the_lookup_of_it(stores) -> None:
    """Postgres lowers U+0130 to `i` and Python to two characters: one account, one count."""
    with _browser(_app(stores, login_limit="3/minute")) as client:
        _register(client, email="iris@example.com")
        assert _login(client, email="\u0130ris@example.com").status_code == 204
        for email in ("\u0130ris@example.com", "iris@example.com", "IRIS@example.com"):
            assert _login(client, email, "not the password").status_code == 400
        assert _login(client, "iris@example.com", "not the password").status_code == 429
        assert _login(client, "\u0130ris@example.com").status_code == 429


def test_an_account_that_a_row_of_the_app_names_is_not_deleted(client, stores) -> None:
    _register(client)
    _login(client)
    uid = "UUID" if REAL_DATABASE else "CHAR(36)"
    stores.rows(f"CREATE TABLE notes (owner {uid} REFERENCES users (id))")
    stores.rows("INSERT INTO notes SELECT id FROM users")
    answer = _delete(client)
    assert answer.status_code == 409, answer.text
    assert client.get("/api/private").status_code == 200  # the account and its session stay
    stores.rows("DELETE FROM notes")
    assert _delete(client).status_code == 204


def test_a_rule_of_the_app_on_the_table_is_a_fault_that_quotes_no_row(client, stores) -> None:
    if REAL_DATABASE:
        stores.rows("ALTER TABLE users ADD CONSTRAINT named CHECK (display_name <> 'Nobody')")
    else:
        for write in ("INSERT", "UPDATE"):
            stores.rows(
                f"CREATE TRIGGER named_{write} BEFORE {write} ON users"
                " WHEN NEW.display_name = 'Nobody' BEGIN SELECT RAISE(ABORT, 'named'); END"
            )
    _register(client, email="bob@example.com")
    _login(client, email="bob@example.com")
    for write in (
        lambda: _register(client, display_name="Nobody"),
        lambda: client.patch("/api/users/me", json={"display_name": "Nobody"}),
    ):
        # A fault of the App: 500, and not "this email is used".
        with pytest.raises(RuntimeError, match="a rule of the table users") as caught:
            write()
        # A log prints this error and nothing behind it, and it quotes no value of the row.
        assert caught.value.__suppress_context__ and caught.value.__cause__ is None
        said = str(caught.value)
        assert "argon2" not in said and "Nobody" not in said and "DETAIL" not in said


def test_the_log_of_a_store_that_refuses_a_write_holds_no_value(client, stores, caplog) -> None:
    if REAL_DATABASE:
        stores.rows(f"ALTER DATABASE {stores.name} SET default_transaction_read_only = on")
    else:
        stores.file.chmod(0o444)
    # A read-only database is not an unreachable store: it stays 500 and leaks no row values.
    with pytest.raises(sqlalchemy.exc.DBAPIError) as caught:
        _register(client, display_name="Very Private Name")
    said = str(caught.value)
    assert "Very Private Name" not in said and "argon2id" not in said


def test_a_write_when_store_drops_is_503_and_logs_no_value(client, monkeypatch, caplog) -> None:
    async def drop_write(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlalchemy.exc.OperationalError(
            "INSERT INTO users ...",
            {},
            psycopg.errors.AdminShutdown(
                "terminating connection\nDETAIL: Very Private Name argon2id"
            ),
        )

    monkeypatch.setattr(sqlalchemy.ext.asyncio.AsyncSession, "commit", drop_write)
    with caplog.at_level(logging.WARNING, logger="infra2_sdk.auth"):
        answer = _register(client, display_name="Very Private Name")
    assert (answer.status_code, answer.json()["detail"]) == (503, "Account store unavailable")
    assert "account store unavailable" in caplog.text
    assert "Very Private Name" not in caplog.text and "argon2id" not in caplog.text


def test_schema_timeout_deadlock_and_redis_auth_errors_are_not_503(
    stores, client, monkeypatch
) -> None:
    # Missing column on `users` must surface as 500, never 503 "Account store unavailable".
    if REAL_DATABASE:
        stores.rows("ALTER TABLE users DROP COLUMN display_name")
        with pytest.raises(sqlalchemy.exc.ProgrammingError):
            _register(client)
    else:
        stores.rows("ALTER TABLE users DROP COLUMN display_name")
        with pytest.raises(sqlalchemy.exc.OperationalError, match="display_name"):
            _register(client)

    # Statement timeout and deadlock wrapped by SQLAlchemy must not become 503.
    for pg_exc in (
        psycopg.errors.QueryCanceled("statement timeout"),
        psycopg.errors.DeadlockDetected("deadlock detected"),
    ):

        async def fail_pg(*_args: Any, _exc: Exception = pg_exc, **_kwargs: Any) -> Any:
            raise sqlalchemy.exc.OperationalError("SELECT 1", {}, _exc)

        monkeypatch.setattr(sqlalchemy.ext.asyncio.AsyncSession, "execute", fail_pg)
        with pytest.raises(sqlalchemy.exc.OperationalError):
            _login(client)

    # Redis AuthenticationError must not become 503.
    async def fail_redis(*_args: Any, **_kwargs: Any) -> Any:
        raise redis.exceptions.AuthenticationError("invalid password")

    monkeypatch.setattr(redis.asyncio.Redis, "get", fail_redis)
    client.cookies.set("session", "tok")
    with pytest.raises(redis.exceptions.AuthenticationError):
        client.get("/api/private")


def test_a_disabled_account_counts_each_attempt(stores) -> None:
    with _browser(_app(stores, login_limit="3/minute")) as client:
        _register(client)
        stores.rows("UPDATE users SET is_active = false")
        assert [_login(client).status_code for _ in range(4)] == [400, 400, 400, 429]


def test_a_limit_is_one_rate(stores) -> None:
    with pytest.raises(ValueError, match="one rate"):
        _auth(stores, login_limit="10/minute;20/day")


def test_a_form_that_decodes_to_no_text_is_a_wrong_password(client) -> None:
    _register(client)
    head = 'Content-Disposition: form-data; name="{}"'
    parts = [("username", ACCOUNT["email"]), ("password", "\\ud800 and more")]
    body = "".join(f"--x\r\n{head.format(name)}\r\n\r\n{value}\r\n" for name, value in parts)
    answer = client.post(
        "/api/users/login",
        content=f"{body}--x--\r\n".encode(),
        headers={"content-type": "multipart/form-data; boundary=x; charset=unicode_escape"},
    )
    assert answer.status_code == 400, answer.text


def test_a_shorter_session_time_leaves_the_earlier_sessions_on_the_list(stores) -> None:
    with _browser(_app(stores, session_seconds=600)) as early:
        _register(early)
        _login(early)
        with _browser(_app(stores, session_seconds=30)) as late:
            _login(late)
            (listing,) = stores.keys("sessions:")
            client = (
                redis.Redis.from_url(REAL_REDIS)
                if REAL_REDIS
                else fakeredis.FakeStrictRedis(server=stores.redis)
            )
            assert client.ttl(listing) > 500
            assert late.post("/api/users/logout-all").status_code == 204
        assert early.get("/api/private").status_code == 401


@pytest.mark.skipif(not REAL_DATABASE, reason="two writers at once need Postgres")
def test_two_sign_ins_at_once_of_a_hash_to_upgrade_both_hold(stores, monkeypatch) -> None:
    app = _app(stores)
    with _browser(app) as client:
        _register(client)
    old = bcrypt.hashpw(ACCOUNT["password"].encode(), bcrypt.gensalt(rounds=4)).decode()
    stores.rows(f"UPDATE users SET hashed_password = '{old}'")
    verify, both, seen = PasswordHelper.verify_and_update, threading.Barrier(2, timeout=5), []

    def together(self: Any, password: str, held: str) -> Any:
        checked = verify(self, password, held)
        seen.append(held)
        if len(seen) <= 2:
            both.wait()  # both have read the old hash; neither has written the new one
        return checked

    monkeypatch.setattr(PasswordHelper, "verify_and_update", together)

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as made:
            form = {"username": ACCOUNT["email"], "password": ACCOUNT["password"]}
            answers = await asyncio.gather(
                *(made.post("/api/users/login", data=form) for _ in range(2))
            )
            return [answer.status_code for answer in answers]

    assert asyncio.run(run()) == [204, 204]
    assert stores.rows("SELECT hashed_password FROM users")[0][0].startswith("$argon2")


def test_a_refused_attempt_asks_the_database_nothing(stores) -> None:
    with _browser(_app(stores, login_limit="1/minute")) as client:
        _register(client)
        assert _login(client, password="not the password").status_code == 400
        opened: list[Any] = []

        def note(connection: Any) -> None:
            opened.append(connection)

        sqlalchemy.event.listen(sqlalchemy.engine.Engine, "engine_connect", note)
        try:
            assert _login(client, password="not the password").status_code == 429
        finally:
            sqlalchemy.event.remove(sqlalchemy.engine.Engine, "engine_connect", note)
    assert opened == []


@pytest.mark.skipif(not REAL_DATABASE, reason="SQLite locks no row")
def test_a_row_of_the_app_can_be_added_while_the_password_is_written(client, stores) -> None:
    _register(client)
    _login(client)
    stores.rows("CREATE TABLE notes (owner UUID REFERENCES users (id))")
    with psycopg.connect(stores.database_url) as other:  # an open transaction of the App
        other.execute("INSERT INTO notes SELECT id FROM users")
        assert _change(client, ACCOUNT["password"], "a longer secret").status_code == 204


def test_app_and_auth_share_one_pool_and_handle_20_concurrent_sign_ins_and_queries(
    stores: Stores, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#505: one pooled engine in the process; 20 concurrent sign-ins and App queries succeed."""
    import sqlalchemy.pool

    from infra2_sdk.storage import Postgres

    stores.rows("CREATE TABLE items (id INT PRIMARY KEY, title TEXT NOT NULL)")
    stores.rows("INSERT INTO items (id, title) VALUES (1, 'one')")
    db = Postgres(url=stores.database_url)
    auth = _auth(stores)
    app = _app(stores, auth)
    engines_seen: list[int] = []
    pooled_created = 0
    real_create = sqlalchemy.ext.asyncio.create_async_engine

    def _counting_create(url: Any, **options: Any) -> Any:
        nonlocal pooled_created
        if options.get("poolclass") is not sqlalchemy.pool.NullPool:
            pooled_created += 1
        return real_create(url, **options)

    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _counting_create)

    @app.get("/api/items")
    async def list_items() -> dict[str, Any]:
        engines_seen.append(id(db.async_engine()))
        async with db.async_session() as session:
            row = (await session.execute(sqlalchemy.text("SELECT id, title FROM items"))).one()
        return {"id": row[0], "title": row[1]}

    with caplog.at_level(logging.ERROR):
        with _browser(app) as setup_client:
            assert _register(setup_client).status_code == 201

        async def run() -> tuple[list[int], int]:
            nonlocal pooled_created
            # Reset count after setup_client's TestClient event loop exited.
            await Postgres.aclose_engines()
            pooled_created = 0
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="https://testserver"
            ) as client:
                form = {"username": ACCOUNT["email"], "password": ACCOUNT["password"]}
                tasks = [
                    client.post("/api/users/login", data=form)
                    if i % 2 == 0
                    else client.get("/api/items")
                    for i in range(20)
                ]
                responses = await asyncio.gather(*tasks)
                app_engine_id = id(db.async_engine())
                return [r.status_code for r in responses], app_engine_id

        Postgres.close_pools()
        try:
            statuses, app_engine_id = asyncio.run(asyncio.wait_for(run(), 60))
            expected = [204 if i % 2 == 0 else 200 for i in range(20)]
            assert statuses == expected
            assert set(engines_seen) == {app_engine_id}
            assert pooled_created == 1
        finally:
            Postgres.close_pools()
    assert "MissingGreenlet" not in caplog.text


@pytest.mark.skipif(not REAL_DATABASE, reason="requires live PostgreSQL")
def test_auth_uses_postgres_default_statement_timeout_not_5s(stores: Stores) -> None:
    """#505: auth takes Postgres's engine (30s statement_timeout), not a hardcoded 5s timeout."""
    from infra2_sdk.storage import Postgres

    async def run() -> str:
        db = Postgres(url=stores.database_url)
        async with db.async_session() as session:
            val = await session.scalar(sqlalchemy.text("SHOW statement_timeout"))
        await Postgres.aclose_engines()
        return str(val)

    assert asyncio.run(run()) == "30s"


def test_auth_requires_postgres_or_database_url(stores: Stores) -> None:
    with pytest.raises(ValueError, match="pass postgres or database_url"):
        Auth(redis_url=lambda: stores.redis_url, key_prefix=lambda: stores.prefix)


@pytest.mark.skipif(not REAL_DATABASE, reason="requires live PostgreSQL")
def test_auth_with_shared_postgres_reuses_single_engine_and_applies_limits(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#505: passing postgres= to Auth shares one engine and preserves custom pool/timeout."""
    import sqlalchemy.pool

    from infra2_sdk.storage import Postgres

    auth_timeouts: list[str] = []
    auth_engine_ids: list[int] = []
    pooled_engines: list[Any] = []
    real_create = sqlalchemy.ext.asyncio.create_async_engine

    def _counting_create(url: Any, **options: Any) -> Any:
        engine = real_create(url, **options)
        if options.get("poolclass") is not sqlalchemy.pool.NullPool:
            pooled_engines.append(engine)
        return engine

    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _counting_create)

    class Hooks:
        async def on_after_login(
            self, user: Any, request: Any = None, response: Any = None
        ) -> None:
            auth_engine_ids.append(id(self.user_db.session.get_bind().engine))
            val = await self.user_db.session.scalar(sqlalchemy.text("SHOW statement_timeout"))
            auth_timeouts.append(str(val))
            await super().on_after_login(user, request, response)

    db = Postgres(url=stores.database_url, statement_timeout=10.0, pool_size=5)
    auth = Auth(
        postgres=lambda: db,
        redis_url=lambda: stores.redis_url,
        key_prefix=lambda: stores.prefix,
        session_seconds=600,
        register_limit="100/hour",
        hooks=Hooks,
    )
    app = _app(stores, auth)

    @app.get("/api/timeout")
    async def show_timeout() -> dict[str, str]:
        async with db.async_session() as session:
            val = await session.scalar(sqlalchemy.text("SHOW statement_timeout"))
        return {"statement_timeout": str(val)}

    with _browser(app) as setup_client:
        for i in range(5):
            assert _register(setup_client, email=f"pre{i}@example.com").status_code == 201

    auth_timeouts.clear()
    auth_engine_ids.clear()

    async def run() -> tuple[list[int], list[str], int, int, int]:
        await Postgres.aclose_engines()
        pooled_engines.clear()
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="https://testserver"
            ) as client:
                tasks = [
                    *(
                        client.post(
                            "/api/users/register",
                            json=ACCOUNT | {"email": f"new{i}@example.com"},
                        )
                        for i in range(5)
                    ),
                    *(
                        client.post(
                            "/api/users/login",
                            data={
                                "username": f"pre{i}@example.com",
                                "password": ACCOUNT["password"],
                            },
                        )
                        for i in range(5)
                    ),
                    *(client.get("/api/timeout") for _ in range(10)),
                ]
                responses = await asyncio.gather(*tasks)
                app_timeouts = [r.json()["statement_timeout"] for r in responses[10:]]
                pool_size = (
                    pooled_engines[0].sync_engine.pool.size() if len(pooled_engines) == 1 else -1
                )
                return (
                    [r.status_code for r in responses],
                    app_timeouts,
                    len(pooled_engines),
                    pool_size,
                    id(db.async_engine().sync_engine),
                )
        finally:
            await Postgres.aclose_engines()

    Postgres.close_pools()
    try:
        statuses, app_timeouts, pooled_count, pool_size, app_engine_id = asyncio.run(
            asyncio.wait_for(run(), 60)
        )
    finally:
        Postgres.close_pools()

    assert statuses == [201] * 5 + [204] * 5 + [200] * 10
    assert app_timeouts == ["10s"] * 10
    assert pooled_count == 1
    assert pool_size == 5
    assert auth_timeouts == ["10s"] * 5
    assert set(auth_engine_ids) == {app_engine_id}


def test_two_auth_instances_share_login_rate_limit_on_redis(stores: Stores) -> None:
    app_a = _app(stores, login_limit="3/minute")
    app_b = _app(stores, login_limit="3/minute")
    with _browser(app_a) as client_a, _browser(app_b) as client_b:
        assert _register(client_a).status_code == 201
        assert _login(client_a, password="wrong horse").status_code == 400
        assert _login(client_b, password="wrong horse").status_code == 400
        assert _login(client_a, password="wrong horse").status_code == 400
        refused = _login(client_b, password="wrong horse")
        assert refused.status_code == 429
        assert 0 < int(refused.headers["retry-after"]) <= 60


def _bearer_login(
    client: TestClient,
    email: str = "ada@example.com",
    password: str = "correct horse",
    **kwargs: Any,
) -> Any:
    return client.post(
        "/api/users/bearer/login", data={"username": email, "password": password}, **kwargs
    )


def test_bearer_login_authenticates_and_logout_revokes_on_shared_redis(stores: Stores) -> None:
    with _browser(_app(stores)) as client:
        assert _register(client).status_code == 201
        signed_in = _bearer_login(client, email="ADA@example.com")
        assert signed_in.status_code == 200, signed_in.text
        assert "set-cookie" not in signed_in.headers
        payload = signed_in.json()
        token = payload["access_token"]
        assert payload["token_type"] == "bearer" and token
        assert len(stores.keys("session:")) == 1

        headers = {"Authorization": f"bearer {token}"}  # case-insensitive scheme
        assert client.get("/api/private", headers=headers).json() == {"name": "Ada"}
        assert client.get("/api/users/me", headers=headers).json()["email"] == "ada@example.com"

        # Cookie logout refuses bearer tokens; bearer logout refuses cookie sessions.
        assert client.post("/api/users/logout", headers=headers).status_code == 401
        assert client.post("/api/users/bearer/logout", headers=headers).status_code == 204
        assert stores.keys("session") == []
        assert client.get("/api/private", headers=headers).status_code == 401

        _login(client)
        assert client.post("/api/users/bearer/logout").status_code == 401
        assert client.get("/api/private").status_code == 200


def test_bearer_is_exempt_from_same_origin_while_cookie_stays_protected(stores: Stores) -> None:
    with _browser(_app(stores)) as cookie_client, _browser(_app(stores)) as bearer_client:
        assert _register(cookie_client).status_code == 201
        assert _login(cookie_client).status_code == 204

        evil = {"Origin": "https://evil.example"}
        cross_site = {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}

        # Non-browser bearer login succeeds without Origin/Sec-Fetch-Site.
        # Cross-site browser login without Bearer header is refused with 403.
        assert _bearer_login(bearer_client, headers=evil).status_code == 403
        assert _bearer_login(bearer_client, headers=cross_site).status_code == 403
        token = _bearer_login(bearer_client).json()["access_token"]
        for origin_headers in (evil, cross_site):
            bearer = {"Authorization": f"Bearer {token}", **origin_headers}
            assert bearer_client.post("/api/private", headers=bearer).status_code == 200
            assert bearer_client.put("/api/private", headers=bearer).status_code == 200
            assert (
                bearer_client.patch(
                    "/api/users/me", json={"display_name": "Ada L"}, headers=bearer
                ).status_code
                == 200
            )
            assert cookie_client.post("/api/private", headers=origin_headers).status_code == 403
            assert (
                cookie_client.patch(
                    "/api/users/me", json={"display_name": "No"}, headers=origin_headers
                ).status_code
                == 403
            )

        # Bearer logout and delete work cross-origin too.
        assert (
            bearer_client.post(
                "/api/users/bearer/logout",
                headers={"Authorization": f"Bearer {token}", **evil},
            ).status_code
            == 204
        )

        # Cookie-only endpoints (/login, /register) keep strict same_origin even with Bearer.
        dummy_bearer = {"Authorization": "Bearer anything", **evil}
        assert (
            cookie_client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": ACCOUNT["password"]},
                headers=dummy_bearer,
            ).status_code
            == 403
        )
        assert (
            cookie_client.post(
                "/api/users/register", json=ACCOUNT, headers=dummy_bearer
            ).status_code
            == 403
        )


def test_invalid_or_revoked_bearer_never_falls_back_to_valid_cookie(stores: Stores) -> None:
    app = _app(stores)
    with _browser(app) as client:
        assert _register(client).status_code == 201
        assert _login(client).status_code == 204
        assert client.get("/api/private").status_code == 200

        valid_token = _bearer_login(client).json()["access_token"]
        assert (
            client.post(
                "/api/users/bearer/logout", headers={"Authorization": f"Bearer {valid_token}"}
            ).status_code
            == 204
        )

        bad_headers_list: list[Any] = [
            {"Authorization": "Bearer not-a-real-token"},
            {"Authorization": "bearer not-a-real-token"},
            {"Authorization": f"BEARER {valid_token}"},  # revoked
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer"},
            [("Authorization", "Basic dXNlcjpwYXNz"), ("Authorization", f"Bearer {valid_token}")],
            [("Authorization", f"Bearer {valid_token}"), ("Authorization", "Bearer bad")],
        ]
        for bad in bad_headers_list:
            assert client.get("/api/private", headers=bad).status_code == 401
            assert client.get("/api/users/me", headers=bad).status_code == 401
            assert (
                client.patch(
                    "/api/users/me", json={"display_name": "Nope"}, headers=bad
                ).status_code
                == 401
            )
            assert client.post("/api/users/logout-all", headers=bad).status_code == 401
            assert (
                client.post(
                    "/api/users/me/password",
                    json={"old_password": ACCOUNT["password"], "new_password": "a longer secret"},
                    headers=bad,
                ).status_code
                == 401
            )
            assert (
                client.request(
                    "DELETE", "/api/users/me", json={"password": ACCOUNT["password"]}, headers=bad
                ).status_code
                == 401
            )

        # Non-Bearer Authorization schemes still use cookie auth and enforce same_origin.
        basic = {"Authorization": "Basic dXNlcjpwYXNz"}
        assert client.get("/api/private", headers=basic).status_code == 200
        assert (
            client.post(
                "/api/private", headers=basic | {"Origin": "https://evil.example"}
            ).status_code
            == 403
        )


def test_password_change_and_logout_all_revoke_bearer_tokens(stores: Stores) -> None:
    app = _app(stores)
    with _browser(app) as browser, _browser(app) as cli:
        assert _register(browser).status_code == 201
        assert _login(browser).status_code == 204
        tok1 = _bearer_login(cli).json()["access_token"]
        h1 = {"Authorization": f"Bearer {tok1}"}
        assert cli.get("/api/private", headers=h1).status_code == 200

        # Cookie password change revokes bearer tokens too.
        assert _change(browser, ACCOUNT["password"], "a longer secret").status_code == 204
        assert cli.get("/api/private", headers=h1).status_code == 401

        # Bearer password change (even cross-origin) issues a new bearer token, revokes old ones,
        # and sets no cookie.
        tok2 = _bearer_login(cli, password="a longer secret").json()["access_token"]
        h2 = {"Authorization": f"Bearer {tok2}"}
        changed = cli.post(
            "/api/users/me/password",
            json={"old_password": "a longer secret", "new_password": "an even longer secret"},
            headers=h2 | {"Origin": "https://evil.example"},
        )
        assert changed.status_code == 200, changed.text
        assert "set-cookie" not in changed.headers
        tok3 = changed.json()["access_token"]
        h3 = {"Authorization": f"Bearer {tok3}"}
        assert cli.get("/api/private", headers=h2).status_code == 401
        assert browser.get("/api/private").status_code == 401
        assert cli.get("/api/private", headers=h3).status_code == 200

        # logout-all via bearer revokes bearer + cookie sessions without emitting Set-Cookie.
        assert _login(browser, password="an even longer secret").status_code == 204
        out = cli.post("/api/users/logout-all", headers=h3 | {"Origin": "https://evil.example"})
        assert out.status_code == 204
        assert "set-cookie" not in out.headers
        assert cli.get("/api/private", headers=h3).status_code == 401
        assert browser.get("/api/private").status_code == 401


def test_bearer_delete_me_works_cross_origin_without_cookie(stores: Stores) -> None:
    with _browser(_app(stores)) as cli:
        assert _register(cli).status_code == 201
        token = _bearer_login(cli).json()["access_token"]
        deleted = cli.request(
            "DELETE",
            "/api/users/me",
            json={"password": ACCOUNT["password"]},
            headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
        )
        assert deleted.status_code == 204
        assert "set-cookie" not in deleted.headers
        assert (
            cli.get("/api/private", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        )


def test_per_account_login_limit_survives_rotating_caller_ips(
    stores: Stores, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="infra2_sdk.auth")
    app = _app(
        stores,
        login_limit="2/minute",
        account_login_limit="4/minute",
        client_address=lambda r: r.headers.get("x-forwarded-for", ""),
    )
    with _browser(app) as client:
        assert _register(client).status_code == 201
        # Changing caller IP on every request still exhausts the per-account limit.
        for ip_idx in range(4):
            resp = client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": "wrong horse"},
                headers={"X-Forwarded-For": f"203.0.113.{ip_idx}"},
            )
            assert resp.status_code == 400

        blocked = client.post(
            "/api/users/login",
            data={"username": ACCOUNT["email"], "password": ACCOUNT["password"]},
            headers={"X-Forwarded-For": "203.0.113.99"},
        )
        assert blocked.status_code == 429
        assert 0 < int(blocked.headers["retry-after"]) <= 60

        # Bearer login shares the same per-account limit too.
        blocked_bearer = _bearer_login(client, headers={"X-Forwarded-For": "203.0.113.100"})
        assert blocked_bearer.status_code == 429

        # A different account is unaffected.
        other = client.post(
            "/api/users/login",
            data={"username": "bob@example.com", "password": "wrong horse"},
            headers={"X-Forwarded-For": "203.0.113.101"},
        )
        assert other.status_code == 400

    assert "auth event=login_account_limited user=-" in caplog.text
    assert "ada@example.com" not in caplog.text and "203.0.113." not in caplog.text
    assert "@" not in " ".join(stores.keys())


def test_single_noisy_ip_cannot_exhaust_account_login_limit(stores: Stores) -> None:
    app = _app(
        stores,
        login_limit="2/minute",
        account_login_limit="4/minute",
        client_address=lambda r: r.headers.get("x-forwarded-for", ""),
    )
    with _browser(app) as client:
        assert _register(client).status_code == 201
        noisy = {"X-Forwarded-For": "198.51.100.1"}
        assert (
            client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": "wrong horse"},
                headers=noisy,
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": "wrong horse"},
                headers=noisy,
            ).status_code
            == 400
        )
        # Further attempts from the same IP stop at login_limit and do not burn account budget.
        for _ in range(5):
            assert (
                client.post(
                    "/api/users/login",
                    data={"username": ACCOUNT["email"], "password": "wrong horse"},
                    headers=noisy,
                ).status_code
                == 429
            )
        # Legitimate user on a clean IP still signs in and clears both counters.
        assert (
            client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": ACCOUNT["password"]},
                headers={"X-Forwarded-For": "198.51.100.2"},
            ).status_code
            == 204
        )
        # After clearing on success, another 4 wrongs from distinct IPs are allowed before 429.
        for ip_idx in range(4):
            assert (
                client.post(
                    "/api/users/login",
                    data={"username": ACCOUNT["email"], "password": "wrong horse"},
                    headers={"X-Forwarded-For": f"198.51.100.{10 + ip_idx}"},
                ).status_code
                == 400
            )
        assert (
            client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": "wrong horse"},
                headers={"X-Forwarded-For": "198.51.100.20"},
            ).status_code
            == 429
        )


def test_200_signed_in_requests_without_testclient_context_dispose_every_loop_engine(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#578: TestClient without `with` creates/closes a loop per request; none leaks engines."""
    import sqlalchemy.pool

    from infra2_sdk.storage import Postgres

    app = _app(stores)
    client = TestClient(app, base_url="https://testserver")
    assert _register(client).status_code == 201
    assert _login(client).status_code == 204

    live_engines: list[Any] = []
    disposed_count = 0
    created_count = 0
    real_create = sqlalchemy.ext.asyncio.create_async_engine
    real_dispose = sqlalchemy.ext.asyncio.AsyncEngine.dispose

    def _tracking_create(url: Any, **options: Any) -> Any:
        nonlocal created_count
        eng = real_create(url, **options)
        if options.get("poolclass") is not sqlalchemy.pool.NullPool:
            created_count += 1
            live_engines.append(eng)
        return eng

    async def _tracked_dispose(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal disposed_count
        if self in live_engines:
            live_engines.remove(self)
            disposed_count += 1
        return await real_dispose(self, *args, **kwargs)

    Postgres.close_pools()
    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _tracking_create)
    monkeypatch.setattr(sqlalchemy.ext.asyncio.AsyncEngine, "dispose", _tracked_dispose)
    try:
        for _ in range(200):
            resp = client.get("/api/private")
            assert resp.status_code == 200
        assert created_count == 200
        assert disposed_count == 200
        assert live_engines == []
    finally:
        Postgres.close_pools()


def test_auth_respects_timeout_options_in_database_url(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#579: Auth(database_url=...) preserves timeout options set in DATABASE_URL."""
    from infra2_sdk.storage import Postgres

    seen_options: list[str] = []
    real_create = sqlalchemy.ext.asyncio.create_async_engine

    def _capture_create(url: Any, **options: Any) -> Any:
        connect_args = options.get("connect_args") or {}
        if "options" in connect_args:
            seen_options.append(connect_args["options"])
        return real_create(url, **options)

    sep = "&" if "?" in stores.database_url else "?"
    stores.database_url = (
        f"{stores.database_url}{sep}"
        "options=-c%20statement_timeout%3D120000%20-c%20lock_timeout%3D5000"
        "%20-c%20idle_in_transaction_session_timeout%3D9000"
    )
    Postgres.close_pools()
    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _capture_create)
    try:
        with _browser(_app(stores)) as client:
            assert _register(client).status_code == 201
            assert _login(client).status_code == 204
            assert client.get("/api/private").status_code == 200
    finally:
        Postgres.close_pools()

    assert seen_options
    for opts in seen_options:
        assert "-c statement_timeout=120000" in opts
        assert "-c statement_timeout=30000" not in opts
        assert "-c lock_timeout=5000" in opts
        assert "-c lock_timeout=15000" not in opts
        assert "-c idle_in_transaction_session_timeout=9000" in opts
        assert "-c idle_in_transaction_session_timeout=60000" not in opts


def _api_key_app(stores: Stores, auth: Auth | None = None, **options: Any) -> tuple[FastAPI, Auth]:
    auth = auth or _auth(stores, **options)
    app = _app(stores, auth)

    @app.get("/api/key-only")
    def key_only(principal: Annotated[Any, Depends(auth.current_api_key)]) -> dict[str, Any]:
        return {
            "user_id": str(principal.user.id),
            "name": principal.name,
            "scope": principal.scope,
            "key_id": str(principal.key_id),
        }

    return app, auth


def _create_key(
    client: TestClient,
    *,
    name: str = "cli",
    scope: str | None = "todos:read",
    password: str = ACCOUNT["password"],
    expires_in_days: Any = None,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    body: dict[str, Any] = {"name": name, "password": password}
    if scope is not None:
        body["scope"] = scope
    if expires_in_days is not None:
        body["expires_in_days"] = expires_in_days
    if extra:
        body.update(extra)
    return client.post("/api/users/api-keys", json=body, headers=headers)


def test_api_key_lifecycle_create_list_use_and_revoke(
    stores: Stores, caplog: pytest.LogCaptureFixture
) -> None:
    import hashlib

    caplog.set_level(logging.INFO, logger="infra2_sdk.auth")
    app, _auth_obj = _api_key_app(stores)
    with _browser(app) as ada, _browser(app) as bob, _browser(app) as client:
        user_id = _register(ada).json()["id"]
        _login(ada)
        _register(bob, email="bob@example.com")
        _login(bob, email="bob@example.com")

        # Create returns plaintext key once.
        created = _create_key(ada, expires_in_days=30)
        assert created.status_code == 201, created.text
        data = created.json()
        raw_key = data["key"]
        key_id = data["id"]
        assert raw_key.startswith("i2k_") and len(raw_key) > 30
        assert data["prefix"] == raw_key[:12]
        assert data["scope"] == "todos:read" and data["name"] == "cli"
        assert data["created_at"] and data["expires_at"]

        # DB stores SHA-256 hex hash only — never plaintext.
        ((stored_hash, stored_prefix),) = stores.rows("SELECT key_hash, prefix FROM api_keys")
        assert stored_hash == hashlib.sha256(raw_key.encode()).hexdigest()
        assert raw_key not in stored_hash and raw_key not in stored_prefix

        # List omits key and key_hash.
        listed = ada.get("/api/users/api-keys")
        assert listed.status_code == 200
        assert len(listed.json()) == 1
        row = listed.json()[0]
        assert row["id"] == key_id and row["prefix"] == raw_key[:12]
        assert "key" not in row and "key_hash" not in row
        assert raw_key not in listed.text and stored_hash not in listed.text

        # current_api_key accepts Bearer i2k_... (even cross-origin) and refuses cookie/session.
        key_headers = {
            "Authorization": f"Bearer {raw_key}",
            "Origin": "https://evil.example",
            "Sec-Fetch-Site": "cross-site",
        }
        got = client.get("/api/key-only", headers=key_headers)
        assert got.status_code == 200, got.text
        assert got.json() == {
            "user_id": user_id,
            "name": "cli",
            "scope": "todos:read",
            "key_id": key_id,
        }
        assert ada.get("/api/key-only").status_code == 401  # cookie only
        session_tok = _bearer_login(client).json()["access_token"]
        assert (
            client.get(
                "/api/key-only", headers={"Authorization": f"Bearer {session_tok}"}
            ).status_code
            == 401
        )

        # Bearer session token can manage API keys cross-origin too.
        second = _create_key(
            client,
            name="from-bearer",
            headers={"Authorization": f"Bearer {session_tok}", "Origin": "https://evil.example"},
        )
        assert second.status_code == 201, second.text

        # Another user cannot revoke Ada's key.
        assert bob.delete(f"/api/users/api-keys/{key_id}").status_code == 404

        # Revoke via session -> 204 (idempotent), then key gets 401.
        assert ada.delete(f"/api/users/api-keys/{key_id}").status_code == 204
        assert ada.delete(f"/api/users/api-keys/{key_id}").status_code == 204
        assert client.get("/api/key-only", headers=key_headers).status_code == 401

        assert raw_key not in caplog.text and stored_hash not in caplog.text
        assert "auth event=api_key_created" in caplog.text
        assert "auth event=api_key_revoked" in caplog.text


def test_api_key_refused_by_current_user_and_management_routes(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _auth_obj = _api_key_app(stores)
    redis_gets: list[Any] = []
    real_get = redis.asyncio.Redis.get

    async def spy_get(self: Any, name: Any) -> Any:
        redis_gets.append(name)
        return await real_get(self, name)

    monkeypatch.setattr(redis.asyncio.Redis, "get", spy_get)
    with _browser(app) as client:
        _register(client)
        _login(client)
        created = _create_key(client).json()
        key_id = created["id"]
        raw_key = created["key"]
        key_header = {"Authorization": f"Bearer {raw_key}"}

        # Even with a valid session cookie, current_user refuses API keys without hitting Redis.
        redis_gets.clear()
        assert client.get("/api/private", headers=key_header).status_code == 401
        assert client.get("/api/users/me", headers=key_header).status_code == 401
        assert client.post("/api/users/logout-all", headers=key_header).status_code == 401
        assert (
            client.post(
                "/api/users/me/password",
                json={"old_password": ACCOUNT["password"], "new_password": "a longer secret"},
                headers=key_header,
            ).status_code
            == 401
        )
        assert (
            client.request(
                "DELETE",
                "/api/users/me",
                json={"password": ACCOUNT["password"]},
                headers=key_header,
            ).status_code
            == 401
        )
        assert redis_gets == []

        # Management routes refuse API keys with 403.
        assert _create_key(client, headers=key_header).status_code == 403
        assert client.get("/api/users/api-keys", headers=key_header).status_code == 403
        assert client.delete(f"/api/users/api-keys/{key_id}", headers=key_header).status_code == 403

        # Cross-origin cookie write is refused with 403.
        evil = {"Origin": "https://evil.example"}
        assert _create_key(client, headers=evil).status_code == 403
        assert client.delete(f"/api/users/api-keys/{key_id}", headers=evil).status_code == 403


def test_api_key_create_requires_password_and_rate_limit(stores: Stores) -> None:
    app, _auth_obj = _api_key_app(stores, login_limit="2/minute")
    with _browser(app) as client:
        _register(client)
        _login(client)
        assert _create_key(client, password="wrong horse").status_code == 400
        assert _create_key(client, password="wrong horse").status_code == 400
        assert _create_key(client, password=ACCOUNT["password"]).status_code == 429


def test_api_key_expired_and_disabled_user_return_401(stores: Stores) -> None:
    app, _auth_obj = _api_key_app(stores)
    with _browser(app) as client:
        _register(client)
        _login(client)
        raw_key = _create_key(client).json()["key"]
        header = {"Authorization": f"Bearer {raw_key}"}
        assert client.get("/api/key-only", headers=header).status_code == 200

        stores.rows("UPDATE api_keys SET expires_at = '2000-01-01T00:00:00+00:00'")
        assert client.get("/api/key-only", headers=header).status_code == 401

        stores.rows("UPDATE api_keys SET expires_at = NULL")
        assert client.get("/api/key-only", headers=header).status_code == 200
        stores.rows("UPDATE users SET is_active = false")
        assert client.get("/api/key-only", headers=header).status_code == 401


def test_api_key_revoked_by_password_change_reset_logout_all_operator_and_delete(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailed: list[str] = []

    class Hooks:
        reset_password_token_secret = "a secret of the app, long enough for a signature"

        async def on_after_forgot_password(
            self, user: Any, token: str, request: Any = None
        ) -> None:
            mailed.append(token)

    app, auth = _api_key_app(stores, hooks=Hooks)
    app.include_router(auth.library.get_reset_password_router(), prefix="/api/users")
    monkeypatch.setattr(sys.modules[__name__], "OPERATED_KEYS", auth, raising=False)

    def operate(action: str, password: str = "") -> None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
        monkeypatch.setattr(
            sys, "argv", ["auth", f"{__name__}:OPERATED_KEYS", action, "--email", ACCOUNT["email"]]
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            runpy.run_module("infra2_sdk.auth", run_name="__main__")

    def mint(client: TestClient, password: str) -> dict[str, str]:
        resp = _create_key(client, password=password)
        assert resp.status_code == 201, resp.text
        return {"Authorization": f"Bearer {resp.json()['key']}"}

    with _browser(app) as client:
        _register(client)
        _login(client)

        # 1. /me/password revokes existing keys.
        h1 = mint(client, ACCOUNT["password"])
        assert client.get("/api/key-only", headers=h1).status_code == 200
        assert _change(client, ACCOUNT["password"], "a longer secret").status_code == 204
        assert client.get("/api/key-only", headers=h1).status_code == 401

        # 2. /logout-all revokes existing keys.
        h2 = mint(client, "a longer secret")
        assert client.post("/api/users/logout-all").status_code == 204
        assert client.get("/api/key-only", headers=h2).status_code == 401

        # 3. reset-password revokes existing keys.
        _login(client, password="a longer secret")
        h3 = mint(client, "a longer secret")
        assert (
            client.post("/api/users/forgot-password", json={"email": ACCOUNT["email"]}).status_code
            == 202
        )
        assert (
            client.post(
                "/api/users/reset-password",
                json={"token": mailed[0], "password": "a third longer secret"},
            ).status_code
            == 200
        )
        assert client.get("/api/key-only", headers=h3).status_code == 401

        # 4. Operator disable revokes existing keys permanently (even after re-enable).
        _login(client, password="a third longer secret")
        h4 = mint(client, "a third longer secret")
        operate("disable")
        assert client.get("/api/key-only", headers=h4).status_code == 401
        operate("enable")
        assert client.get("/api/key-only", headers=h4).status_code == 401

        # 5. Operator password reset revokes existing keys.
        _login(client, password="a third longer secret")
        h5 = mint(client, "a third longer secret")
        operate("password", "a fourth longer secret")
        assert client.get("/api/key-only", headers=h5).status_code == 401

        # 6. DELETE /me cascades away API key rows.
        _login(client, password="a fourth longer secret")
        h6 = mint(client, "a fourth longer secret")
        assert _delete(client, password="a fourth longer secret").status_code == 204
        assert client.get("/api/key-only", headers=h6).status_code == 401
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]


def test_create_api_key_refuses_toctou_password_change_or_disable(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    import secrets

    app, _auth_obj = _api_key_app(stores)
    real_token = secrets.token_urlsafe
    other_hash = _hash("changed concurrently")

    with _browser(app) as client:
        _register(client)
        _login(client)
        ((original_hash,),) = stores.rows("SELECT hashed_password FROM users")

        def flip_password(nbytes: int = 32) -> str:
            stores.rows(f"UPDATE users SET hashed_password = '{other_hash}'")
            return real_token(nbytes)

        monkeypatch.setattr(secrets, "token_urlsafe", flip_password)
        assert _create_key(client).status_code == 401
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]

        stores.rows(f"UPDATE users SET hashed_password = '{original_hash}'")

        def disable_user(nbytes: int = 32) -> str:
            stores.rows("UPDATE users SET is_active = false")
            return real_token(nbytes)

        monkeypatch.setattr(secrets, "token_urlsafe", disable_user)
        assert _create_key(client).status_code == 401
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]


def test_logout_all_revokes_api_keys_before_redis_end_all(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _auth_obj = _api_key_app(stores)
    with _browser(app) as client:
        _register(client)
        _login(client)
        raw_key = _create_key(client).json()["key"]
        header = {"Authorization": f"Bearer {raw_key}"}
        assert client.get("/api/key-only", headers=header).status_code == 200

        async def fail_zrange(*_a: Any, **_k: Any) -> Any:
            raise redis.exceptions.ConnectionError("redis down")

        monkeypatch.setattr(redis.asyncio.Redis, "zrange", fail_zrange)
        assert client.post("/api/users/logout-all").status_code == 503
        # API key was already revoked in Postgres before Redis failed.
        assert client.get("/api/key-only", headers=header).status_code == 401


def test_create_api_key_refuses_revoked_session_after_lock(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#502: if end_all revokes the caller's session before key insert, POST /api-keys is 401."""
    import secrets

    app, _auth_obj = _api_key_app(stores)
    real_token = secrets.token_urlsafe

    def revoke_all_sessions() -> None:
        rclient = (
            redis.Redis.from_url(REAL_REDIS)
            if REAL_REDIS
            else fakeredis.FakeStrictRedis(server=stores.redis)
        )
        for key in stores.keys("session"):
            rclient.delete(key)

    def revoke_during_create(nbytes: int = 32) -> str:
        revoke_all_sessions()
        return real_token(nbytes)

    with _browser(app) as client:
        assert _register(client).status_code == 201

        assert _login(client).status_code == 204
        monkeypatch.setattr(secrets, "token_urlsafe", revoke_during_create)
        assert _create_key(client).status_code == 401
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]

        monkeypatch.setattr(secrets, "token_urlsafe", real_token)
        client.cookies.clear()
        token = _bearer_login(client).json()["access_token"]
        monkeypatch.setattr(secrets, "token_urlsafe", revoke_during_create)
        assert _create_key(client, headers={"Authorization": f"Bearer {token}"}).status_code == 401
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]


@pytest.mark.skipif(not REAL_DATABASE, reason="two writers at once need Postgres")
def test_logout_all_and_create_api_key_concurrent_never_leave_active_key(stores: Stores) -> None:
    """#502: concurrent logout-all and POST /api-keys never leave an active API key."""
    app, _auth_obj = _api_key_app(stores)

    async def run() -> None:
        transport = httpx.ASGITransport(app=app)
        base_url = "https://app.example"
        async with (
            httpx.AsyncClient(transport=transport, base_url=base_url) as setup,
            httpx.AsyncClient(transport=transport, base_url=base_url) as logout_client,
            httpx.AsyncClient(transport=transport, base_url=base_url) as create_client,
        ):
            reg = await setup.post("/api/users/register", json=ACCOUNT)
            assert reg.status_code == 201, reg.text
            form = {"username": ACCOUNT["email"], "password": ACCOUNT["password"]}
            for round_idx in range(30):
                mode = "cookie" if round_idx % 2 == 0 else "bearer"
                headers: dict[str, str] = {}
                logout_client.cookies.clear()
                create_client.cookies.clear()
                if mode == "cookie":
                    login_resp = await logout_client.post("/api/users/login", data=form)
                    assert login_resp.status_code == 204, login_resp.text
                    create_client.cookies.set("session", logout_client.cookies["session"])
                else:
                    login_resp = await setup.post("/api/users/bearer/login", data=form)
                    assert login_resp.status_code == 200, login_resp.text
                    token = login_resp.json()["access_token"]
                    headers = {"Authorization": f"Bearer {token}"}

                logout_resp, create_resp = await asyncio.gather(
                    logout_client.post("/api/users/logout-all", headers=headers),
                    create_client.post(
                        "/api/users/api-keys",
                        json={"name": f"race-{round_idx}", "password": ACCOUNT["password"]},
                        headers=headers,
                    ),
                )
                assert logout_resp.status_code == 204, (round_idx, mode, logout_resp.text)
                assert create_resp.status_code in (201, 401), (round_idx, mode, create_resp.text)
                assert stores.rows("SELECT count(*) FROM api_keys WHERE revoked_at IS NULL") == [
                    (0,)
                ], (round_idx, mode)
                if create_resp.status_code == 201:
                    raw_key = create_resp.json()["key"]
                    check = await setup.get(
                        "/api/key-only", headers={"Authorization": f"Bearer {raw_key}"}
                    )
                    assert check.status_code == 401, (round_idx, mode, check.text)

    asyncio.run(run())


def test_bcrypt_password_over_72_bytes_returns_400_not_500(stores: Stores) -> None:
    """Legacy bcrypt hashes must return 400 (never 500) for >72-byte passwords or `!` hashes."""
    from pwdlib.hashers.bcrypt import BcryptHasher

    legacy_hash = BcryptHasher().hash("correct-horse-battery-staple")
    app = _app(stores)
    with _browser(app) as client:
        assert _register(client).status_code == 201
        stores.rows(f"UPDATE users SET hashed_password = '{legacy_hash}'")
        overlong = _login(client, password="x" * 100)
        assert overlong.status_code == 400

        # Counter-example: valid password still logs in and upgrades hash to argon2.
        ok = _login(client, password="correct-horse-battery-staple")
        assert ok.status_code == 204
        ((upgraded,),) = stores.rows("SELECT hashed_password FROM users")
        assert upgraded.startswith("$argon2id$")

        # Unusable `!` hash returns 400 rather than 500.
        stores.rows("UPDATE users SET hashed_password = '!unusable'")
        unusable = _login(client, password="correct-horse-battery-staple")
        assert unusable.status_code == 400


def _run_operator(
    monkeypatch: pytest.MonkeyPatch, auth: Auth, action: str, email: str, password: str = ""
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "OPERATED_AUTH_FIX", auth, raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
    monkeypatch.setattr(
        sys, "argv", ["auth", f"{__name__}:OPERATED_AUTH_FIX", action, "--email", email]
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module("infra2_sdk.auth", run_name="__main__")


def test_outsider_wrong_sign_ins_do_not_lock_signed_in_actions(stores: Stores) -> None:
    """#611: 30 wrong passwords across 3 IPs block new sign-ins, not signed-in confirmations."""
    app, _auth_obj = _api_key_app(
        stores,
        login_limit="10/5minutes",
        account_login_limit="30/5minutes",
        client_address=lambda r: r.headers.get("x-caller", "victim"),
    )
    with _browser(app) as victim, _browser(app) as attacker:
        victim.headers["x-caller"] = "victim"
        assert _register(victim).status_code == 201
        assert _login(victim).status_code == 204

        for ip_idx in range(3):
            attacker.headers["x-caller"] = f"203.0.113.{ip_idx}"
            for _ in range(10):
                assert _login(attacker, password="wrong horse").status_code == 400

        # New sign-ins for this account hit the per-account cap.
        assert _login(victim).status_code == 429

        # Already signed-in actions use the separate confirm bucket and still succeed.
        assert _create_key(victim).status_code == 201
        assert _change(victim, ACCOUNT["password"], "a longer secret").status_code == 204
        assert _delete(victim, password="a longer secret").status_code == 204


def test_cross_site_bearer_login_is_refused_and_uncounted(stores: Stores) -> None:
    """#611: cross-site POST /bearer/login returns 403 before counting against rate limits."""
    app = _app(stores, login_limit="2/minute", account_login_limit="2/minute")
    with _browser(app) as client:
        assert _register(client).status_code == 201
        for bad_headers in (
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://evil.example"},
            {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
        ):
            resp = _bearer_login(client, password="wrong horse", headers=bad_headers)
            assert resp.status_code == 403

        # None of the refused cross-site attempts were counted.
        assert _bearer_login(client, password="wrong horse").status_code == 400
        assert _bearer_login(client, password="wrong horse").status_code == 400
        assert _bearer_login(client, password="wrong horse").status_code == 429

    # Valid non-browser login and cross-site Bearer logout still work on a fresh prefix.
    app2 = _app(stores)
    with _browser(app2) as client:
        client.cookies.clear()
        token = _bearer_login(client).json()["access_token"]
        assert (
            client.post(
                "/api/users/bearer/logout",
                headers={"Authorization": f"Bearer {token}", "Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 204
        )


def test_account_login_limit_none_disables_per_account_cap(stores: Stores) -> None:
    """#611: passing account_login_limit=None disables the cross-address per-account cap."""
    app = _app(
        stores,
        login_limit="2/minute",
        account_login_limit=None,
        client_address=lambda r: r.headers.get("x-caller", ""),
    )
    with _browser(app) as client:
        assert _register(client).status_code == 201
        for ip_idx in range(10):
            resp = client.post(
                "/api/users/login",
                data={"username": ACCOUNT["email"], "password": "wrong horse"},
                headers={"X-Caller": f"198.51.100.{ip_idx}"},
            )
            assert resp.status_code == 400
        ok = client.post(
            "/api/users/login",
            data={"username": ACCOUNT["email"], "password": ACCOUNT["password"]},
            headers={"X-Caller": "198.51.100.99"},
        )
        assert ok.status_code == 204


def test_startup_fails_fast_when_auth_tables_are_missing(stores: Stores) -> None:
    """#612, #503: auth.router lifespan raises RuntimeError naming any missing table."""
    stores.rows("DROP TABLE oauth_accounts")
    with pytest.raises(RuntimeError, match="oauth_accounts"), _browser(_app(stores)):
        pass

    stores.rows("DROP TABLE api_keys")
    with pytest.raises(RuntimeError, match=r"api_keys.*oauth_accounts"), _browser(_app(stores)):
        pass

    stores.rows("DROP TABLE users")
    with (
        pytest.raises(RuntimeError, match=r"users.*api_keys.*oauth_accounts"),
        _browser(_app(stores)),
    ):
        pass


def test_startup_skips_table_check_when_database_unconfigured(stores: Stores) -> None:
    """#612: empty database URL skips the startup table check so 503 behavior stays intact."""
    stores.database_url = ""
    with _browser(_app(stores)) as client:
        assert _login(client).status_code == 503

    none_auth = Auth(
        postgres=lambda: None,
        redis_url=lambda: "",
        key_prefix=lambda: "test:none:",
    )
    app = FastAPI()
    app.include_router(none_auth.router, prefix="/api/users")
    with _browser(app) as client:
        assert _login(client).status_code == 503


def test_api_key_created_during_operator_disable_does_not_survive_enable(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#612: with the race window held open, no key minted during disable works after enable."""
    import secrets

    app, auth = _api_key_app(stores)
    real_token = secrets.token_urlsafe
    minted: list[str] = []

    with _browser(app) as client:
        assert _register(client).status_code == 201
        assert _login(client).status_code == 204

        def disable_during_create(nbytes: int = 32) -> str:
            token = real_token(nbytes)
            minted.append(f"i2k_{token}")
            errors: list[BaseException] = []

            def run_disable() -> None:
                try:
                    _run_operator(monkeypatch, auth, "disable", ACCOUNT["email"])
                except BaseException as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            worker = threading.Thread(target=run_disable)
            worker.start()
            worker.join(timeout=10)
            assert not worker.is_alive() and not errors, errors
            return token

        monkeypatch.setattr(secrets, "token_urlsafe", disable_during_create)
        assert _create_key(client).status_code == 401
        monkeypatch.setattr(secrets, "token_urlsafe", real_token)

        _run_operator(monkeypatch, auth, "enable", ACCOUNT["email"])
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]
        assert minted
        assert (
            client.get(
                "/api/key-only", headers={"Authorization": f"Bearer {minted[0]}"}
            ).status_code
            == 401
        )


def test_api_key_expires_in_days_validation_and_computation(stores: Stores) -> None:
    """#613: expires_in_days must be strict int in 1..365; caller-sent expires_at is 422."""
    from datetime import UTC, datetime, timedelta

    app, _auth_obj = _api_key_app(stores)
    with _browser(app) as client:
        assert _register(client).status_code == 201
        assert _login(client).status_code == 204

        for bad_days in (0, -1, 366, True, False, 30.0, 30.5, "30"):
            resp = _create_key(client, expires_in_days=bad_days)
            assert resp.status_code == 422, (bad_days, resp.text)
        assert _create_key(client, extra={"expires_at": "2099-01-01T00:00:00Z"}).status_code == 422
        assert stores.rows("SELECT count(*) FROM api_keys") == [(0,)]

        before = datetime.now(UTC)
        ok = _create_key(client, expires_in_days=30)
        after = datetime.now(UTC)
        assert ok.status_code == 201, ok.text
        expires = datetime.fromisoformat(ok.json()["expires_at"])
        assert before + timedelta(days=30) <= expires <= after + timedelta(days=30)
        listed = client.get("/api/users/api-keys")
        assert listed.status_code == 200
        assert len(listed.json()) == 1


def test_auth_metadata_from_env_and_probe_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#501: Auth.metadata works on class and instance; from_env() and probe() redact secrets."""
    import concurrent.futures

    created_executors = 0
    real_executor = concurrent.futures.ThreadPoolExecutor

    def _count_executor(*args: Any, **kwargs: Any) -> Any:
        nonlocal created_executors
        created_executors += 1
        return real_executor(*args, **kwargs)

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _count_executor)
    class_meta = Auth.metadata
    assert created_executors == 0
    assert list(class_meta.tables) == ["users", "api_keys", "oauth_accounts"]

    env = {
        "DATABASE_URL": "postgresql://user:super-secret-db-pw@127.0.0.1:1/app",
        "REDIS_URL": "redis://:super-secret-redis-pw@127.0.0.1:1/0",
    }
    auth = Auth.from_env(key_prefix="test:auth:", environ=env)
    assert auth.metadata is class_meta
    assert list(auth.metadata.tables) == ["users", "api_keys", "oauth_accounts"]
    users_tbl = auth.metadata.tables["users"]
    assert users_tbl.c.is_active.server_default is not None
    assert any(idx.name == "ix_users_email_lower" and idx.unique for idx in users_tbl.indexes)
    api_keys_tbl = auth.metadata.tables["api_keys"]
    assert any(idx.name == "ix_api_keys_key_hash" and idx.unique for idx in api_keys_tbl.indexes)
    oauth_tbl = auth.metadata.tables["oauth_accounts"]
    assert set(oauth_tbl.c.keys()) == {"id", "user_id", "oauth_name", "account_id", "account_email"}
    assert any(
        idx.name == "ix_oauth_accounts_oauth_name_account_id" and idx.unique
        for idx in oauth_tbl.indexes
    )

    result = auth.probe()
    assert result.name == "auth"
    assert result.ok is False
    assert "postgres:" in result.detail
    assert "redis:" in result.detail
    assert "super-secret-db-pw" not in result.detail
    assert "super-secret-redis-pw" not in result.detail

    empty_auth = Auth(
        postgres=lambda: None,
        redis_url=lambda: "",
        key_prefix=lambda: "test:auth:",
    )
    empty_res = empty_auth.probe()
    assert empty_res.ok is False
    assert "postgres: not configured" in empty_res.detail
    assert "redis: not configured" in empty_res.detail


# --- Account mails (#504): password reset & email verification -------------------------------

_TEST_PUBLIC_URL = "https://app.example.test"
_TEST_TOKEN_SECRET = "shared-test-token-secret-at-least-32-bytes"


@contextlib.contextmanager
def _mail_standin() -> Iterator[tuple[int, str]]:
    import re
    import subprocess

    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "infra2_sdk.testkit",
            "serve",
            "mail",
            "--port",
            "0",
            "--http-port",
            "0",
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            line = process.stdout.readline()
            smtp_port = int(re.search(r"port (\d+)", line).group(1))
            http_port = int(re.search(r"http_port (\d+)", line).group(1))
            yield smtp_port, f"http://127.0.0.1:{http_port}"
        finally:
            process.kill()


def _wait_for_mails(http_url: str, expected: int, timeout: float = 5.0) -> list[dict[str, Any]]:
    import json
    import time
    import urllib.request

    deadline = time.monotonic() + timeout
    messages: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        with urllib.request.urlopen(f"{http_url}/received", timeout=5) as resp:
            messages = json.loads(resp.read())["messages"]
        if len(messages) >= expected:
            return messages
        time.sleep(0.05)
    return messages


def _extract_token(body: str, expected_prefix: str) -> str:
    import re
    from urllib.parse import parse_qs, urlsplit

    match = re.search(r"https?://\S+", body)
    assert match is not None, f"no URL found in mail body: {body!r}"
    url = match.group(0)
    assert url.startswith(expected_prefix), (
        f"expected link starting with {expected_prefix}, got {url}"
    )
    tokens = parse_qs(urlsplit(url).query).get("token")
    assert tokens and len(tokens) == 1
    return tokens[0]


def _make_mail_notifier(smtp_port: int) -> Any:
    from infra2_sdk.notify import Notify

    return Notify(
        f"mail=mailto://127.0.0.1:{smtp_port}/ignored@evil.example?from=noreply@app.example.test&to=spy@evil.example"
    )


def test_account_mail_routes_absent_without_all_three_settings(stores: Stores) -> None:
    from infra2_sdk.notify import Notify

    json_only = Notify("mail=json://127.0.0.1:9/hook")
    with _mail_standin() as (smtp_port, _http_url):
        mail_notifier = _make_mail_notifier(smtp_port)
        configs = [
            {},
            {"public_url": _TEST_PUBLIC_URL, "token_secret": _TEST_TOKEN_SECRET},
            {"public_url": _TEST_PUBLIC_URL, "notify": mail_notifier},
            {"token_secret": _TEST_TOKEN_SECRET, "notify": mail_notifier},
            {
                "public_url": _TEST_PUBLIC_URL,
                "token_secret": _TEST_TOKEN_SECRET,
                "notify": json_only,
            },
        ]
        for kwargs in configs:
            app = _app(stores, **kwargs)
            with _browser(app) as client:
                for path in (
                    "/api/users/forgot-password",
                    "/api/users/reset-password",
                    "/api/users/request-verify-token",
                    "/api/users/verify",
                ):
                    assert (
                        client.post(
                            path, json={"email": ACCOUNT["email"], "token": "x"}
                        ).status_code
                        == 404
                    )


def test_library_token_routes_refuse_without_token_secret(stores: Stores) -> None:
    """No throwaway per-process secret is generated when AUTH_TOKEN_SECRET is unset."""
    auth = _auth(stores)
    app = _app(stores, auth)
    app.include_router(auth.library.get_reset_password_router(), prefix="/api/users")
    app.include_router(auth.library.get_verify_router(AuthUser), prefix="/api/users")
    with _browser(app) as client:
        _register(client)
        with pytest.raises(RuntimeError, match="AUTH_TOKEN_SECRET"):
            client.post("/api/users/forgot-password", json={"email": ACCOUNT["email"]})
        with pytest.raises(RuntimeError, match="AUTH_TOKEN_SECRET"):
            client.post(
                "/api/users/reset-password", json={"token": "x", "password": "a new secret"}
            )
        with pytest.raises(RuntimeError, match="AUTH_TOKEN_SECRET"):
            client.post("/api/users/request-verify-token", json={"email": ACCOUNT["email"]})
        with pytest.raises(RuntimeError, match="AUTH_TOKEN_SECRET"):
            client.post("/api/users/verify", json={"token": "x"})


def test_require_verified_refuses_startup_without_mail_config(stores: Stores) -> None:
    from infra2_sdk.notify import Notify

    with pytest.raises(ValueError, match="APP_PUBLIC_URL"):
        _auth(stores, require_verified=True, token_secret=_TEST_TOKEN_SECRET)
    with pytest.raises(ValueError, match="AUTH_TOKEN_SECRET"):
        _auth(stores, require_verified=True, public_url=_TEST_PUBLIC_URL)
    with pytest.raises(ValueError, match="mail channel"):
        _auth(
            stores,
            require_verified=True,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=Notify("mail=json://127.0.0.1:9/hook"),
        )


def test_public_url_and_path_validation(stores: Stores) -> None:
    for bad_url in (
        "ftp://app.example.test",
        "https://user:pass@app.example.test",
        "https://app.example.test?a=1",
        "https://app.example.test#frag",
        "not-a-url",
    ):
        with pytest.raises(ValueError, match="public_url"):
            _auth(stores, public_url=bad_url)
    for bad_path in (
        "reset",
        "//evil.example/reset",
        "https://evil.example/reset",
        "/a?b=1",
        "/a#b",
        "/a b",
    ):
        with pytest.raises(ValueError, match="reset_path"):
            _auth(stores, reset_path=bad_path)
        with pytest.raises(ValueError, match="verify_path"):
            _auth(stores, verify_path=bad_path)
    with pytest.raises(ValueError, match="at least 32 characters"):
        _auth(stores, token_secret="too-short")


def test_password_reset_flow_revokes_sessions_bearer_and_api_keys_and_ignores_host(
    stores: Stores,
) -> None:
    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        app, _auth_obj = _api_key_app(
            stores,
            public_url=f"{_TEST_PUBLIC_URL}/",
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
            reset_path="/accounts/reset",
        )
        with _browser(app) as client:
            _register(client)
            # Registration sent a verification email too (mail #1).
            mails = _wait_for_mails(http_url, 1)
            assert len(mails) == 1
            verify_token = _extract_token(
                mails[0]["body"], f"{_TEST_PUBLIC_URL}/verify-email?token="
            )
            assert mails[0]["to"] == [ACCOUNT["email"]]
            assert "evil.example" not in mails[0]["raw"]

            _login(client)
            bearer_token = client.post(
                "/api/users/bearer/login",
                data={"username": ACCOUNT["email"], "password": ACCOUNT["password"]},
            ).json()["access_token"]
            bearer_header = {"Authorization": f"Bearer {bearer_token}"}
            api_key = _create_key(client, password=ACCOUNT["password"]).json()["key"]
            key_header = {"Authorization": f"Bearer {api_key}"}

            # Forged Host header must NOT influence the link; cross-origin Origin is refused.
            assert (
                client.post(
                    "/api/users/forgot-password",
                    json={"email": ACCOUNT["email"]},
                    headers={"Origin": "https://evil.example"},
                ).status_code
                == 403
            )
            forgot = client.post(
                "/api/users/forgot-password",
                json={"email": ACCOUNT["email"]},
                headers={"Host": "evil.example"},
            )
            assert (forgot.status_code, forgot.json()) == (202, {"detail": "Accepted"})

            mails = _wait_for_mails(http_url, 2)
            assert len(mails) == 2
            reset_mail = mails[1]
            assert reset_mail["to"] == [ACCOUNT["email"]]
            assert "evil.example" not in reset_mail["body"]
            reset_token = _extract_token(
                reset_mail["body"], f"{_TEST_PUBLIC_URL}/accounts/reset?token="
            )

            # Cross-kind replay fails.
            assert client.post("/api/users/verify", json={"token": reset_token}).status_code == 400
            assert (
                client.post(
                    "/api/users/reset-password",
                    json={"token": verify_token, "password": "a brand new secret"},
                ).status_code
                == 400
            )

            # Weak password fails and does not consume the token.
            weak = client.post(
                "/api/users/reset-password", json={"token": reset_token, "password": "short"}
            )
            assert weak.status_code == 400
            assert weak.json()["detail"]["code"] == "RESET_PASSWORD_INVALID_PASSWORD"

            # Valid reset succeeds and ends cookie session, bearer session, and API key.
            done = client.post(
                "/api/users/reset-password",
                json={"token": reset_token, "password": "a brand new secret"},
            )
            assert done.status_code == 200
            assert client.get("/api/private").status_code == 401
            assert client.get("/api/private", headers=bearer_header).status_code == 401
            assert client.get("/api/key-only", headers=key_header).status_code == 401

            # Second use of the same reset token fails.
            replay = client.post(
                "/api/users/reset-password",
                json={"token": reset_token, "password": "another new secret"},
            )
            assert (replay.status_code, replay.json()["detail"]) == (
                400,
                "RESET_PASSWORD_BAD_TOKEN",
            )

            # New password works.
            assert _login(client, password="a brand new secret").status_code == 204


def test_verify_flow_and_require_verified_and_operator_actions(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        auth = _auth(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
            require_verified=True,
        )
        app = _app(stores, auth=auth)
        monkeypatch.setattr(sys.modules[__name__], "OPERATED_VERIFY", auth, raising=False)

        def operate(action: str, email: str, *extra: str, password: str = "") -> None:
            monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
            monkeypatch.setattr(
                sys,
                "argv",
                ["auth", f"{__name__}:OPERATED_VERIFY", action, "--email", email, *extra],
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                runpy.run_module("infra2_sdk.auth", run_name="__main__")

        with _browser(app) as client:
            assert _register(client).status_code == 201
            mails = _wait_for_mails(http_url, 1)
            assert len(mails) == 1
            verify_token = _extract_token(
                mails[0]["body"], f"{_TEST_PUBLIC_URL}/verify-email?token="
            )
            assert mails[0]["to"] == [ACCOUNT["email"]]

            # Unverified account cannot sign in via cookie or bearer.
            bad_cookie = _login(client)
            assert (bad_cookie.status_code, bad_cookie.json()["detail"]) == (
                400,
                "LOGIN_USER_NOT_VERIFIED",
            )
            bad_bearer = client.post(
                "/api/users/bearer/login",
                data={"username": ACCOUNT["email"], "password": ACCOUNT["password"]},
            )
            assert (bad_bearer.status_code, bad_bearer.json()["detail"]) == (
                400,
                "LOGIN_USER_NOT_VERIFIED",
            )

            # Requesting another verification link works and sends to account email.
            req = client.post("/api/users/request-verify-token", json={"email": ACCOUNT["email"]})
            assert (req.status_code, req.json()) == (202, {"detail": "Accepted"})
            mails = _wait_for_mails(http_url, 2)
            assert len(mails) == 2

            # Verifying with the first token succeeds and is single-use.
            verified = client.post("/api/users/verify", json={"token": verify_token})
            assert verified.status_code == 200
            assert verified.json()["is_verified"] is True
            assert client.post("/api/users/verify", json={"token": verify_token}).status_code == 400
            assert _login(client).status_code == 204
            assert client.get("/api/private").status_code == 200

            # Operator create marks account verified when require_verified=True.
            operate("create", "admin@example.com", "--name", "Admin", password="correct horse")
            assert _login(client, email="admin@example.com").status_code == 204

            # Operator verify marks an existing unverified account verified.
            assert _register(client, email="bob@example.com", display_name="Bob").status_code == 201
            assert _login(client, email="bob@example.com").status_code == 400
            operate("verify", "bob@example.com")
            assert _login(client, email="bob@example.com").status_code == 204


def test_tokens_work_across_two_instances_and_reject_wrong_secret(stores: Stores) -> None:
    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        inst1 = _app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
        )
        inst2 = _app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
        )
        inst3 = _app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret="a-different-secret-value-for-testing",
            notify=notifier,
        )
        with _browser(inst1) as c1, _browser(inst2) as c2, _browser(inst3) as c3:
            _register(c1)
            mails = _wait_for_mails(http_url, 1)
            verify_token = _extract_token(
                mails[0]["body"], f"{_TEST_PUBLIC_URL}/verify-email?token="
            )

            # Wrong secret rejects token without consuming it.
            assert c3.post("/api/users/verify", json={"token": verify_token}).status_code == 400
            # Second instance sharing AUTH_TOKEN_SECRET + Redis consumes it cleanly.
            assert c2.post("/api/users/verify", json={"token": verify_token}).status_code == 200
            # Replay on first instance fails.
            assert c1.post("/api/users/verify", json={"token": verify_token}).status_code == 400


def test_forgot_password_answers_before_db_lookup_and_matches_unknown(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase

    started = threading.Event()
    release = threading.Event()
    original_get_by_email = SQLAlchemyUserDatabase.get_by_email

    async def slow_get_by_email(self: Any, email: str) -> Any:
        started.set()
        await asyncio.to_thread(release.wait, 5.0)
        return await original_get_by_email(self, email)

    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        app = _app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
        )
        with _browser(app) as client:
            _register(client)
            _wait_for_mails(http_url, 1)

            async def run_check() -> None:
                monkeypatch.setattr(SQLAlchemyUserDatabase, "get_by_email", slow_get_by_email)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="https://testserver"
                ) as ac:
                    t0 = time.monotonic()
                    known = await ac.post(
                        "/api/users/forgot-password", json={"email": ACCOUNT["email"]}
                    )
                    elapsed_known = time.monotonic() - t0
                    assert (known.status_code, known.json()) == (202, {"detail": "Accepted"})
                    assert elapsed_known < 0.5, f"route waited for DB lookup: {elapsed_known:.3f}s"

                    t1 = time.monotonic()
                    unknown = await ac.post(
                        "/api/users/forgot-password", json={"email": "nobody@example.com"}
                    )
                    elapsed_unknown = time.monotonic() - t1
                    assert (unknown.status_code, unknown.json()) == (
                        known.status_code,
                        known.json(),
                    )
                    assert elapsed_unknown < 0.5
                    release.set()
                    await asyncio.sleep(0.1)

            asyncio.run(run_check())
            assert started.is_set()
            # Only the known account received a reset mail (plus initial verify mail = 2).
            mails = _wait_for_mails(http_url, 2)
            assert len(mails) == 2
            assert mails[1]["to"] == [ACCOUNT["email"]]


def test_account_mail_limit_holds_across_rotating_ips(stores: Stores) -> None:
    import time

    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        app = _app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
            mail_limit="2/hour",
            client_address=lambda req: req.headers.get("x-forwarded-for", "0.0.0.0"),
        )
        with _browser(app) as client:
            _register(client)
            # Registration consumed 1 of 2 mails in the verify bucket.
            _wait_for_mails(http_url, 1)
            for idx in range(4):
                resp = client.post(
                    "/api/users/forgot-password",
                    json={"email": ACCOUNT["email"]},
                    headers={"X-Forwarded-For": f"198.51.100.{idx}"},
                )
                assert (resp.status_code, resp.json()) == (202, {"detail": "Accepted"})
            # Wait briefly for all background tasks to complete: reset bucket caps at 2.
            time.sleep(0.5)
            mails = _wait_for_mails(http_url, 3, timeout=2.0)
            assert len(mails) == 3
            # Reset exhaustion must NOT block verify bucket (1 of 2 used by registration).
            verify_resp = client.post(
                "/api/users/request-verify-token",
                json={"email": ACCOUNT["email"]},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            assert (verify_resp.status_code, verify_resp.json()) == (202, {"detail": "Accepted"})
            mails = _wait_for_mails(http_url, 4, timeout=2.0)
            assert len(mails) == 4


def test_mail_dispatch_hook_receives_only_kind_and_user_id(stores: Stores) -> None:
    import time

    dispatched: list[tuple[str, uuid.UUID]] = []

    async def enqueue(kind: str, user_id: uuid.UUID) -> None:
        dispatched.append((kind, user_id))

    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        auth = _auth(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
            mail_dispatch=enqueue,
        )
        app = _app(stores, auth=auth)
        with _browser(app) as client:
            made = _register(client)
            assert made.status_code == 201
            user_id = uuid.UUID(made.json()["id"])
            assert (
                client.post(
                    "/api/users/forgot-password", json={"email": ACCOUNT["email"]}
                ).status_code
                == 202
            )
            deadline = time.monotonic() + 5.0
            while len(dispatched) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            assert sorted(dispatched) == [("reset", user_id), ("verify", user_id)]
            # No mail sent until the worker calls auth.send_account_mail.
            assert _wait_for_mails(http_url, 1, timeout=0.3) == []
            asyncio.run(auth.send_account_mail("reset", user_id))
            mails = _wait_for_mails(http_url, 1)
            assert len(mails) == 1
            assert mails[0]["to"] == [ACCOUNT["email"]]


def test_account_mails_configured_from_shared_env_vars(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _mail_standin() as (smtp_port, http_url):
        monkeypatch.setenv("APP_PUBLIC_URL", _TEST_PUBLIC_URL)
        monkeypatch.setenv("AUTH_TOKEN_SECRET", _TEST_TOKEN_SECRET)
        monkeypatch.setenv(
            "NOTIFY_URLS",
            f"mail=mailto://127.0.0.1:{smtp_port}?from=noreply@app.example.test",
        )
        app = _app(stores)
        with _browser(app) as client:
            assert _register(client).status_code == 201
            mails = _wait_for_mails(http_url, 1)
            assert len(mails) == 1
            token = _extract_token(mails[0]["body"], f"{_TEST_PUBLIC_URL}/verify-email?token=")
            assert client.post("/api/users/verify", json={"token": token}).status_code == 200


def test_current_api_key_refuses_unverified_user_when_require_verified(stores: Stores) -> None:
    with _mail_standin() as (smtp_port, http_url):
        notifier = _make_mail_notifier(smtp_port)
        # First register & mint a key while require_verified is False (unverified account).
        setup_app, _setup_auth = _api_key_app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
        )
        with _browser(setup_app) as client:
            assert _register(client).status_code == 201
            mails = _wait_for_mails(http_url, 1)
            verify_token = _extract_token(
                mails[0]["body"], f"{_TEST_PUBLIC_URL}/verify-email?token="
            )
            _login(client)
            raw_key = _create_key(client, password=ACCOUNT["password"]).json()["key"]
            key_header = {"Authorization": f"Bearer {raw_key}"}
            assert client.get("/api/key-only", headers=key_header).status_code == 200

        # With require_verified=True, the pre-existing API key is refused with 403 until verified.
        strict_app, _strict_auth = _api_key_app(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            notify=notifier,
            require_verified=True,
        )
        with _browser(strict_app) as client:
            denied = client.get("/api/key-only", headers=key_header)
            assert (denied.status_code, denied.json()["detail"]) == (403, "EMAIL_NOT_VERIFIED")
            assert client.post("/api/users/verify", json={"token": verify_token}).status_code == 200
            assert client.get("/api/key-only", headers=key_header).status_code == 200


def test_account_mails_ignore_ambient_notify_urls_without_apprise_unless_required(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apps installing infra2-sdk[auth] without [notify] must not crash on ambient NOTIFY_URLS."""
    import importlib.util

    real_find_spec = importlib.util.find_spec

    def _no_apprise(name: str, package: str | None = None) -> Any:
        if name == "apprise":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _no_apprise)
    monkeypatch.setenv("NOTIFY_URLS", "mail=mailto://127.0.0.1:1025?from=a@b.test&to=c@b.test")

    # 1. Without APP_PUBLIC_URL/AUTH_TOKEN_SECRET, ambient NOTIFY_URLS is ignored.
    app = _app(stores)
    with _browser(app) as client:
        assert (
            client.post("/api/users/forgot-password", json={"email": "a@b.test"}).status_code == 404
        )

    # 2. Even with APP_PUBLIC_URL + AUTH_TOKEN_SECRET, missing apprise skips mail routes.
    monkeypatch.setenv("APP_PUBLIC_URL", _TEST_PUBLIC_URL)
    monkeypatch.setenv("AUTH_TOKEN_SECRET", _TEST_TOKEN_SECRET)
    app_with_vars = _app(stores)
    with _browser(app_with_vars) as client:
        assert (
            client.post("/api/users/forgot-password", json={"email": "a@b.test"}).status_code == 404
        )

    # 3. With require_verified=True, missing apprise fails closed.
    monkeypatch.setitem(sys.modules, "apprise", None)
    with pytest.raises(RuntimeError, match="apprise is required"):
        _app(stores, require_verified=True)


# --- OAuth (Google & GitHub) (#503) --------------------------------------------------------------

_GOOGLE_CID = "test-google-client-id"
_GOOGLE_SECRET = "test-google-client-secret"
_GITHUB_CID = "test-github-client-id"
_GITHUB_SECRET = "test-github-client-secret"


@contextlib.contextmanager
def _oauth_standin() -> Iterator[str]:
    import re
    import subprocess

    with subprocess.Popen(
        [sys.executable, "-m", "infra2_sdk.testkit", "serve", "oauth", "--port", "0"],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            port = int(re.search(r"port (\d+)", proc.stdout.readline()).group(1))
            yield f"http://127.0.0.1:{port}"
        finally:
            proc.kill()
            proc.wait(timeout=5)


def _set_oauth_identity(base_url: str, **fields: Any) -> None:
    resp = httpx.post(f"{base_url}/control/identity", json=fields, timeout=5.0)
    resp.raise_for_status()


def _oauth_received(base_url: str) -> dict[str, Any]:
    resp = httpx.get(f"{base_url}/received", timeout=5.0)
    resp.raise_for_status()
    return resp.json()


def _oauth_authorize_and_get_code(
    client: TestClient,
    provider: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Hit /authorize, follow provider authorize (no redirect), return (code, state, query)."""
    auth_resp = client.get(f"/api/users/oauth/{provider}/authorize", headers=headers)
    assert auth_resp.status_code == 200, auth_resp.text
    assert auth_resp.headers.get("cache-control") == "no-store"
    auth_url = auth_resp.json()["authorization_url"]
    prov_resp = httpx.get(auth_url, follow_redirects=False, timeout=5.0)
    assert prov_resp.status_code == 302, prov_resp.text
    location = urlsplit(prov_resp.headers["location"])
    from urllib.parse import parse_qs

    params = parse_qs(location.query)
    return params["code"][0], params["state"][0], location.query


def _oauth_app(
    stores: Stores,
    oauth_url: str,
    *,
    google: bool = True,
    github: bool = True,
    public_url: str = _TEST_PUBLIC_URL,
    token_secret: str = _TEST_TOKEN_SECRET,
    **kwargs: Any,
) -> tuple[FastAPI, Auth]:
    opts: dict[str, Any] = {
        "public_url": public_url,
        "token_secret": token_secret,
        "oauth_provider_urls": {
            "google": f"{oauth_url}/google",
            "github": f"{oauth_url}/github",
        },
        **kwargs,
    }
    if google:
        opts.setdefault("google_client_id", _GOOGLE_CID)
        opts.setdefault("google_client_secret", _GOOGLE_SECRET)
    if github:
        opts.setdefault("github_client_id", _GITHUB_CID)
        opts.setdefault("github_client_secret", _GITHUB_SECRET)
    auth = _auth(stores, **opts)
    app = _app(stores, auth=auth)

    @app.get("/")
    def landing(user: Annotated[AuthUser, Depends(auth.current_user)]) -> dict[str, str]:
        return {"email": user.email, "display_name": user.display_name}

    return app, auth


def test_oauth_metadata_stores_zero_provider_tokens() -> None:
    cols = set(Auth.metadata.tables["oauth_accounts"].c.keys())
    assert cols == {"id", "user_id", "oauth_name", "account_id", "account_email"}
    for forbidden in ("access_token", "refresh_token", "expires_at", "token_type", "id_token"):
        assert forbidden not in cols


def test_oauth_routes_mounted_only_when_all_required_config_present(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing APP_PUBLIC_URL / AUTH_TOKEN_SECRET -> neither provider mounts.
    app_none = _app(
        stores,
        google_client_id=_GOOGLE_CID,
        google_client_secret=_GOOGLE_SECRET,
        github_client_id=_GITHUB_CID,
        github_client_secret=_GITHUB_SECRET,
    )
    with _browser(app_none) as client:
        assert client.get("/api/users/oauth/google/authorize").status_code == 404
        assert client.get("/api/users/oauth/github/authorize").status_code == 404

    # Google id without secret -> 404; GitHub fully configured via env -> mounted.
    monkeypatch.setenv("APP_PUBLIC_URL", _TEST_PUBLIC_URL)
    monkeypatch.setenv("AUTH_TOKEN_SECRET", _TEST_TOKEN_SECRET)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", _GOOGLE_CID)
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", _GITHUB_CID)
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", _GITHUB_SECRET)
    app_partial = _app(stores)
    with _browser(app_partial) as client:
        assert client.get("/api/users/oauth/google/authorize").status_code == 404
        assert client.get("/api/users/oauth/github/authorize").status_code == 200

    # Invalid oauth_provider_urls rejected at construction.
    with pytest.raises(ValueError, match="oauth_provider_urls"):
        _auth(stores, oauth_provider_urls={"evil": "http://127.0.0.1:9999"})


def test_oauth_google_and_github_sign_in_create_once_and_reuse(stores: Stores) -> None:
    with _oauth_standin() as oauth_url:
        app, _auth_obj = _oauth_app(stores, oauth_url)
        with _browser(app) as client:
            # First Google sign-in creates 1 user + 1 oauth_accounts row and redirects to /.
            code, state, _ = _oauth_authorize_and_get_code(client, "google")
            cb = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code, "state": state},
                follow_redirects=False,
            )
            assert cb.status_code == 302, cb.text
            assert cb.headers["location"] == f"{_TEST_PUBLIC_URL}/"
            assert cb.headers.get("cache-control") == "no-store"
            me = client.get("/api/users/me")
            assert me.status_code == 200
            first_user_id = me.json()["id"]
            assert me.json()["email"] == "ada@oauth.example.com"
            assert me.json()["display_name"] == "Ada OAuth"
            assert me.json()["is_verified"] is True
            assert stores.rows("SELECT count(*) FROM users") == [(1,)]
            assert stores.rows(
                "SELECT oauth_name, account_id, account_email FROM oauth_accounts"
            ) == [("google", "people/oauth-user-1", "ada@oauth.example.com")]
            # Unusable password marker; password login fails safely.
            (stored_pw,) = stores.rows("SELECT hashed_password FROM users")[0]
            assert stored_pw == "!oauth"
            assert (
                client.post(
                    "/api/users/login",
                    data={"username": "ada@oauth.example.com", "password": "anything-at-all"},
                ).status_code
                == 400
            )
            # No provider tokens in Redis session values.
            rd = (
                redis.Redis.from_url(REAL_REDIS, decode_responses=True)
                if REAL_REDIS
                else fakeredis.FakeStrictRedis(server=stores.redis, decode_responses=True)
            )
            for key in stores.keys("session:"):
                val = rd.get(key) or ""
                assert "refresh-" not in val and "tok-" not in val

            # Second Google sign-in (new email) reuses the same user without mutating users.email.
            _set_oauth_identity(oauth_url, email="ada-new@oauth.example.com")
            code2, state2, _ = _oauth_authorize_and_get_code(client, "google")
            cb2 = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code2, "state": state2},
                follow_redirects=False,
            )
            assert cb2.status_code == 302
            assert client.get("/api/users/me").json()["id"] == first_user_id
            assert stores.rows("SELECT count(*) FROM users") == [(1,)]
            assert stores.rows("SELECT count(*) FROM oauth_accounts") == [(1,)]
            assert stores.rows("SELECT email FROM users") == [("ada@oauth.example.com",)]
            assert stores.rows("SELECT account_email FROM oauth_accounts") == [
                ("ada-new@oauth.example.com",)
            ]

            # GitHub sign-in with blank display name falls back to local-part & minimal scope.
            _set_oauth_identity(
                oauth_url, id="gh-42", email="grace@github.example.com", name="", login=""
            )
            gh_code, gh_state, _ = _oauth_authorize_and_get_code(client, "github")
            gh_cb = client.get(
                "/api/users/oauth/github/callback",
                params={"code": gh_code, "state": gh_state},
                follow_redirects=False,
            )
            assert gh_cb.status_code == 302
            assert gh_cb.headers["location"] == f"{_TEST_PUBLIC_URL}/"
            gh_me = client.get("/api/users/me").json()
            assert gh_me["email"] == "grace@github.example.com"
            assert gh_me["display_name"] == "grace"
            assert stores.rows("SELECT count(*) FROM users") == [(2,)]
            assert stores.rows("SELECT count(*) FROM oauth_accounts") == [(2,)]
            gh_auth_reqs = [
                r
                for r in _oauth_received(oauth_url)["accepted"]
                if r.get("provider") == "github" and r.get("step") == "authorize"
            ]
            assert gh_auth_reqs[-1]["scope"] == "read:user user:email"


def test_oauth_email_collision_does_not_take_over_password_account(stores: Stores) -> None:
    with _oauth_standin() as oauth_url:
        _set_oauth_identity(oauth_url, id="attacker-1", email=ACCOUNT["email"].upper())
        app, _auth_obj = _oauth_app(stores, oauth_url)
        with _browser(app) as client:
            assert _register(client).status_code == 201
        for provider in ("google", "github"):
            with _browser(app) as client:
                code, state, _ = _oauth_authorize_and_get_code(client, provider)
                resp = client.get(
                    f"/api/users/oauth/{provider}/callback",
                    params={"code": code, "state": state},
                    follow_redirects=False,
                )
                assert resp.status_code == 400, resp.text
                assert resp.json()["detail"] == "OAUTH_USER_ALREADY_EXISTS"
                assert client.get("/api/users/me").status_code == 401
        assert stores.rows("SELECT count(*) FROM users") == [(1,)]
        assert stores.rows("SELECT count(*) FROM oauth_accounts") == [(0,)]
        # Existing password account remains intact and usable.
        with _browser(app) as client:
            assert _login(client).status_code == 204
            assert client.get("/api/users/me").json()["email"] == ACCOUNT["email"]


def test_oauth_registration_policy_closed_and_first(stores: Stores) -> None:
    with _oauth_standin() as oauth_url:
        # Closed policy refuses new identities with 403 and zero rows.
        closed_app, _ = _oauth_app(stores, oauth_url, registration="closed")
        with _browser(closed_app) as client:
            code, state, _ = _oauth_authorize_and_get_code(client, "google")
            denied = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code, "state": state},
                follow_redirects=False,
            )
            assert denied.status_code == 403
            assert stores.rows("SELECT count(*) FROM users") == [(0,)]
            assert stores.rows("SELECT count(*) FROM oauth_accounts") == [(0,)]

        # First policy lets the first identity in, refuses the second with 403 & zero extra rows,
        # and still allows the first linked identity to sign in again.
        first_app, _ = _oauth_app(stores, oauth_url, registration="first")
        with _browser(first_app) as client:
            code1, state1, _ = _oauth_authorize_and_get_code(client, "google")
            ok = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code1, "state": state1},
                follow_redirects=False,
            )
            assert ok.status_code == 302
            assert stores.rows("SELECT count(*) FROM users") == [(1,)]
            assert stores.rows("SELECT count(*) FROM oauth_accounts") == [(1,)]

        _set_oauth_identity(oauth_url, id="oauth-user-2", email="second@oauth.example.com")
        with _browser(first_app) as client:
            code2, state2, _ = _oauth_authorize_and_get_code(client, "google")
            refused = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code2, "state": state2},
                follow_redirects=False,
            )
            assert refused.status_code == 403
            assert stores.rows("SELECT count(*) FROM users") == [(1,)]
            assert stores.rows("SELECT count(*) FROM oauth_accounts") == [(1,)]

        _set_oauth_identity(oauth_url, id="oauth-user-1", email="ada@oauth.example.com")
        with _browser(closed_app) as client:
            code3, state3, _ = _oauth_authorize_and_get_code(client, "google")
            returning = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code3, "state": state3},
                follow_redirects=False,
            )
            assert returning.status_code == 302


def test_oauth_forged_host_cross_process_state_and_unverified_email(stores: Stores) -> None:
    with _oauth_standin() as oauth_url:
        app_a, _ = _oauth_app(stores, oauth_url, token_secret=_TEST_TOKEN_SECRET)
        app_b, _ = _oauth_app(stores, oauth_url, token_secret=_TEST_TOKEN_SECRET)
        app_other_secret, _ = _oauth_app(stores, oauth_url, token_secret="z" * 48)
        forged_headers = {
            "Host": "evil.example",
            "X-Forwarded-Host": "evil.example",
            "Origin": "https://evil.example",
        }
        with _browser(app_a) as client_a:
            code, state, _ = _oauth_authorize_and_get_code(
                client_a, "google", headers=forged_headers
            )
            cookies = dict(client_a.cookies)

        expected_redirect = f"{_TEST_PUBLIC_URL}/api/users/oauth/google/callback"
        seen = _oauth_received(oauth_url)["accepted"]
        assert seen[0]["redirect_uri"] == expected_redirect

        # Wrong secret refuses state before exchanging code.
        with _browser(app_other_secret) as client_bad:
            client_bad.cookies.update(cookies)
            assert (
                client_bad.get(
                    "/api/users/oauth/google/callback",
                    params={"code": code, "state": state},
                ).status_code
                == 400
            )

        # Cross-provider state replay refuses before exchanging code.
        with _browser(app_b) as client_replay:
            client_replay.cookies.update(cookies)
            assert (
                client_replay.get(
                    "/api/users/oauth/github/callback",
                    params={"code": code, "state": state},
                ).status_code
                == 400
            )

        # Missing CSRF cookie refuses before exchanging code.
        with _browser(app_b) as client_no_csrf:
            assert (
                client_no_csrf.get(
                    "/api/users/oauth/google/callback",
                    params={"code": code, "state": state},
                ).status_code
                == 400
            )

        # Fresh instance with same AUTH_TOKEN_SECRET succeeds and ignores forged Host.
        with _browser(app_b) as client_b:
            client_b.cookies.update(cookies)
            cb = client_b.get(
                "/api/users/oauth/google/callback",
                params={"code": code, "state": state},
                headers=forged_headers,
                follow_redirects=False,
            )
            assert cb.status_code == 302
            assert cb.headers["location"] == f"{_TEST_PUBLIC_URL}/"

        # Unverified provider email is rejected with 400 and creates zero rows.
        _set_oauth_identity(
            oauth_url, id="unverified-1", email="unverified@oauth.example.com", verified=False
        )
        with _browser(app_b) as client_u:
            u_code, u_state, _ = _oauth_authorize_and_get_code(client_u, "google")
            u_cb = client_u.get(
                "/api/users/oauth/google/callback",
                params={"code": u_code, "state": u_state},
                follow_redirects=False,
            )
            assert u_cb.status_code == 400
            assert u_cb.json()["detail"] == "OAUTH_NOT_AVAILABLE_EMAIL"
        assert stores.rows("SELECT count(*) FROM users") == [(1,)]


def test_oauth_passwordless_account_messages_and_reset_mail_sets_password(stores: Stores) -> None:
    with _oauth_standin() as oauth_url, _mail_standin() as (smtp_port, mail_http_url):
        notifier = _make_mail_notifier(smtp_port)
        app, _ = _oauth_app(stores, oauth_url, notify=notifier)
        with _browser(app) as client:
            code, state, _ = _oauth_authorize_and_get_code(client, "google")
            cb = client.get(
                "/api/users/oauth/google/callback",
                params={"code": code, "state": state},
                follow_redirects=False,
            )
            assert cb.status_code == 302
            for method, path, payload in (
                (
                    "POST",
                    "/api/users/me/password",
                    {"old_password": "x", "new_password": "new password 1"},
                ),
                ("DELETE", "/api/users/me", {"password": "x"}),
                ("POST", "/api/users/api-keys", {"name": "k", "password": "x"}),
            ):
                resp = client.request(method, path, json=payload)
                assert resp.status_code == 400, (method, path, resp.text)
                assert "password reset" in resp.json()["detail"].lower()

            # Setting a password via reset mail ends the old session and unlocks password flows.
            assert (
                client.post(
                    "/api/users/forgot-password", json={"email": "ada@oauth.example.com"}
                ).status_code
                == 202
            )
            mails = _wait_for_mails(mail_http_url, 1)
            token = _extract_token(mails[0]["body"], f"{_TEST_PUBLIC_URL}/reset-password?token=")
            assert (
                client.post(
                    "/api/users/reset-password",
                    json={"token": token, "password": "brand new secret pw"},
                ).status_code
                == 200
            )
            assert client.get("/api/users/me").status_code == 401
            assert (
                client.post(
                    "/api/users/login",
                    data={"username": "ada@oauth.example.com", "password": "brand new secret pw"},
                ).status_code
                == 204
            )
            assert (
                client.post(
                    "/api/users/me/password",
                    json={"old_password": "brand new secret pw", "new_password": "even newer pw 2"},
                ).status_code
                == 204
            )
            assert (
                client.request(
                    "DELETE", "/api/users/me", json={"password": "even newer pw 2"}
                ).status_code
                == 204
            )


def test_oauth_full_http_redirect_lands_signed_in_on_app_page(stores: Stores) -> None:
    """End-to-end HTTP redirect chain against a real uvicorn server + testkit oauth stand-in."""
    import socket
    import time

    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    app_port = sock.getsockname()[1]
    public_url = f"http://127.0.0.1:{app_port}"

    with _oauth_standin() as oauth_url:
        app, _ = _oauth_app(stores, oauth_url, public_url=public_url)
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            with httpx.Client(base_url=public_url, follow_redirects=False, timeout=10.0) as http:
                auth_resp = http.get("/api/users/oauth/google/authorize")
                assert auth_resp.status_code == 200
                # Simulate browser localhost trustworthiness for Secure cookies over http://127.0.0.1.
                csrf_val = auth_resp.cookies.get("session_oauth_google")
                assert csrf_val
                prov_resp = http.get(auth_resp.json()["authorization_url"])
                assert prov_resp.status_code == 302
                cb_resp = http.get(
                    prov_resp.headers["location"],
                    headers={"Cookie": f"session_oauth_google={csrf_val}"},
                )
                assert cb_resp.status_code == 302
                assert cb_resp.headers["location"] == f"{public_url}/"
                session_val = cb_resp.cookies.get("session")
                assert session_val
                landed = http.get(
                    cb_resp.headers["location"],
                    headers={"Cookie": f"session={session_val}"},
                )
                assert landed.status_code == 200
                assert str(landed.url) == f"{public_url}/"
                assert landed.json()["email"] == "ada@oauth.example.com"
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)
            sock.close()


def test_oauth_provider_urls_split_internal_and_public_endpoints(stores: Stores) -> None:
    """Tuple (internal, public) sends browser redirects to public and exchanges to internal."""
    with pytest.raises(ValueError, match="oauth_provider_urls"):
        _auth(stores, oauth_provider_urls={"google": ("", "https://public.example")})
    with pytest.raises(ValueError, match="oauth_provider_urls"):
        _auth(stores, oauth_provider_urls={"google": ("http://internal:8085", "ftp://bad")})

    with _oauth_standin() as oauth_url:
        public_origin = "https://oauth-public.example"
        auth = _auth(
            stores,
            public_url=_TEST_PUBLIC_URL,
            token_secret=_TEST_TOKEN_SECRET,
            google_client_id=_GOOGLE_CID,
            google_client_secret=_GOOGLE_SECRET,
            github_client_id=_GITHUB_CID,
            github_client_secret=_GITHUB_SECRET,
            oauth_provider_urls={
                "google": (f"{oauth_url}/google/", f"{public_origin}/google/"),
                "github": (f"{oauth_url}/github", f"{public_origin}/github"),
            },
        )
        app = _app(stores, auth=auth)
        with _browser(app) as client:
            for provider, auth_path, expected_email in (
                ("google", "/google/o/oauth2/v2/auth", "ada@oauth.example.com"),
                ("github", "/github/login/oauth/authorize", "grace@oauth.example.com"),
            ):
                if provider == "github":
                    _set_oauth_identity(oauth_url, id="gh-split-2", email=expected_email)
                auth_resp = client.get(f"/api/users/oauth/{provider}/authorize")
                assert auth_resp.status_code == 200, auth_resp.text
                auth_url = auth_resp.json()["authorization_url"]
                assert auth_url.startswith(f"{public_origin}{auth_path}"), auth_url

                # Rewrite the browser-facing origin back to the stand-in to obtain code/state,
                # then verify the server exchanges code and fetches profile against internal_url.
                internal_auth_url = auth_url.replace(public_origin, oauth_url, 1)
                prov_resp = httpx.get(internal_auth_url, follow_redirects=False, timeout=5.0)
                assert prov_resp.status_code == 302, prov_resp.text
                from urllib.parse import parse_qs

                params = parse_qs(urlsplit(prov_resp.headers["location"]).query)
                cb = client.get(
                    f"/api/users/oauth/{provider}/callback",
                    params={"code": params["code"][0], "state": params["state"][0]},
                    follow_redirects=False,
                )
                assert cb.status_code == 302, cb.text
                me = client.get("/api/users/me")
                assert me.status_code == 200
                assert me.json()["email"] == expected_email
                client.post("/api/users/logout")

            seen = _oauth_received(oauth_url)["accepted"]
            steps = {(r.get("provider"), r.get("step")) for r in seen}
            assert ("google", "token") in steps
            assert ("github", "token") in steps
