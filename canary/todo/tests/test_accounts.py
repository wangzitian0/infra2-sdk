"""Who may read and write: accounts, ownership, the feed that everyone reads, and avatars."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any

import feed
import pytest
from conftest import (
    FakeRedis,
    FakeTodoPgConnection,
    load_todo_module,
    sign_in,
    wire_fake_redis,
    wire_fake_todo_pg,
)
from starlette.testclient import TestClient

from infra2_sdk.storage import S3NotFoundError, S3UnavailableError

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16


class FakeS3:
    bucket = "canary"
    objects: dict[str, bytes] = {}

    @classmethod
    def from_env(cls, *_a: Any, **_k: Any) -> FakeS3:
        return cls()

    def __enter__(self) -> FakeS3:
        return self

    def __exit__(self, *_a: object) -> bool:
        return False

    def client(self) -> FakeS3:
        return self

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.objects.pop(Key, None)

    async def aput_bytes(
        self, key: str, data: bytes, *, content_type: str = "application/octet-stream"
    ) -> None:
        self.objects[key] = data

    async def aget_bytes(self, key: str) -> bytes:
        if key not in self.objects:
            raise S3NotFoundError(key)
        return self.objects[key]


@pytest.fixture
def slot(monkeypatch) -> SimpleNamespace:
    module = load_todo_module("todo_app_accounts")
    store = wire_fake_todo_pg(monkeypatch)
    redis = wire_fake_redis(monkeypatch, module)
    events: list[str] = []
    monkeypatch.setattr(module, "S3", FakeS3)
    monkeypatch.setattr(FakeS3, "objects", {})
    monkeypatch.setattr(module, "track_event", lambda name, _props=None: events.append(name))
    for name in ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        monkeypatch.setenv(name, "http://s3:9000")

    def browser() -> TestClient:
        return TestClient(module.fastapi_app, base_url="https://testserver")

    return SimpleNamespace(module=module, store=store, redis=redis, events=events, browser=browser)


def _people(slot: SimpleNamespace) -> tuple[TestClient, TestClient, TestClient]:
    """Ada and Bob, signed in, and a stranger."""
    ada, bob, stranger = slot.browser(), slot.browser(), slot.browser()
    sign_in(ada)
    sign_in(bob, email="bob@example.com", name="Bob")
    return ada, bob, stranger


def _add(client: TestClient, title: str) -> int:
    made = client.post("/api/todos", json={"title": title})
    assert made.status_code == 201, made.text
    return made.json()["id"]


def test_everyone_reads_the_list_newest_first_with_its_authors_and_no_email(slot) -> None:
    ada, bob, stranger = _people(slot)
    _add(ada, "first")
    _add(bob, "second")

    answer = stranger.get("/api/todos")
    assert answer.status_code == 200
    assert [(row["title"], row["author_name"]) for row in answer.json()] == [
        ("second", "Bob"),
        ("first", "Ada"),
    ]
    assert "@example.com" not in answer.text and "password" not in answer.text


def test_an_account_holds_a_limited_number_of_todos(slot, monkeypatch) -> None:
    monkeypatch.setattr(slot.module, "TODOS_PER_ACCOUNT", 2)
    ada, bob, stranger = _people(slot)
    first = _add(ada, "one")
    _add(ada, "two")

    refused = ada.post("/api/todos", json={"title": "three"})

    assert refused.status_code == 409 and "at most 2" in refused.json()["error"]
    assert [row["title"] for row in stranger.get("/api/todos").json()] == ["two", "one"]
    _add(bob, "his")  # the limit is per account
    assert ada.delete(f"/api/todos/{first}").status_code == 200
    _add(ada, "three")


def test_the_account_is_locked_before_its_todos_are_counted(slot, monkeypatch) -> None:
    # The fake has one connection: the race shows only on PostgreSQL, so this holds the order.
    ada, _bob, _stranger = _people(slot)
    seen: list[str] = []
    run = FakeTodoPgConnection.execute

    def record(self: FakeTodoPgConnection, sql: str, params: tuple = ()) -> Any:
        seen.append(" ".join(sql.split()))
        return run(self, sql, params)

    monkeypatch.setattr(FakeTodoPgConnection, "execute", record)
    _add(ada, "one")

    def first(start: str) -> int:
        return next(at for at, sql in enumerate(seen) if sql.startswith(start))

    lock = first("SELECT id FROM users WHERE id = %s FOR UPDATE")
    assert lock < first("SELECT count(*) FROM todos") < first("INSERT INTO todos")


def test_an_account_deleted_meanwhile_is_401_and_not_a_server_error(slot, monkeypatch) -> None:
    ada, _bob, _stranger = _people(slot)
    run = FakeTodoPgConnection.execute
    gone = "SELECT id FROM users WHERE id = %s FOR UPDATE"

    def deleted(self: FakeTodoPgConnection, sql: str, params: tuple = ()) -> Any:
        if " ".join(sql.split()).startswith(gone):  # the row is not there any more
            return run(self, "SELECT 1 WHERE 0", ())
        return run(self, sql, params)

    monkeypatch.setattr(FakeTodoPgConnection, "execute", deleted)

    assert ada.post("/api/todos", json={"title": "one"}).status_code == 401


def test_an_unknown_capability_is_refused_before_the_database(slot) -> None:
    ada, _bob, _stranger = _people(slot)
    made = _add(ada, "one")

    for answer in (
        ada.post("/api/todos", json={"title": "two", "capability": "nonsense"}),
        ada.patch(f"/api/todos/{made}", json={"capability": "nonsense"}),
    ):
        assert answer.status_code == 400 and "nonsense" not in answer.text, answer.text


def test_mine_is_the_todos_of_the_signed_in_user(slot) -> None:
    ada, bob, stranger = _people(slot)
    _add(ada, "hers")
    _add(bob, "his")

    assert [row["title"] for row in ada.get("/api/todos/mine").json()] == ["hers"]
    assert [row["title"] for row in bob.get("/api/todos/mine").json()] == ["his"]
    assert stranger.get("/api/todos/mine").status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/todos"),
        ("PATCH", "/api/todos/1"),
        ("DELETE", "/api/todos/1"),
        ("POST", "/api/todos/1/remind"),
        ("POST", "/api/todos/summary"),
        ("PUT", "/api/users/me/avatar"),
        ("DELETE", "/api/users/me/avatar"),
        ("PATCH", "/api/users/me"),
        ("DELETE", "/api/users/me"),
    ],
)
def test_nobody_writes_without_signing_in(slot, method, path) -> None:
    ada, _, stranger = _people(slot)
    _add(ada, "hers")

    assert stranger.request(method, path, json={"title": "x"}).status_code == 401
    assert [row["title"] for row in stranger.get("/api/todos").json()] == ["hers"]


@pytest.mark.parametrize(
    ("method", "path"),
    [("PATCH", "/api/todos/{}"), ("DELETE", "/api/todos/{}"), ("POST", "/api/todos/{}/remind")],
)
def test_only_the_author_changes_a_todo(slot, monkeypatch, method, path) -> None:
    ada, bob, _ = _people(slot)
    todo_id = _add(ada, "hers")
    asked: list[int] = []
    monkeypatch.setenv("PREFECT_API_URL", "http://prefect:4200/api")
    monkeypatch.setattr(slot.module, "_schedule_reminder", lambda i, *_a: asked.append(i))
    before = slot.store.rows

    refused = bob.request(method, path.format(todo_id), json={"completed": True})
    assert (refused.status_code, refused.json()["error"]) == (403, "Not your todo")
    assert slot.store.rows == before and asked == []
    assert bob.request(method, path.format(999), json={}).status_code == 404


def test_a_todo_from_before_the_accounts_is_read_and_never_changed(slot) -> None:
    ada, _, stranger = _people(slot)
    slot.store.rows.append({"id": 1, "title": "old", "completed": False})

    (row,) = stranger.get("/api/todos").json()
    assert (row["title"], row["author_id"], row["author_name"]) == ("old", None, None)
    assert ada.patch("/api/todos/1", json={"completed": True}).status_code == 403
    assert ada.delete("/api/todos/1").status_code == 403


def test_a_page_of_another_origin_writes_nothing(slot) -> None:
    ada, _, _ = _people(slot)
    todo_id = _add(ada, "hers")
    evil = {"Origin": "https://evil.example"}

    assert ada.post("/api/todos", json={"title": "x"}, headers=evil).status_code == 403
    assert ada.delete(f"/api/todos/{todo_id}", headers=evil).status_code == 403
    assert ada.delete("/api/users/me", headers=evil).status_code == 403
    picture = {**evil, "Content-Type": "image/png"}
    assert ada.put("/api/users/me/avatar", content=PNG, headers=picture).status_code == 403
    assert len(slot.store.rows) == 1 and FakeS3.objects == {}


@pytest.mark.parametrize(("endpoint", "public"), [("", False), ("https://files.example", True)])
def test_a_signed_avatar_link_lasts_five_minutes(slot, monkeypatch, endpoint, public) -> None:
    asked: list[dict[str, Any]] = []

    def presign_get(_self: FakeS3, _key: str, **kwargs: Any) -> str:
        asked.append(kwargs)
        return "https://signed.example"

    monkeypatch.setattr(FakeS3, "presign_get", presign_get, raising=False)
    monkeypatch.setenv("S3_PUBLIC_ENDPOINT", endpoint)
    ada, _, _ = _people(slot)
    picture = {"Content-Type": "image/png"}
    assert ada.put("/api/users/me/avatar", content=PNG, headers=picture).status_code == 200

    link = ada.get(f"/api/users/{ada.get('/api/users/me').json()['id']}/avatar/link")

    assert link.json() == {"url": "https://signed.example", "expires_in": 300}
    assert asked == [{"expires_in": 300, "public": public}]


def test_the_feed_answers_from_redis_until_a_change(slot, monkeypatch) -> None:
    ada, _, stranger = _people(slot)
    todo_id = _add(ada, "tile the floor")
    reads: list[int] = []
    load = slot.module._list_todos_db

    def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append(1)
        return load(*args, **kwargs)

    monkeypatch.setattr(slot.module, "_list_todos_db", counted)
    first = stranger.get("/api/todos").json()
    assert stranger.get("/api/todos").json() == first and len(reads) == 1
    keys = slot.redis.keys("*feed:*")
    assert [key.rsplit(":", 1)[-1] for key in keys] == ["ids", "rows", "version"]
    assert 0 < slot.redis.client().ttl(keys[0]) <= feed.FEED_TTL_SECONDS

    ada.patch(f"/api/todos/{todo_id}", json={"completed": True})
    assert stranger.get("/api/todos").json()[0]["completed"] is True and len(reads) == 2
    ada.patch("/api/users/me", json={"display_name": "Ada L"})
    assert stranger.get("/api/todos").json()[0]["author_name"] == "Ada L"
    ada.delete(f"/api/todos/{todo_id}")
    assert stranger.get("/api/todos").json() == []


def test_the_feed_keeps_the_order_of_the_database_within_one_second(slot) -> None:
    ada, _, stranger = _people(slot)
    for title in ("a", "b", "c"):  # one `created_at` for all of them in the fake
        _add(ada, title)

    loaded = stranger.get("/api/todos").json()
    assert stranger.get("/api/todos").json() == loaded
    assert [row["title"] for row in loaded] == ["c", "b", "a"]


def test_the_list_comes_from_the_database_when_redis_does_not_answer(slot, monkeypatch) -> None:
    ada, _, stranger = _people(slot)
    _add(ada, "hers")
    down = FakeRedis()
    down.server.connected = False
    monkeypatch.setattr(slot.module, "_get_redis", lambda _url: down)

    assert [row["title"] for row in stranger.get("/api/todos").json()] == ["hers"]
    assert _add(ada, "another") > 0  # the change is kept; only the cache is not cleared


@pytest.mark.parametrize(
    ("content_type", "body", "status"),
    [
        ("image/svg+xml", b"<svg/>", 415),
        ("image/png", b"<html>not a picture</html>", 400),
        ("image/webp", b"RIFF0000WAVE", 400),
        ("image/png", PNG + b"0" * (256 * 1024), 413),
    ],
)
def test_an_avatar_is_a_small_picture(slot, content_type, body, status) -> None:
    ada, _, _ = _people(slot)
    answer = ada.put("/api/users/me/avatar", content=body, headers={"Content-Type": content_type})
    assert answer.status_code == status and FakeS3.objects == {}


def test_an_avatar_is_shown_to_everyone_and_replaced(slot) -> None:
    ada, _, stranger = _people(slot)
    _add(ada, "hers")
    png = {"Content-Type": "image/png"}
    assert ada.get("/api/users/me/avatar").json() == {"avatar": None}

    url = ada.put("/api/users/me/avatar", content=PNG, headers=png).json()["avatar"]
    assert ada.get("/api/users/me/avatar").json() == {"avatar": url}
    assert stranger.get("/api/todos").json()[0]["author_avatar"] == url
    got = stranger.get(url)
    assert (got.status_code, got.content, got.headers["content-type"]) == (200, PNG, "image/png")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert stranger.get(url.split("?")[0] + "/link").status_code == 401  # it names the store

    second = ada.put("/api/users/me/avatar", content=PNG + b"2", headers=png).json()["avatar"]
    assert second != url and len(FakeS3.objects) == 1  # the old picture is removed
    assert ada.delete("/api/users/me/avatar").status_code == 200
    assert FakeS3.objects == {} and stranger.get(second).status_code == 404
    assert stranger.get("/api/todos").json()[0]["author_avatar"] is None


def test_one_account_does_not_take_the_model_budget_of_the_others(slot, monkeypatch) -> None:
    ada, bob, _ = _people(slot)
    monkeypatch.setattr(slot.module, "SUMMARY_USER_REQUESTS", 2)
    shared = slot.module.RateLimitWindow(max_requests=3, window_seconds=60.0)
    monkeypatch.setattr(slot.module, "SUMMARY_RATE_LIMIT", shared)

    taken = [ada.post("/api/todos/summary").status_code for _ in range(4)]
    assert taken[:2] != [429, 429] and taken[2:] == [429, 429]
    assert bob.post("/api/todos/summary").status_code != 429  # Ada's refusals cost nothing
    assert bob.post("/api/todos/summary").status_code == 429  # the budget of the App holds


def test_an_object_store_that_is_down_is_503(slot, monkeypatch) -> None:
    ada, _, stranger = _people(slot)
    png = {"Content-Type": "image/png"}
    url = ada.put("/api/users/me/avatar", content=PNG, headers=png).json()["avatar"]

    async def down(*_a: Any, **_k: Any) -> Any:
        raise S3UnavailableError("EndpointConnectionError: http://s3:9000")

    monkeypatch.setattr(FakeS3, "aget_bytes", down)
    monkeypatch.setattr(FakeS3, "aput_bytes", down)
    assert stranger.get(url).status_code == 503
    assert ada.put("/api/users/me/avatar", content=PNG, headers=png).status_code == 503


def test_a_wrong_s3_bucket_is_503_on_avatar_upload_and_read(slot, monkeypatch) -> None:
    import boto3
    import botocore.exceptions

    from infra2_sdk.storage import S3

    ada, _, stranger = _people(slot)
    png = {"Content-Type": "image/png"}
    url = ada.put("/api/users/me/avatar", content=PNG, headers=png).json()["avatar"]

    class _NoSuchBucketClient:
        def _fail(self, op: str) -> Any:
            raise botocore.exceptions.ClientError(
                {
                    "Error": {"Code": "NoSuchBucket", "Message": "bucket does not exist"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                op,
            )

        def put_object(self, **_kw: Any) -> Any:
            return self._fail("PutObject")

        def get_object(self, **_kw: Any) -> Any:
            return self._fail("GetObject")

        def close(self) -> None:
            return None

    monkeypatch.setattr(slot.module, "S3", S3)
    monkeypatch.setattr(boto3, "client", lambda *_a, **_k: _NoSuchBucketClient())
    monkeypatch.setenv("S3_BUCKET", "wrong-bucket")

    upload = ada.put("/api/users/me/avatar", content=PNG, headers=png)
    assert upload.status_code == 503
    assert upload.json()["detail"] == "s3_unavailable"

    read = stranger.get(url)
    assert read.status_code == 503
    assert read.json()["detail"] == "s3_unavailable"


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "x" * 201},
        {"title": "x" * 1_000_000},
        {"title": "a\x00b"},
        {"title": "a\ud800b"},
        {"title": "two\nlines"},
        {"title": "fine", "project": "a\x00b"},
    ],
)
def test_a_title_is_one_short_line(slot, fields) -> None:
    """Everyone reads every title: one account must not make the list large for all."""
    ada, _, stranger = _people(slot)
    todo_id = _add(ada, "x" * 200)
    body = json.dumps(fields).encode()  # a lone surrogate travels only as an escape
    for method, path in (("POST", "/api/todos"), ("PATCH", f"/api/todos/{todo_id}")):
        answer = ada.request(
            method, path, content=body, headers={"Content-Type": "application/json"}
        )
        assert answer.status_code == 400, (method, answer.text[:200])
        assert len(answer.content) < 2000  # the refusal does not send the input back
    assert [row["title"] for row in stranger.get("/api/todos").json()] == ["x" * 200]


def test_a_deleted_account_leaves_no_todo_and_no_picture(slot) -> None:
    ada, bob, stranger = _people(slot)
    _add(ada, "hers")
    _add(bob, "his")
    ada.put("/api/users/me/avatar", content=PNG, headers={"Content-Type": "image/png"})
    token = ada.cookies["todo_login"]
    assert len(stranger.get("/api/todos").json()) == 2  # now in the feed

    proof = {"password": "correct horse"}
    assert ada.request("DELETE", "/api/users/me", json=proof).status_code == 204
    assert [row["title"] for row in stranger.get("/api/todos").json()] == ["his"]
    assert FakeS3.objects == {}
    ada.cookies.set("todo_login", token)
    assert ada.get("/api/todos/mine").status_code == 401


def test_account_actions_are_recorded_with_their_outcome(slot, caplog) -> None:
    ada = slot.browser()
    with caplog.at_level("INFO"):
        sign_in(ada)
        ada.post("/api/users/login", data={"username": "ada@example.com", "password": "wrong one"})
        ada.post("/api/users/register", json={"email": "x@example.com"})
        ada.post("/api/users/logout")

    logged = caplog.text
    assert "canary_user_registered outcome=ok" in logged
    assert "canary_user_registered outcome=rejected" in logged
    assert "canary_user_signed_in outcome=rejected" in logged
    assert "canary_user_signed_out outcome=ok" in logged
    assert slot.events == [
        "canary_user_registered",
        "canary_user_signed_in",
        "canary_user_signed_out",
    ]
    assert "correct horse" not in logged and "wrong one" not in logged
    assert os.environ["DATABASE_URL"] not in logged


def test_every_script_of_the_page_parses_and_no_control_hides_a_handler(slot, monkeypatch) -> None:
    """A browser is the one judge of the page; these are two faults that it found."""
    monkeypatch.setenv("NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com")
    monkeypatch.setenv("OPENPANEL_CLIENT_ID", "cid")
    monkeypatch.setenv("OPENPANEL_API_URL", "https://op.example.com")
    page = slot.browser().get("/").text
    handlers = set(re.findall(r'on(?:submit|click|change)="(\w+)\(', page))
    controls = set(re.findall(r'<(?:button|input|select)[^>]*\sname="(\w+)"', page))
    assert handlers and controls and not handlers & controls

    if (node := shutil.which("node")) is None:
        pytest.skip("node is not installed: the scripts are not parsed")
    scripts = [body for body in re.findall(r"<script[^>]*>(.*?)</script>", page, re.S) if body]
    assert any("browser.page_load" in body for body in scripts)
    for body in scripts:
        checked = subprocess.run(
            [node, "--check", "-"], input=body, capture_output=True, text=True, check=False
        )
        assert checked.returncode == 0, checked.stderr
