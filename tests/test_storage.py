"""Black-box tests for `infra2_sdk.storage`: standard psycopg, redis-py, and boto3 adapters."""

from __future__ import annotations

import json
from contextlib import AbstractContextManager, nullcontext
from typing import Any

import boto3
import botocore.exceptions
import psycopg
import pytest
import redis
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import ProbeResult
from infra2_sdk.storage import (
    S3,
    Postgres,
    Redis,
    S3NotFoundError,
    S3UnavailableError,
    unavailable_store,
)


def test_postgres_from_env_dsn_connect_and_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="DATABASE_URL"):
        Postgres.from_env({})
    with pytest.raises(ValueError, match="scheme"):
        Postgres(url="mysql://u:p@localhost/db")

    # Non-env Postgres instance still scrubs bare URL password when driver quotes only password.
    pg = Postgres.from_env(
        {"DATABASE_URL": "postgresql+asyncpg://app:pgnonenvpw99@db.internal:5432/appdb"},
        connect_timeout=3.0,
        statement_timeout=2.5,
    )
    assert pg.dsn == "postgresql://app:pgnonenvpw99@db.internal:5432/appdb"
    assert "pgnonenvpw99" not in repr(pg)

    connect_calls: list[tuple[str, dict[str, Any]]] = []
    executed_sql: list[str] = []

    class _FakeCursor(AbstractContextManager["_FakeCursor"]):
        def __init__(self) -> None:
            self._last = ""

        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str) -> None:
            self._last = sql
            executed_sql.append(sql)

        def fetchone(self) -> tuple[Any, ...]:
            if "SELECT title" in self._last:
                return ("ok",)
            return (1,)

    class _FakeConn(AbstractContextManager["_FakeConn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    def _fake_connect(dsn: str, **kwargs: Any) -> _FakeConn:
        connect_calls.append((dsn, kwargs))
        return _FakeConn()

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    with pg.connect(autocommit=True) as conn:
        assert conn is not None
    assert connect_calls[0][0] == pg.dsn
    assert connect_calls[0][1]["connect_timeout"] == 3
    assert connect_calls[0][1]["options"] == "-c statement_timeout=2500"
    assert connect_calls[0][1]["autocommit"] is True

    res = pg.probe(write=True)
    assert res.ok is True and res.detail == "ok (write verified)"
    assert any(
        'CREATE TEMP TABLE IF NOT EXISTS "infra2_sdk_probe"' in q and "ON COMMIT DROP" in q
        for q in executed_sql
    )

    pg_with_opts = Postgres(
        url="postgresql://app:pgnonenvpw99@db.internal:5432/appdb?options=-c%20search_path%3Dtenant",
        connect_timeout=3.0,
        statement_timeout=2.5,
    )
    with pg_with_opts.connect():
        pass
    assert "-c search_path=tenant" in connect_calls[-1][1]["options"]
    assert "-c statement_timeout=2500" in connect_calls[-1][1]["options"]

    with pytest.raises(ValueError, match="SQL identifier"):
        pg.probe(probe_table="bad-table; DROP")

    exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, "get_tracer", lambda name: tp.get_tracer(name))
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("password authentication failed for password pgnonenvpw99")
        ),
    )
    fail_res = pg.probe()
    assert fail_res.ok is False and "pgnonenvpw99" not in fail_res.detail
    spans = exporter.get_finished_spans()
    assert spans[-1].status.status_code is StatusCode.ERROR
    tp.shutdown()


@pytest.mark.parametrize(
    "url",
    ["redis://h:0", "rediss://:pw@h:0/1", "redis://h:65536", "redis://h:99999/0", "redis://h:x"],
)
def test_a_redis_url_whose_port_is_not_between_1_and_65535_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="Redis URL port must be between 1 and 65535"):
        Redis(url=url)


@pytest.mark.parametrize("url", ["postgresql://u:p@h:0/db", "postgresql://u:p@h:65536/db"])
def test_a_postgres_url_whose_port_is_not_between_1_and_65535_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="PostgreSQL DSN port must be between 1 and 65535"):
        Postgres(url=url)


@pytest.mark.parametrize("port", ["0", "65536", "99999", "x", "-1"])
@pytest.mark.parametrize("field", ["endpoint_url", "public_endpoint_url"])
def test_an_http_url_whose_port_is_not_between_1_and_65535_is_refused(
    field: str, port: str
) -> None:
    urls = {"endpoint_url": "http://platform-s3:9000", field: f"http://platform-s3:{port}"}
    with pytest.raises(ValueError, match=f"S3 {field} port must be between 1 and 65535"):
        S3(bucket="b", access_key="a", secret_key="s", **urls)


@pytest.mark.parametrize(
    ("connect_timeout", "statement_timeout", "connect_arg", "stmt_ms"),
    [(0.2, 0.0004, 1, 1), (2.0, 1.5, 2, 1500), (2.1, 0.0011, 3, 2), (3.0, 2.5, 3, 2500)],
)
def test_the_connect_arguments_round_a_timeout_up_to_a_whole_number_of_at_least_one(
    monkeypatch: pytest.MonkeyPatch,
    connect_timeout: float,
    statement_timeout: float,
    connect_arg: int,
    stmt_ms: int,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_connect(dsn: str, **kwargs: Any) -> AbstractContextManager[object]:
        calls.append((dsn, kwargs))
        return nullcontext(object())

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    pg = Postgres(
        url="postgresql://u:p@h:5432/db",
        connect_timeout=connect_timeout,
        statement_timeout=statement_timeout,
    )
    with pg.connect():
        pass
    assert calls[0][1]["connect_timeout"] == connect_arg
    assert calls[0][1]["options"] == f"-c statement_timeout={stmt_ms}"


def test_the_pool_and_the_probe_round_a_timeout_up_to_a_whole_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg_pool

    pools: list[dict[str, Any]] = []

    class _Pool:
        def __init__(self, dsn: str, **kwargs: Any) -> None:
            pools.append(kwargs)
            self.closed = False

        def close(self) -> None:
            self.closed = True

    url = "postgresql://u:p@h:5432/db"
    Postgres.close_pools()
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _Pool)
    try:
        whole = Postgres(url=url, connect_timeout=2.0)
        fraction = Postgres(url=url, connect_timeout=2.5)
        # 2.0 and 2.5 s are two settings (2 and 3 s), so two pools.
        assert whole.pool() is not fraction.pool()
        assert [(p["timeout"], p["kwargs"]["connect_timeout"]) for p in pools] == [
            (2.0, 2),
            (3.0, 3),
        ]
    finally:
        Postgres.close_pools()

    connects: list[dict[str, Any]] = []

    class _Cursor(AbstractContextManager["_Cursor"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str) -> None:
            pass

        def fetchone(self) -> tuple[int]:
            return (1,)

    class _Conn(AbstractContextManager["_Conn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _Cursor:
            return _Cursor()

    def _connect(dsn: str, **kwargs: Any) -> _Conn:
        connects.append(kwargs)
        return _Conn()

    monkeypatch.setattr(psycopg, "connect", _connect)
    # No statement timeout: it is the connect timeout (3 s) in ms; 1.1 ms rounds up to 2 ms.
    assert Postgres(url=url, connect_timeout=2.1).probe().ok is True
    assert Postgres(url=url, connect_timeout=2.1, statement_timeout=0.0011).probe().ok is True
    assert [(c["connect_timeout"], c["options"]) for c in connects] == [
        (3, "-c statement_timeout=3000"),
        (3, "-c statement_timeout=2"),
    ]


_S3_ENV = {
    "S3_ENDPOINT": "http://platform-s3:9000",
    "S3_BUCKET": "b",
    "S3_ACCESS_KEY": "a",
    "S3_SECRET_KEY": "s",
}


@pytest.mark.parametrize(
    ("raw", "path_style"),
    [
        (None, True),  # unset: the default
        ("", True),  # blank is unset, as for every other variable
        ("  ", True),
        ("\n", True),
        ("1", True),
        ("yes", True),
        ("TRUE", True),
        (" true\n", True),
        ("0", False),
        ("no", False),
        ("False", False),
        (" FALSE ", False),
    ],
)
def test_s3_path_style_is_a_boolean_and_a_blank_one_is_the_default(
    raw: str | None, path_style: bool
) -> None:
    env = dict(_S3_ENV) if raw is None else {**_S3_ENV, "S3_USE_PATH_STYLE": raw}
    assert S3.from_env(env).use_path_style is path_style


@pytest.mark.parametrize("raw", ["maybe", "on", "off", "t", "2", "enabled", "\u200b"])
def test_s3_path_style_refuses_a_word_that_is_no_boolean(raw: str) -> None:
    with pytest.raises(ValueError, match="S3_USE_PATH_STYLE must be a boolean"):
        S3.from_env({**_S3_ENV, "S3_USE_PATH_STYLE": raw})


def test_redis_from_env_clients_and_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="REDIS_URL"):
        Redis.from_env({})
    with pytest.raises(ValueError, match="database index"):
        Redis(url="redis://127.0.0.1:6379/notanint")

    rds = Redis.from_env(
        {"REDIS_URL": "rediss://:redisnonenvpw88@cache.internal:6380/2"},
        connect_timeout=2.0,
        socket_timeout=4.0,
        tls_verify=False,
    )
    assert "redisnonenvpw88" not in repr(rds)

    sync_calls: list[tuple[str, dict[str, Any]]] = []
    store: dict[str, str] = {}

    class _FakeRedis:
        def ping(self) -> bool:
            return True

        def setex(self, key: str, ttl: int, val: str) -> None:
            assert ttl == 30
            store[key] = val

        def get(self, key: str) -> str | None:
            return store.get(key)

        def delete(self, key: str) -> None:
            store.pop(key, None)

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        redis.Redis,
        "from_url",
        staticmethod(lambda url, **kw: (sync_calls.append((url, kw)), _FakeRedis())[1]),
    )

    c1 = rds.client()
    c2 = rds.client()
    assert c1 is c2
    rds.client(decode_responses=True)
    assert sync_calls[1][1]["ssl_cert_reqs"] == "none"
    assert sync_calls[1][1]["socket_timeout"] == 4.0
    assert sync_calls[1][1]["socket_connect_timeout"] == 2.0

    import redis.asyncio as aioredis

    async_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        aioredis.Redis,
        "from_url",
        staticmethod(lambda url, **kw: (async_calls.append((url, kw)), _FakeRedis())[1]),
    )
    rds.async_client(decode_responses=True)
    assert async_calls[0][0] == rds.url
    assert async_calls[0][1]["socket_timeout"] == 4.0
    assert async_calls[0][1]["socket_connect_timeout"] == 2.0

    probe_calls_before = len(sync_calls)
    probe_ok = rds.probe(write=True, key_prefix="canary:probe:")
    probe_ok_2 = rds.probe()
    assert probe_ok.ok is True and probe_ok.detail == "ok (write verified)"
    assert probe_ok_2.ok is True
    assert len(sync_calls) == probe_calls_before + 1, "Redis.probe() reuses cached probe client"
    assert store == {}
    rds.close()
    assert rds.client() is not c1

    monkeypatch.setattr(
        redis.Redis,
        "from_url",
        staticmethod(
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("AUTH fail redisnonenvpw88"))
        ),
    )
    probe_fail = rds.probe()
    assert probe_fail.ok is False and "redisnonenvpw88" not in probe_fail.detail


def test_s3_from_env_close_reopen_operations_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="S3_ENDPOINT"):
        S3.from_env({})
    with pytest.raises(ValueError, match="S3 endpoint_url"):
        S3(endpoint_url="ftp://bad", bucket="b", access_key_id="ak", secret_access_key="sk")
    with pytest.raises(TypeError, match="S3 endpoint_url"):
        S3(endpoint_url=123, bucket="b", access_key_id="ak", secret_access_key="sk")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="S3_USE_PATH_STYLE"):
        S3.from_env({"S3_USE_PATH_STYLE": "maybe"})

    # Direct construction allows optional endpoint_url (None or "" stored as None).
    aws_default = S3(bucket="aws-b", access_key_id="ak", secret_access_key="sk")
    aws_blank = S3(endpoint_url="  ", bucket="aws-b", access_key_id="ak", secret_access_key="sk")
    assert aws_default.endpoint_url is None and aws_blank.endpoint_url is None
    aws_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        boto3,
        "client",
        lambda svc, **kw: (aws_calls.append({"svc": svc, **kw}), object())[1],
    )
    aws_default.client()
    assert aws_calls[0]["svc"] == "s3" and aws_calls[0].get("endpoint_url") is None

    s3 = S3.from_env(
        {
            "S3_ENDPOINT": "http://platform-s3:9000",
            "S3_PUBLIC_ENDPOINT": "https://files.zitian.party",
            "S3_BUCKET": "canary-bucket",
            "S3_ACCESS_KEY": "ak-1",
            "S3_SECRET_KEY": "sk-topsecret-777",
            "S3_REGION": "ap-southeast-1",
            "S3_USE_PATH_STYLE": "false",
        },
        connect_timeout=2.0,
        read_timeout=6.0,
    )
    assert "sk-topsecret-777" not in repr(s3)
    assert s3.use_path_style is False and s3.connect_timeout == 2.0 and s3.read_timeout == 6.0

    created: list[dict[str, Any]] = []
    objects: dict[str, bytes] = {}
    buckets: set[str] = set()

    class _Body:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def close(self) -> None:
            return None

    class _FakeBotoClient:
        def __init__(self, endpoint_url: str) -> None:
            self.endpoint_url = endpoint_url
            self.closed = False

        def head_bucket(self, *, Bucket: str) -> None:
            if Bucket not in buckets:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket"
                )

        def create_bucket(self, *, Bucket: str, **kw: Any) -> None:
            assert kw["CreateBucketConfiguration"] == {"LocationConstraint": "ap-southeast-1"}
            buckets.add(Bucket)

        def put_object(self, *, Bucket: str, Key: str, Body: bytes, **_kw: Any) -> dict[str, str]:
            objects[f"{Bucket}/{Key}"] = Body
            return {"ETag": '"etag-1"'}

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            full = f"{Bucket}/{Key}"
            if full not in objects:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject"
                )
            return {"Body": _Body(objects[full])}

        def delete_object(self, *, Bucket: str, Key: str) -> None:
            objects.pop(f"{Bucket}/{Key}", None)

        def generate_presigned_url(self, op: str, *, Params: dict[str, Any], ExpiresIn: int) -> str:
            assert op == "get_object" and ExpiresIn == 120
            return f"{self.endpoint_url}/{Params['Bucket']}/{Params['Key']}?sig=1"

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        boto3,
        "client",
        lambda svc, **kw: (
            assert_eq(svc, "s3"),
            created.append(kw),
            _FakeBotoClient(kw["endpoint_url"]),
        )[2],
    )

    with s3:
        s3.ensure_bucket()
        assert "canary-bucket" in buckets
        internal_cli = s3.client()
        assert (
            internal_cli.put_object(
                Bucket="canary-bucket", Key="reports/a.txt", Body=b"hello", ContentType="text/plain"
            )["ETag"].strip('"')
            == "etag-1"
        )
        assert (
            internal_cli.get_object(Bucket="canary-bucket", Key="reports/a.txt")["Body"].read()
            == b"hello"
        )
        with pytest.raises(botocore.exceptions.ClientError):
            internal_cli.get_object(Bucket="canary-bucket", Key="missing.txt")
        with pytest.raises(ValueError, match="bucket"):
            s3.ensure_bucket("   ")
        with pytest.raises(ValueError, match="key"):
            s3.presign_get("   ")
        assert s3.presign_get("reports/a.txt", expires_in=120, public=False).startswith(
            "http://platform-s3:9000/"
        )
        assert s3.presign_get("reports/a.txt", expires_in=120, public=True).startswith(
            "https://files.zitian.party/"
        )
        assert s3.client(public=True).endpoint_url == "https://files.zitian.party"
        probe_res = s3.probe(write=True, key_prefix="canary/s3/")
        assert probe_res.ok is True and probe_res.detail == "ok (write verified)"
        internal_cli.delete_object(Bucket="canary-bucket", Key="reports/a.txt")

    # Re-opening S3 after close() creates fresh clients cleanly instead of reusing closed ones.
    assert internal_cli.closed is True
    assert (
        s3.client().put_object(Bucket="canary-bucket", Key="reports/reopen.txt", Body=b"again")[
            "ETag"
        ]
        == '"etag-1"'
    )
    assert len(created) == 3
    custom_cli = s3.client(verify=False)
    assert custom_cli is not s3.client()
    assert created[-1]["verify"] is False
    custom_cli.close()
    s3.close()

    # Failed S3 probe scrubs secret access key and sets ERROR span status.
    exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, "get_tracer", lambda name: tp.get_tracer(name))
    monkeypatch.setattr(
        s3.client(),
        "head_bucket",
        lambda **_k: (_ for _ in ()).throw(RuntimeError("AccessDenied secret=sk-topsecret-777")),
    )
    bad_probe = s3.probe()
    assert bad_probe.ok is False and "sk-topsecret-777" not in bad_probe.detail
    assert exporter.get_finished_spans()[-1].status.status_code is StatusCode.ERROR
    tp.shutdown()
    s3.close()

    assert [c["endpoint_url"] for c in created[:2]] == [
        "http://platform-s3:9000",
        "https://files.zitian.party",
    ]
    assert created[0]["config"].s3["addressing_style"] == "virtual"
    assert created[0]["region_name"] == "ap-southeast-1"


def assert_eq(a: Any, b: Any) -> None:
    assert a == b


def test_to_dict_masks_each_secret_field_unless_revealed() -> None:
    from infra2_sdk.llm import LlmSettings

    contracts = {
        Postgres(url="postgresql://app:pg-secret-1@db:5432/app"): {"url"},
        Redis(url="redis://:rd-secret-2@cache:6379/0"): {"url"},
        S3(
            endpoint_url="http://s3:9000",
            bucket="b",
            access_key_id="ak-secret-3",
            secret_access_key="sk-secret-4",
        ): {"access_key_id", "secret_access_key"},
        LlmSettings(provider="openai", api_key="llm-secret-5", small_model="m"): {"api_key"},
    }
    for contract, secret_fields in contracts.items():
        shown = contract.to_dict()
        revealed = contract.to_dict(reveal_secrets=True)
        assert {k for k, v in shown.items() if v == "[REDACTED]"} == secret_fields
        assert "-secret-" not in contract.to_json()
        # The plain dumps hide the secret fields too; the context reveals them.
        assert {k for k, v in contract.model_dump().items() if v == "[REDACTED]"} == secret_fields
        dumped_json = json.loads(contract.model_dump_json())
        assert {k for k, v in dumped_json.items() if v == "[REDACTED]"} == secret_fields
        assert "-secret-" not in str(contract.model_dump(mode="json"))
        dumped = contract.model_dump(context={"reveal_secrets": True})
        assert all("-secret-" in dumped[name] for name in secret_fields)
        assert "-secret-" in contract.model_dump_json(context={"reveal_secrets": True})
        assert all("-secret-" in str(revealed[name]) for name in secret_fields)
        assert {k: v for k, v in shown.items() if k not in secret_fields} == {
            k: v for k, v in revealed.items() if k not in secret_fields
        }


def test_a_masked_dump_cannot_be_loaded_again_by_mistake() -> None:
    from infra2_sdk.llm import LlmSettings

    pg = Postgres(url="postgresql://app:pg-secret-1@db:5432/app")
    s3 = S3(
        endpoint_url="http://s3:9000",
        bucket="b",
        access_key_id="ak-secret-3",
        secret_access_key="sk-secret-4",
    )
    llm = LlmSettings(provider="openai", api_key="llm-secret-5", small_model="m")
    # The masked placeholder is no credential: the load fails and names the way out.
    for model in (s3, llm):
        with pytest.raises(ValueError, match=r"to_dict\(reveal_secrets=True\)"):
            type(model).model_validate(model.model_dump())
    with pytest.raises(ValueError):
        Postgres.model_validate(pg.model_dump(round_trip=True))
    # A revealed dump loads.
    revealed = s3.to_dict(reveal_secrets=True)
    assert S3.model_validate(revealed).to_dict(reveal_secrets=True) == revealed
    revealed = llm.to_dict(reveal_secrets=True)
    assert LlmSettings.model_validate(revealed).to_dict(reveal_secrets=True) == revealed
    # A field that shows in the repr may hold the text: it is no secret.
    assert ProbeResult(name="p", ok=False, detail="[REDACTED]").detail == "[REDACTED]"
    # Only the boolean True reveals.
    assert s3.model_dump(context={"reveal_secrets": 1})["secret_access_key"] == "[REDACTED]"


def test_a_probe_failure_hides_a_declared_value_in_its_detail_but_not_on_its_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://api.partner.example/v2"
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [{"field": "upstream", "env": "UPSTREAM_API_URL", "empty_ok": True}],
        }
    )
    assert_env(manifest, {"UPSTREAM_API_URL": url})
    exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, "get_tracer", lambda name: tp.get_tracer(name))
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError(f"cannot reach {url}")),
    )
    result = Postgres(url="postgresql://app:pw@db.internal:5432/appdb").probe()
    assert result.ok is False
    assert result.detail == "RuntimeError: cannot reach [REDACTED:UPSTREAM_API_URL]"
    span = exporter.get_finished_spans()[-1]
    assert span.attributes is not None
    assert span.attributes["error.detail"] == f"RuntimeError: cannot reach {url}"
    assert span.status.description == f"RuntimeError: cannot reach {url}"
    tp.shutdown()


def test_s3_from_env_names_missing_variables_without_leaking_secrets() -> None:
    with pytest.raises(ValueError) as exc_info:
        S3.from_env(
            {
                "S3_ENDPOINT": "http://s3:9000",
                "S3_SECRET_KEY": "do-not-leak-secret",
            }
        )
    msg = str(exc_info.value)
    assert "S3_BUCKET" in msg
    assert "S3_ACCESS_KEY" in msg
    assert "S3_ENDPOINT" not in msg
    assert "do-not-leak-secret" not in msg


def test_s3_allows_optional_none_endpoint_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        boto3,
        "client",
        lambda svc, **kw: (assert_eq(svc, "s3"), captured.append(kw), object())[2],
    )
    s3 = S3(bucket="aws-bucket", access_key_id="ak-aws", secret_access_key="sk-aws")
    assert s3.endpoint_url is None
    assert s3.client() is not None
    assert "endpoint_url" not in captured[0]
    s3.close()


def test_postgres_pool_connection_monkeypatch_fallback_close_and_pooled_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    import psycopg_pool

    with pytest.raises(ValueError, match="pool_min_size"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_min_size=-1)
    with pytest.raises(ValueError, match="pool_max_size"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_max_size=0)
    with pytest.raises(ValueError, match="pool_max_size"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_min_size=4, pool_max_size=2)
    with pytest.raises(ValueError, match="pool_min_size"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_min_size=True)
    with pytest.raises(ValueError, match="pool_timeout"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_timeout=0)
    with pytest.raises(ValueError, match="pool_timeout"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_timeout=True)

    events: list[str] = []
    statements: list[str] = []
    pool_inits: list[tuple[str, dict[str, Any]]] = []

    class _FakeTx:
        def __enter__(self) -> _FakeTx:
            events.append("tx_enter")
            return self

        def __exit__(self, *args: object) -> None:
            events.append("tx_exit")

    class _FakeCur:
        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            statements.append(sql)

        def fetchone(self) -> tuple[int]:
            return (1,)

    class _FakePooledConn:
        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self) -> _FakeCur:
            return _FakeCur()

    class _FakePool:
        def __init__(self, dsn: str, **kwargs: Any) -> None:
            pool_inits.append((dsn, kwargs))
            self.closed = False

        @contextmanager
        def connection(self, timeout: float | None = None):
            events.append(f"borrow:{timeout}")
            try:
                yield _FakePooledConn()
            finally:
                events.append("return")

        def close(self) -> None:
            self.closed = True
            events.append("close")

    Postgres.close_pools()
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _FakePool)

    with Postgres(
        url="postgresql://user:poolpw@db.internal:5432/appdb",
        connect_timeout=2.0,
        statement_timeout=1.5,
        pool_min_size=1,
        pool_max_size=4,
        pool_timeout=2.5,
    ) as pg:
        p1 = pg.pool()
        p2 = pg.pool()
        assert p1 is p2
        assert len(pool_inits) == 1
        assert pool_inits[0][1]["min_size"] == 1
        assert pool_inits[0][1]["max_size"] == 4
        assert pool_inits[0][1]["timeout"] == 2.5
        assert pool_inits[0][1]["kwargs"]["connect_timeout"] == 2
        assert "-c statement_timeout=1500" in pool_inits[0][1]["kwargs"]["options"]

        with pg.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 42")

        with pg.connection(timeout=1.0) as conn, conn.cursor() as cur:
            cur.execute("SELECT 99")

        res = pg.probe(pooled=True, name="database")
        assert res.ok is True and res.name == "database" and res.detail == "ok"
        assert any("SET LOCAL statement_timeout = '1500ms'" in sql for sql in statements)
        assert events == [
            "borrow:None",
            "tx_enter",
            "tx_exit",
            "return",
            "borrow:1.0",
            "tx_enter",
            "tx_exit",
            "return",
            "borrow:2.5",
            "tx_enter",
            "tx_exit",
            "return",
        ]
        # Closing the raw pool directly evicts the closed entry on the next .pool() call.
        p1.close()
        p3 = pg.pool()
        assert p3 is not p1 and p3.closed is False

    assert events[-1] == "close" and p1.closed is True and p3.closed is True

    # Direct bypass and monkeypatched psycopg.connect bypass avoid pool allocation.
    direct_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeDirectConn(AbstractContextManager["_FakeDirectConn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _FakeCur:
            return _FakeCur()

    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda dsn, **kw: (direct_calls.append((dsn, kw)), _FakeDirectConn())[1],
    )
    with pg.connection(direct=True) as conn:
        assert isinstance(conn, _FakeDirectConn)
    with pg.connection() as conn:
        assert isinstance(conn, _FakeDirectConn)
    assert len(direct_calls) == 2
    assert len(pool_inits) == 2

    # Unpooled Postgres.probe merges existing ?options=... instead of overwriting it.
    pg_opts = Postgres(
        url="postgresql://user:pw@db.internal:5432/appdb?options=-c%20search_path%3Danalytics",
        connect_timeout=2.0,
        statement_timeout=1.5,
    )
    probe_res = pg_opts.probe(pooled=False)
    assert probe_res.ok is True
    assert "-c search_path=analytics" in direct_calls[-1][1]["options"]
    assert "-c statement_timeout=1500" in direct_calls[-1][1]["options"]
    assert "options=" not in direct_calls[-1][0]
    Postgres.close_pools()


def test_storage_adapter_symmetry_redis_unpooled_loop_and_s3_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import gc

    import boto3
    import redis
    import redis.asyncio as redis_async

    closed_sync: list[str] = []
    closed_async: list[str] = []

    class _SyncClient:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def ping(self) -> bool:
            return True

        def close(self) -> None:
            closed_sync.append(self.tag)

    class _AsyncClient:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def aclose(self) -> None:
            closed_async.append(self.tag)

    counter = {"n": 0}
    monkeypatch.setattr(
        redis.Redis,
        "from_url",
        staticmethod(
            lambda *_a, **_k: (
                counter.__setitem__("n", counter["n"] + 1),
                _SyncClient(f"r{counter['n']}"),
            )[1]
        ),
    )
    monkeypatch.setattr(
        redis_async.Redis,
        "from_url",
        staticmethod(
            lambda *_a, **_k: (
                counter.__setitem__("n", counter["n"] + 1),
                _AsyncClient(f"a{counter['n']}"),
            )[1]
        ),
    )

    # 1. Redis.probe(pooled=False) closes single-use client immediately without waiting for close().
    rds = Redis(url="redis://127.0.0.1:6379/0")
    assert rds.probe(pooled=False).ok is True
    assert len(closed_sync) == 1

    # 2. Redis.async_client() isolates clients across separate running event loops & closes on GC.
    async def _get_in_loop() -> Any:
        return rds.async_client()

    a1 = asyncio.run(_get_in_loop())
    a2 = asyncio.run(_get_in_loop())
    assert a1 is not a2
    rds.close()
    assert {a1.tag, a2.tag} <= set(closed_async)

    # Throwaway Redis/S3 instances close cached clients automatically upon garbage collection.
    short_rds = Redis(url="redis://127.0.0.1:6379/1")
    _ = short_rds.probe(pooled=True)
    del short_rds
    gc.collect()
    assert len(closed_sync) >= 2

    # 3. S3.client() rebuilds when boto3.client is monkeypatched (symmetry with Postgres/Redis).
    s3_clients: list[str] = []
    s3 = S3(bucket="b", access_key_id="ak", secret_access_key="sk")
    monkeypatch.setattr(boto3, "client", lambda *_a, **_k: ("s3-v1", s3_clients.append("v1"))[0])
    assert s3.client() == "s3-v1"
    monkeypatch.setattr(boto3, "client", lambda *_a, **_k: ("s3-v2", s3_clients.append("v2"))[0])
    assert s3.client() == "s3-v2"
    assert s3_clients == ["v1", "v2"]
    s3.close()


def test_s3_put_and_get_bytes_sync_async_not_found_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import socket

    access_key = "ak-super-secret-value-520"
    secret_key = "sk-top-secret-value-520"
    objects: dict[tuple[str, str], tuple[bytes, str]] = {}
    closed_bodies = 0

    class _Body:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def close(self) -> None:
            nonlocal closed_bodies
            closed_bodies += 1

    class _FakeBotoClient:
        def __init__(self) -> None:
            self.fail_with: BaseException | None = None

        def put_object(
            self, *, Bucket: str, Key: str, Body: bytes, ContentType: str
        ) -> dict[str, str]:
            if self.fail_with is not None:
                raise self.fail_with
            objects[(Bucket, Key)] = (Body, ContentType)
            return {"ETag": '"etag-520"'}

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            if self.fail_with is not None:
                raise self.fail_with
            entry = objects.get((Bucket, Key))
            if entry is None:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject"
                )
            return {"Body": _Body(entry[0])}

        def generate_presigned_url(
            self, _op: str, *, Params: dict[str, Any], ExpiresIn: int
        ) -> str:
            del ExpiresIn
            return f"http://platform-s3:9000/{Params['Bucket']}/{Params['Key']}?sig=1"

        def close(self) -> None:
            return None

    fake = _FakeBotoClient()
    monkeypatch.setattr(boto3, "client", lambda *_a, **_k: fake)

    s3 = S3(
        endpoint_url="http://platform-s3:9000",
        bucket="bytes-bucket",
        access_key_id=access_key,
        secret_access_key=secret_key,
    )
    with s3:
        # Byte round-trips and trailing/leading space preservation are covered against the live
        # `s3` stand-in in `test_live_s3_standin_bytes_round_trip` (#592). Here we keep only
        # validation and offline/error-mapping checks that require no running stand-in.
        for bad_key in ("", "   ", "\t\n"):
            with pytest.raises(ValueError, match=r"empty|blank"):
                s3.put_bytes(bad_key, b"x")
            with pytest.raises(ValueError, match=r"empty|blank"):
                s3.get_bytes(bad_key)
            with pytest.raises(ValueError, match=r"empty|blank"):
                asyncio.run(s3.aput_bytes(bad_key, b"x"))
            with pytest.raises(ValueError, match=r"empty|blank"):
                asyncio.run(s3.aget_bytes(bad_key))
            with pytest.raises(ValueError, match=r"empty|blank"):
                s3.presign_get(bad_key)

        assert "doc/report " in s3.presign_get("doc/report ")
        assert " doc/report" in s3.presign_get(" doc/report")
        del closed_bodies
        assert objects == {}

        with pytest.raises(S3NotFoundError) as nf_sync:
            s3.get_bytes("missing/object")
        assert "missing/object" in str(nf_sync.value)
        assert access_key not in str(nf_sync.value)
        assert secret_key not in str(nf_sync.value)

        with pytest.raises(S3NotFoundError):
            asyncio.run(s3.aget_bytes("missing/async"))

        # Missing bucket (NoSuchBucket / 404 HTTPStatusCode) maps to S3UnavailableError
        # on both writes and reads (never S3NotFoundError).
        fake.fail_with = botocore.exceptions.ClientError(
            {
                "Error": {"Code": "NoSuchBucket", "Message": f"bad {access_key} {secret_key}"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "PutObject",
        )
        with pytest.raises(S3UnavailableError) as put_bucket_err:
            s3.put_bytes("reports/b.bin", b"data")
        assert access_key not in str(put_bucket_err.value)
        assert secret_key not in str(put_bucket_err.value)
        assert put_bucket_err.value.__cause__ is None
        assert put_bucket_err.value.__suppress_context__ is True

        with pytest.raises(S3UnavailableError) as get_bucket_err:
            s3.get_bytes("reports/b.bin")
        assert access_key not in str(get_bucket_err.value)
        assert secret_key not in str(get_bucket_err.value)
        assert get_bucket_err.value.__cause__ is None
        assert get_bucket_err.value.__suppress_context__ is True

        # NoSuchKey on put_bytes is still a write failure -> S3UnavailableError.
        fake.fail_with = botocore.exceptions.ClientError(
            {
                "Error": {"Code": "NoSuchKey", "Message": f"missing {secret_key}"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "PutObject",
        )
        with pytest.raises(S3UnavailableError) as put_key_err:
            s3.put_bytes("reports/b.bin", b"data")
        assert access_key not in str(put_key_err.value)
        assert secret_key not in str(put_key_err.value)

        # NoSuchKey on get_bytes maps to S3NotFoundError.
        fake.fail_with = botocore.exceptions.ClientError(
            {
                "Error": {"Code": "NoSuchKey", "Message": f"missing {secret_key}"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "GetObject",
        )
        with pytest.raises(S3NotFoundError) as get_key_err:
            s3.get_bytes(f"dir/{access_key}/{secret_key}")
        assert access_key not in str(get_key_err.value)
        assert secret_key not in str(get_key_err.value)
        assert get_key_err.value.__cause__ is None
        assert get_key_err.value.__suppress_context__ is True

        # NotFound (HTTP 404) echoes neither key nor secret if present in the key/message.
        fake.fail_with = botocore.exceptions.ClientError(
            {
                "Error": {"Code": "NotFound", "Message": f"gone {secret_key}"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "GetObject",
        )
        with pytest.raises(S3NotFoundError) as nf_leak:
            s3.get_bytes(f"dir/{access_key}/{secret_key}")
        assert access_key not in str(nf_leak.value)
        assert secret_key not in str(nf_leak.value)
        assert nf_leak.value.__cause__ is None
        assert nf_leak.value.__context__ is None or nf_leak.value.__suppress_context__ is True

        # Unrecognized 404 error codes fail safe to redacted S3UnavailableError.
        fake.fail_with = botocore.exceptions.ClientError(
            {
                "Error": {"Code": f"NotFound:{access_key}:{secret_key}", "Message": "gone"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "GetObject",
        )
        with pytest.raises(S3UnavailableError) as unknown_404_err:
            s3.get_bytes(f"dir/{access_key}/{secret_key}")
        assert access_key not in str(unknown_404_err.value)
        assert secret_key not in str(unknown_404_err.value)

        # Non-404 ClientError containing credentials raises redacted S3UnavailableError.
        fake.fail_with = botocore.exceptions.ClientError(
            {
                "Error": {
                    "Code": "InvalidAccessKeyId",
                    "Message": f"Rejected access_key={access_key} secret={secret_key}",
                },
                "ResponseMetadata": {"HTTPStatusCode": 403},
            },
            "GetObject",
        )
        with pytest.raises(S3UnavailableError) as unavail_err:
            s3.get_bytes("reports/a.bin")
        assert access_key not in str(unavail_err.value)
        assert secret_key not in str(unavail_err.value)
        assert unavail_err.value.__cause__ is None
        assert unavail_err.value.__suppress_context__ is True

        fake.fail_with = None

    # Counter-example: real unreachable closed local socket raises S3UnavailableError without keys.
    monkeypatch.undo()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    with S3(
        endpoint_url=f"http://127.0.0.1:{closed_port}",
        bucket="bytes-bucket",
        access_key_id=access_key,
        secret_access_key=secret_key,
        connect_timeout=0.5,
        read_timeout=0.5,
    ) as offline_s3:
        with pytest.raises(S3UnavailableError) as offline_put:
            offline_s3.put_bytes("reports/offline.bin", b"data")
        assert access_key not in str(offline_put.value)
        assert secret_key not in str(offline_put.value)

        with pytest.raises(S3UnavailableError) as offline_get:
            asyncio.run(offline_s3.aget_bytes("reports/offline.bin"))
        assert access_key not in str(offline_get.value)
        assert secret_key not in str(offline_get.value)


def test_postgres_async_engine_url_limits_pool_and_thread_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    import sqlalchemy.ext.asyncio
    import sqlalchemy.pool

    # Validation for new optional limits.
    with pytest.raises(ValueError, match="lock_timeout"):
        Postgres(url="postgresql://u:p@db:5432/app", lock_timeout=0)
    with pytest.raises(ValueError, match="idle_in_transaction_session_timeout"):
        Postgres(url="postgresql://u:p@db:5432/app", idle_in_transaction_session_timeout=-1)
    with pytest.raises(ValueError, match="pool_size"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_size=0)
    with pytest.raises(ValueError, match="pool_size"):
        Postgres(url="postgresql://u:p@db:5432/app", pool_size=True)

    # Sync _connect_target includes new timeouts only when explicitly configured.
    connect_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda dsn, **kw: (connect_calls.append((dsn, kw)), nullcontext(object()))[1],
    )
    pg_explicit = Postgres(
        url="postgresql://u:p@db:5432/app",
        statement_timeout=2.5,
        lock_timeout=1.2,
        idle_in_transaction_session_timeout=4.0,
        pool_size=6,
        pool_timeout=3.0,
    )
    with pg_explicit.connect():
        pass
    assert connect_calls[0][1]["options"] == (
        "-c statement_timeout=2500 -c lock_timeout=1200 -c idle_in_transaction_session_timeout=4000"
    )

    # Fake create_async_engine to verify driver conversion, options, pool vs NullPool, and dispose.
    created: list[tuple[Any, dict[str, Any], Any]] = []
    disposed_sync: list[str] = []
    disposed_async: list[str] = []

    class _FakeSyncEngine:
        def __init__(self, tag: str) -> None:
            self._tag = tag

        def dispose(self, *, close: bool = True) -> None:
            assert close is False
            disposed_sync.append(self._tag)

    class _FakeAsyncEngine:
        def __init__(self, tag: str) -> None:
            self._tag = tag
            self.sync_engine = _FakeSyncEngine(tag)

        async def dispose(self) -> None:
            disposed_async.append(self._tag)

    def _fake_create_engine(url: Any, **kw: Any) -> _FakeAsyncEngine:
        eng = _FakeAsyncEngine(f"eng-{len(created)}")
        created.append((url, kw, eng))
        return eng

    Postgres.close_pools()
    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _fake_create_engine)
    try:
        # Plain postgresql:// URL maps to postgresql+psycopg:// and applies App defaults.
        pg_a = Postgres(url="postgresql://app:pwsecret505@db.internal:5432/appdb")
        pg_b = Postgres(url="postgresql://app:pwsecret505@db.internal:5432/appdb")

        # async_engine() refuses calls outside a running event loop;
        # async_session_factory() resolves lazily on call.
        with pytest.raises(RuntimeError, match="requires a running event loop"):
            pg_a.async_engine()
        lazy_factory = pg_a.async_session_factory()
        assert callable(lazy_factory)

        async def _check_same_loop() -> tuple[Any, Any, Any]:
            e1 = pg_a.async_engine()
            e2 = pg_b.async_engine()
            session = lazy_factory()
            assert session.bind is e1
            assert session.sync_session.expire_on_commit is False
            return e1, e2, session

        e1, e2, _session = asyncio.run(_check_same_loop())
        assert e1 is e2, "Matching Postgres configs on the same loop must share one pooled engine"
        url0, kw0, _ = created[0]
        assert url0.drivername == "postgresql+psycopg"
        assert "poolclass" not in kw0
        assert kw0["pool_size"] == 15
        assert kw0["max_overflow"] == 0
        assert kw0["pool_timeout"] == 5.0
        assert kw0["pool_pre_ping"] is True
        assert kw0["isolation_level"] == "READ COMMITTED"
        assert kw0["hide_parameters"] is True
        assert kw0["connect_args"]["options"] == (
            "-c statement_timeout=30000 -c lock_timeout=15000 "
            "-c idle_in_transaction_session_timeout=60000"
        )

        # A separate event loop gets its own pooled engine (no cross-loop Queue error).
        e_other_loop = asyncio.run(_check_same_loop())[0]
        assert e_other_loop is not e1

        # Custom limits + URL options merge cleanly.
        pg_opts = Postgres(
            url="postgresql+asyncpg://u:p@db.internal:5432/appdb?sslmode=require&options=-c%20search_path%3Dtenant",
            statement_timeout=2.5,
            lock_timeout=1.2,
            idle_in_transaction_session_timeout=4.0,
            pool_size=6,
            pool_timeout=3.0,
        )

        async def _create_opts() -> Any:
            return pg_opts.async_engine()

        asyncio.run(_create_opts())
        url_opts, kw_opts, _ = created[-1]
        assert url_opts.drivername == "postgresql+psycopg"
        assert url_opts.query.get("sslmode") == "require"
        assert "options" not in url_opts.query
        assert kw_opts["pool_size"] == 6
        assert kw_opts["pool_timeout"] == 3.0
        assert kw_opts["connect_args"]["options"] == (
            "-c search_path=tenant -c statement_timeout=2500 "
            "-c lock_timeout=1200 -c idle_in_transaction_session_timeout=4000"
        )

        # Per-thread NullPool engines ignore pool_size/pool_timeout and isolate across threads.
        pg_pool_variant = Postgres(
            url="postgresql://app:pwsecret505@db.internal:5432/appdb",
            pool_size=4,
            pool_timeout=2.0,
        )
        t_main_1 = pg_a.thread_async_engine()
        t_main_2 = pg_b.thread_async_engine()
        t_main_3 = pg_pool_variant.thread_async_engine()
        assert t_main_1 is t_main_2 is t_main_3
        assert created[-1][1]["poolclass"] is sqlalchemy.pool.NullPool
        assert "pool_size" not in created[-1][1]

        other_thread_engines: list[Any] = []
        worker = threading.Thread(
            target=lambda: other_thread_engines.append(pg_a.thread_async_engine())
        )
        worker.start()
        worker.join()
        assert len(other_thread_engines) == 1
        assert other_thread_engines[0] is not t_main_1

        # Calling thread_async_engine() sweeps and disposes dead worker threads.
        dead_tag = other_thread_engines[0]._tag
        assert pg_a.thread_async_engine() is t_main_1
        assert dead_tag in disposed_sync

        # Closing synchronously while an engine's owning loop is live disposes asynchronously on it.
        loop_ready = threading.Event()
        stop_loop = threading.Event()
        bg_loop_holder: list[asyncio.AbstractEventLoop] = []
        bg_eng_holder: list[Any] = []

        def _bg_loop_runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            bg_loop_holder.append(loop)

            async def _hold() -> None:
                bg_eng_holder.append(pg_a.async_engine())
                loop_ready.set()
                while not stop_loop.is_set():
                    await asyncio.sleep(0.01)

            try:
                loop.run_until_complete(_hold())
            finally:
                loop.close()

        bg = threading.Thread(target=_bg_loop_runner)
        bg.start()
        assert loop_ready.wait(timeout=5.0)
        pg_a.close()
        stop_loop.set()
        bg.join(timeout=5.0)
        assert bg_eng_holder[0]._tag in disposed_async

        # Postgres.close() disposes matching engines; aclose_engines disposes the rest.
        pg_opts.close()
        assert any(tag in disposed_sync for tag in [c[2]._tag for c in created])

        async def _aclose() -> None:
            await Postgres.aclose_engines()

        asyncio.run(_aclose())
        assert len(disposed_async) + len(disposed_sync) >= len(created)

        # Invalid URL passed to make_url raises redacted ValueError.
        monkeypatch.setattr(
            sqlalchemy,
            "make_url",
            lambda _dsn: (_ for _ in ()).throw(ValueError("bad url pwsecret505")),
        )
        with pytest.raises(ValueError, match="invalid PostgreSQL URL") as bad_exc:
            asyncio.run(_check_same_loop())
        assert "pwsecret505" not in str(bad_exc.value)
    finally:
        Postgres.close_pools()


def test_unavailable_store_classifies_real_outages_and_rejects_counterexamples() -> None:
    import psycopg_pool
    import redis.exceptions
    import sqlalchemy.exc

    # --- Positive cases: PostgreSQL ---
    assert unavailable_store(psycopg.OperationalError("connection refused")) == "postgres"
    assert unavailable_store(psycopg.errors.ConnectionTimeout("timeout")) == "postgres"
    assert unavailable_store(psycopg.errors.ConnectionFailure("lost")) == "postgres"
    assert unavailable_store(psycopg.errors.ConnectionDoesNotExist("closed")) == "postgres"
    assert unavailable_store(psycopg.errors.AdminShutdown("shutdown")) == "postgres"
    assert unavailable_store(psycopg.errors.CrashShutdown("crash")) == "postgres"
    assert unavailable_store(psycopg.errors.CannotConnectNow("starting")) == "postgres"
    assert unavailable_store(psycopg.errors.TooManyConnections("full")) == "postgres"
    assert unavailable_store(psycopg_pool.PoolTimeout("pool timeout")) == "postgres"
    assert unavailable_store(sqlalchemy.exc.TimeoutError("queue full")) == "postgres"
    assert unavailable_store(sqlalchemy.exc.DisconnectionError("lost")) == "postgres"
    assert unavailable_store(sqlalchemy.exc.InvalidatePoolError("lost")) == "postgres"

    sa_conn_lost = sqlalchemy.exc.OperationalError(
        "SELECT 1", {}, psycopg.OperationalError("server closed the connection unexpectedly")
    )
    assert unavailable_store(sa_conn_lost) == "postgres"

    sa_invalidated = sqlalchemy.exc.DatabaseError(
        "SELECT 1", {}, psycopg.errors.InternalError("broken"), connection_invalidated=True
    )
    assert unavailable_store(sa_invalidated) == "postgres"

    sa_os_conn = sqlalchemy.exc.OperationalError("SELECT 1", {}, ConnectionResetError("reset"))
    assert unavailable_store(sa_os_conn) == "postgres"

    # --- Positive cases: Redis ---
    assert unavailable_store(redis.exceptions.ConnectionError("refused")) == "redis"
    assert unavailable_store(redis.exceptions.BusyLoadingError("loading")) == "redis"
    assert unavailable_store(redis.exceptions.MaxConnectionsError("max")) == "redis"
    assert unavailable_store(redis.exceptions.TimeoutError("timeout")) == "redis"

    # --- Positive cases: S3 ---
    assert unavailable_store(S3UnavailableError("down")) == "s3"
    assert (
        unavailable_store(botocore.exceptions.EndpointConnectionError(endpoint_url="http://s3"))
        == "s3"
    )
    assert (
        unavailable_store(botocore.exceptions.ConnectTimeoutError(endpoint_url="http://s3")) == "s3"
    )
    assert unavailable_store(botocore.exceptions.ProxyConnectionError(proxy_url="http://p")) == "s3"
    assert (
        unavailable_store(botocore.exceptions.ConnectionClosedError(endpoint_url="http://s3"))
        == "s3"
    )
    assert unavailable_store(botocore.exceptions.ReadTimeoutError(endpoint_url="http://s3")) == "s3"
    assert (
        unavailable_store(botocore.exceptions.IncompleteReadError(actual_bytes=1, expected_bytes=5))
        == "s3"
    )
    s3_500 = botocore.exceptions.ClientError(
        {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "GetObject",
    )
    s3_503 = botocore.exceptions.ClientError(
        {"Error": {"Code": "ServiceUnavailable"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
        "GetObject",
    )
    s3_no_status_503 = botocore.exceptions.ClientError(
        {"Error": {"Code": "SlowDown"}},
        "GetObject",
    )
    assert unavailable_store(s3_500) == "s3"
    assert unavailable_store(s3_503) == "s3"
    assert unavailable_store(s3_no_status_503) == "s3"

    non_s3_500 = botocore.exceptions.ClientError(
        {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "SendMessage",
    )
    assert unavailable_store(non_s3_500) is None
    empty_op_500 = botocore.exceptions.ClientError(
        {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "",
    )
    assert unavailable_store(empty_op_500) is None

    # --- Counter-examples: must NOT be 503 ---
    assert unavailable_store(psycopg.errors.UndefinedColumn("no column")) is None
    assert unavailable_store(psycopg.errors.UndefinedTable("no table")) is None
    assert unavailable_store(psycopg.errors.UniqueViolation("dup")) is None
    assert unavailable_store(psycopg.errors.QueryCanceled("statement timeout")) is None
    assert unavailable_store(psycopg.errors.DeadlockDetected("deadlock")) is None
    assert unavailable_store(psycopg.errors.ReadOnlySqlTransaction("read only")) is None
    assert unavailable_store(psycopg.errors.CancellationTimeout("cancel timeout")) is None
    assert unavailable_store(psycopg.errors.PipelineAborted("aborted")) is None

    assert (
        unavailable_store(
            sqlalchemy.exc.ProgrammingError("SELECT x", {}, psycopg.errors.UndefinedColumn("x"))
        )
        is None
    )
    assert (
        unavailable_store(
            sqlalchemy.exc.IntegrityError("INSERT", {}, psycopg.errors.UniqueViolation("dup"))
        )
        is None
    )
    assert (
        unavailable_store(
            sqlalchemy.exc.OperationalError("SELECT 1", {}, psycopg.errors.QueryCanceled("timeout"))
        )
        is None
    )
    assert (
        unavailable_store(
            sqlalchemy.exc.OperationalError("UPDATE", {}, psycopg.errors.DeadlockDetected("dl"))
        )
        is None
    )

    assert unavailable_store(redis.exceptions.AuthenticationError("bad pass")) is None
    assert unavailable_store(redis.exceptions.AuthorizationError("denied")) is None
    assert unavailable_store(redis.exceptions.ResponseError("WRONGTYPE")) is None

    assert unavailable_store(S3NotFoundError("missing")) is None
    s3_404 = botocore.exceptions.ClientError(
        {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
        "GetObject",
    )
    s3_403 = botocore.exceptions.ClientError(
        {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
        "GetObject",
    )
    assert unavailable_store(s3_404) is None
    assert unavailable_store(s3_403) is None
    assert (
        unavailable_store(botocore.exceptions.SSLError(endpoint_url="https://s3", error="cert"))
        is None
    )
    assert unavailable_store(botocore.exceptions.NoCredentialsError()) is None

    # Generic non-storage exceptions must return None.
    assert unavailable_store(ConnectionRefusedError("external api")) is None
    assert unavailable_store(TimeoutError("external api")) is None
    assert unavailable_store(FileNotFoundError("missing file")) is None
    assert unavailable_store(RuntimeError("bug")) is None


def test_s3_bare_http_404_raises_unavailable_while_nosuchkey_raises_not_found() -> None:
    """#592/#520: bare 404 from a non-S3 server raises S3UnavailableError, not S3NotFoundError."""
    import http.server
    import threading

    responses: dict[str, tuple[str, bytes]] = {
        "/bkt/empty-404": ("text/plain", b""),
        "/bkt/plain-404": ("text/plain", b"Not Found"),
        "/bkt/html-404": ("text/html", b"<html><body>404 Not Found</body></html>"),
        "/bkt/s3-missing": (
            "application/xml",
            b"<Error><Code>NoSuchKey</Code><Message>Missing key.</Message></Error>",
        ),
        "/bkt/s3-notfound": (
            "application/xml",
            b"<Error><Code>NotFound</Code><Message>Not Found</Message></Error>",
        ),
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            ctype, body = responses.get(self.path, ("text/plain", b"Not Found"))
            self.send_response(404)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with S3(
            endpoint_url=f"http://127.0.0.1:{port}",
            bucket="bkt",
            access_key_id="ak-bare-404",
            secret_access_key="sk-bare-404",
            connect_timeout=2.0,
            read_timeout=2.0,
        ) as s3:
            for key in ("empty-404", "plain-404", "html-404"):
                with pytest.raises(S3UnavailableError) as err:
                    s3.get_bytes(key)
                assert "ak-bare-404" not in str(err.value)
                assert "sk-bare-404" not in str(err.value)
            with pytest.raises(S3NotFoundError):
                s3.get_bytes("s3-missing")
            with pytest.raises(S3NotFoundError):
                s3.get_bytes("s3-notfound")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_postgres_closed_loops_dispose_engines_and_same_loop_reuses_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#578: short-lived loops dispose engines on close; one loop still reuses one pool."""
    import asyncio
    import gc
    import queue as std_queue
    import weakref

    import anyio
    import sqlalchemy.ext.asyncio

    created_tags: list[str] = []
    disposed_async: list[str] = []
    disposed_sync_false: list[str] = []
    finished_pgconns: list[str] = []

    class _FakePGConn:
        def __init__(self, tag: str) -> None:
            self._tag = tag

        def finish(self) -> None:
            finished_pgconns.append(self._tag)

    class _FakeRawAsyncConn:
        def __init__(self, tag: str) -> None:
            self.pgconn = _FakePGConn(tag)
            self._closed = False

        @property
        def closed(self) -> bool:
            return self._closed

    class _FakeDBAPIConn:
        def __init__(self, tag: str) -> None:
            self._connection = _FakeRawAsyncConn(tag)

    class _FakeRecord:
        def __init__(self, tag: str) -> None:
            self.dbapi_connection: Any = _FakeDBAPIConn(tag)

    class _FakePool:
        def __init__(self, tag: str) -> None:
            self._pool: std_queue.Queue[Any] = std_queue.Queue()
            self._pool.put(_FakeRecord(tag))

    class _FakeSyncEngine:
        def __init__(self, tag: str) -> None:
            self._tag = tag
            self.pool = _FakePool(tag)

        def dispose(self, *, close: bool = True) -> None:
            assert close is False
            disposed_sync_false.append(self._tag)

    class _FakeAsyncEngine:
        def __init__(self, tag: str) -> None:
            self._tag = tag
            self.sync_engine = _FakeSyncEngine(tag)

        async def dispose(self) -> None:
            disposed_async.append(self._tag)

    def _fake_create_engine(url: Any, **kw: Any) -> _FakeAsyncEngine:
        del url, kw
        tag = f"eng-{len(created_tags)}"
        created_tags.append(tag)
        return _FakeAsyncEngine(tag)

    Postgres.close_pools()
    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _fake_create_engine)
    pg = Postgres(url="postgresql://app:pw@db.internal:5432/appdb")
    try:
        # 1. 150 sequential asyncio.run loops with anyio.to_thread.run_sync in each.
        held_loops: list[asyncio.AbstractEventLoop] = []

        async def _job_with_thread() -> str:
            loop = asyncio.get_running_loop()
            held_loops.append(loop)
            await anyio.to_thread.run_sync(lambda: "work")
            return pg.async_engine()._tag

        for _ in range(150):
            asyncio.run(_job_with_thread())

        assert len(created_tags) == 150
        assert len(disposed_async) == 150
        assert set(disposed_async) == set(created_tags)

        # 2. 20 jobs with 10 concurrent engine accesses each (one pool per job, disposed on close).
        created_tags.clear()
        disposed_async.clear()

        async def _ten_concurrent_sessions() -> set[str]:
            async def _one() -> str:
                return pg.async_engine()._tag

            tags = await asyncio.gather(*(_one() for _ in range(10)))
            return set(tags)

        for _ in range(20):
            tags_in_job = asyncio.run(_ten_concurrent_sessions())
            # Counter-example (#505): within one loop, all 10 concurrent calls reuse one pool.
            assert len(tags_in_job) == 1

        assert len(created_tags) == 20
        assert len(disposed_async) == 20

        # 3. Repeated loop.close() calls are safe and never double-dispose.
        manual_loop = asyncio.new_event_loop()
        disposed_async.clear()
        tag = manual_loop.run_until_complete(_ten_concurrent_sessions())
        manual_loop.close()
        manual_loop.close()
        assert len(tag) == 1
        assert len(disposed_async) == 1

        # 4. No strong reference cycle: an abandoned hooked loop is collected by GC.
        abandoned_loop = asyncio.new_event_loop()
        abandoned_ref = weakref.ref(abandoned_loop)
        abandoned_loop.run_until_complete(_ten_concurrent_sessions())
        del abandoned_loop
        gc.collect()
        assert abandoned_ref() is None

        # 5. Sweeping an already-closed unhookable loop force-closes checked-in psycopg pgconn.
        class _UnhookableClosedLoop:
            __slots__ = ("_closed", "__weakref__")

            def __init__(self) -> None:
                self._closed = False

            def is_closed(self) -> bool:
                return self._closed

            def close(self) -> None:
                self._closed = True

        fake_loop = _UnhookableClosedLoop()
        real_get_running_loop = asyncio.get_running_loop
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: fake_loop)
        unhookable_tag = pg.async_engine()._tag
        fake_loop.close()
        monkeypatch.setattr(asyncio, "get_running_loop", real_get_running_loop)

        async def _trigger_sweep() -> str:
            return pg.async_engine()._tag

        asyncio.run(_trigger_sweep())
        assert unhookable_tag in finished_pgconns
        assert unhookable_tag in disposed_sync_false
    finally:
        Postgres.close_pools()


def test_postgres_url_options_preserve_timeouts_and_keep_unset_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#579: DATABASE_URL timeout options are preserved on async_engine, pool, and Auth paths."""
    import asyncio

    import sqlalchemy.ext.asyncio

    captured_async: list[dict[str, Any]] = []

    def _fake_create_engine(url: Any, **kw: Any) -> Any:
        captured_async.append({"url": url, **kw})

        class _Eng:
            sync_engine = None

            async def dispose(self) -> None:
                return None

        return _Eng()

    connect_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda dsn, **kw: (connect_calls.append((dsn, kw)), nullcontext(object()))[1],
    )
    monkeypatch.setattr(sqlalchemy.ext.asyncio, "create_async_engine", _fake_create_engine)

    Postgres.close_pools()
    try:
        # All three set with `-c key=val`, `%20` and `+`, and mixed case.
        url_all = (
            "postgresql://u:p@db.internal:5432/appdb"
            "?options=-c%20STATEMENT_TIMEOUT%3D120000+-c%20lock_timeout%3D5000"
            "%20-c%20idle_in_transaction_session_timeout%3D0"
        )
        pg_all = Postgres(url=url_all)

        async def _mk(p: Postgres) -> Any:
            return p.async_engine()

        asyncio.run(_mk(pg_all))
        opts_all = captured_async[-1]["connect_args"]["options"]
        assert "STATEMENT_TIMEOUT=120000" in opts_all
        assert "lock_timeout=5000" in opts_all
        assert "idle_in_transaction_session_timeout=0" in opts_all
        assert "-c statement_timeout=30000" not in opts_all
        assert "-c lock_timeout=15000" not in opts_all
        assert "-c idle_in_transaction_session_timeout=60000" not in opts_all

        # Partial override via `-ckey=val` and `--key-name=val` keeps default for unset keys.
        url_partial = (
            "postgresql://u:p@db.internal:5432/appdb"
            "?options=-cstatement_timeout%3D90000%20--idle-in-transaction-session-timeout%3D12000"
        )
        pg_partial = Postgres(url=url_partial)
        asyncio.run(_mk(pg_partial))
        opts_partial = captured_async[-1]["connect_args"]["options"]
        assert "-cstatement_timeout=90000" in opts_partial
        assert "--idle-in-transaction-session-timeout=12000" in opts_partial
        assert "-c statement_timeout=30000" not in opts_partial
        assert "-c idle_in_transaction_session_timeout=60000" not in opts_partial
        assert "-c lock_timeout=15000" in opts_partial

        # Sync pool/connect target agrees with URL options when constructor args are unset.
        with pg_all.connect():
            pass
        assert "options" not in connect_calls[-1][1]
        assert "STATEMENT_TIMEOUT%3D120000" in connect_calls[-1][0]

        # Explicit constructor timeout still appends over URL option (matches connect/pool).
        pg_explicit = Postgres(url=url_all, statement_timeout=2.5)
        asyncio.run(_mk(pg_explicit))
        opts_explicit = captured_async[-1]["connect_args"]["options"]
        assert opts_explicit.endswith("-c statement_timeout=2500")
        assert "-c lock_timeout=15000" not in opts_explicit
        assert "-c idle_in_transaction_session_timeout=60000" not in opts_explicit
    finally:
        Postgres.close_pools()


def test_live_s3_standin_bytes_round_trip() -> None:
    """#592: live S3 stand-in round-trip for sync/async bytes, trailing spaces, and NotFound."""
    import asyncio
    import contextlib
    import os
    import uuid

    endpoint = os.environ.get("S3_TEST_ENDPOINT", "").strip()
    if not endpoint:
        pytest.skip("S3_TEST_ENDPOINT is not set")

    bucket = f"sdk-live-{uuid.uuid4().hex[:12]}"
    created_keys = ("sync/hello.bin", "async/hello.bin", "doc/report", "doc/report ")
    with S3(
        endpoint_url=endpoint,
        bucket=bucket,
        access_key_id=os.environ.get("S3_TEST_ACCESS_KEY", "testkit-s3"),
        secret_access_key=os.environ.get("S3_TEST_SECRET_KEY", "testkit-s3-secret"),
        connect_timeout=5.0,
        read_timeout=10.0,
    ) as s3:
        s3.ensure_bucket()
        try:
            s3.put_bytes("sync/hello.bin", b"sync-bytes", content_type="application/octet-stream")
            assert s3.get_bytes("sync/hello.bin") == b"sync-bytes"

            async def _async_round_trip() -> bytes:
                await s3.aput_bytes(
                    "async/hello.bin", b"async-bytes", content_type="application/octet-stream"
                )
                return await s3.aget_bytes("async/hello.bin")

            assert asyncio.run(_async_round_trip()) == b"async-bytes"

            # Keys differing only by a trailing space must stay distinct.
            s3.put_bytes("doc/report", b"no-trailing-space")
            s3.put_bytes("doc/report ", b"with-trailing-space")
            assert s3.get_bytes("doc/report") == b"no-trailing-space"
            assert s3.get_bytes("doc/report ") == b"with-trailing-space"

            with pytest.raises(S3NotFoundError):
                s3.get_bytes("missing/does-not-exist")
            with pytest.raises(S3NotFoundError):
                asyncio.run(s3.aget_bytes("missing/does-not-exist"))
        finally:
            client = s3.client()
            for key in created_keys:
                with contextlib.suppress(Exception):
                    client.delete_object(Bucket=bucket, Key=key)
            with contextlib.suppress(Exception):
                client.delete_bucket(Bucket=bucket)


def test_postgres_client_network_defaults_overrides_dsn_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#648: native libpq dead-peer timeout defaults, overrides, DSN precedence, and cache keys."""
    import asyncio
    import math

    import psycopg_pool
    import sqlalchemy.ext.asyncio

    # --- Validation ---
    for bad_tcp_timeout in (True, False, -0.1, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError, match="tcp_user_timeout"):
            Postgres(url="postgresql://u:p@db:5432/app", tcp_user_timeout=bad_tcp_timeout)  # type: ignore[arg-type]

    for bad_keepalives in (0, 1, 2, "true", "false", "1"):
        with pytest.raises(ValueError, match="keepalives"):
            Postgres(url="postgresql://u:p@db:5432/app", keepalives=bad_keepalives)  # type: ignore[arg-type]

    for field in ("keepalives_idle", "keepalives_interval", "keepalives_count"):
        for bad_int in (True, False, 1.5, 0, -1, "5"):
            with pytest.raises(ValueError, match=field):
                Postgres(url="postgresql://u:p@db:5432/app", **{field: bad_int})  # type: ignore[arg-type]

    expected_defaults = {
        "tcp_user_timeout": 10000,
        "keepalives": 1,
        "keepalives_idle": 5,
        "keepalives_interval": 2,
        "keepalives_count": 3,
    }

    connect_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeCursor(AbstractContextManager["_FakeCursor"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, _sql: str) -> None:
            pass

        def fetchone(self) -> tuple[int]:
            return (1,)

    class _FakeConn(AbstractContextManager["_FakeConn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda dsn, **kw: (connect_calls.append((dsn, kw)), _FakeConn())[1],
    )

    pools: list[dict[str, Any]] = []

    class _FakePool:
        def __init__(self, dsn: str, **kw: Any) -> None:
            del dsn
            pools.append(kw)
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _FakePool)

    async_calls: list[tuple[Any, dict[str, Any]]] = []

    class _FakeAsyncEngine:
        sync_engine = None

        async def dispose(self) -> None:
            return None

    monkeypatch.setattr(
        sqlalchemy.ext.asyncio,
        "create_async_engine",
        lambda url, **kw: (async_calls.append((url, kw)), _FakeAsyncEngine())[1],
    )

    def _net_subset(mapping: dict[str, Any]) -> dict[str, Any]:
        return {
            k: mapping[k]
            for k in (
                "tcp_user_timeout",
                "keepalives",
                "keepalives_idle",
                "keepalives_interval",
                "keepalives_count",
            )
            if k in mapping
        }

    Postgres.close_pools()
    try:
        url = "postgresql://u:p@db.internal:5432/appdb"
        pg_default = Postgres(url=url)
        with pg_default.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == expected_defaults

        # Caller kwargs override defaults on connect().
        with pg_default.connect(tcp_user_timeout=321, keepalives=0):
            pass
        assert connect_calls[-1][1]["tcp_user_timeout"] == 321
        assert connect_calls[-1][1]["keepalives"] == 0

        # Non-pooled probe() passes defaults.
        assert pg_default.probe(pooled=False).ok is True
        assert _net_subset(connect_calls[-1][1]) == expected_defaults

        # Explicit Postgres.from_env() forwarding and rounding (0 disables; 0.0004 -> 1 ms).
        pg_env = Postgres.from_env(
            {"DATABASE_URL": url},
            tcp_user_timeout=0.0004,
            keepalives=True,
            keepalives_idle=7,
            keepalives_interval=3,
            keepalives_count=4,
        )
        with pg_env.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == {
            "tcp_user_timeout": 1,
            "keepalives": 1,
            "keepalives_idle": 7,
            "keepalives_interval": 3,
            "keepalives_count": 4,
        }

        pg_disabled = Postgres(url=url, tcp_user_timeout=0, keepalives=False)
        with pg_disabled.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == {"tcp_user_timeout": 0, "keepalives": 0}

        pg_disabled_with_idle = Postgres(url=url, keepalives=False, keepalives_idle=9)
        with pg_disabled_with_idle.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == {
            "tcp_user_timeout": 10000,
            "keepalives": 0,
            "keepalives_idle": 9,
        }

        # DATABASE_URL query params are preserved when Postgres fields are None.
        pg_dsn_off = Postgres(url=f"{url}?tcp_user_timeout=4000&keepalives=0")
        with pg_dsn_off.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == {}

        pg_dsn_partial = Postgres(url=f"{url}?keepalives_idle=12")
        with pg_dsn_partial.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == {
            "tcp_user_timeout": 10000,
            "keepalives": 1,
            "keepalives_interval": 2,
            "keepalives_count": 3,
        }

        # Explicit Postgres field overrides win over DATABASE_URL query params.
        pg_dsn_override = Postgres(
            url=f"{url}?tcp_user_timeout=4000&keepalives=0",
            tcp_user_timeout=0.5,
            keepalives=True,
        )
        with pg_dsn_override.connect():
            pass
        assert _net_subset(connect_calls[-1][1]) == {
            "tcp_user_timeout": 500,
            "keepalives": 1,
            "keepalives_idle": 5,
            "keepalives_interval": 2,
            "keepalives_count": 3,
        }

        # Cache keys separate different network configs; equivalent effective default shares pool.
        pg_explicit_default = Postgres(url=url, tcp_user_timeout=10.0)
        assert pg_default.pool() is pg_explicit_default.pool()
        assert pg_default.pool() is not pg_disabled.pool()
        assert pg_default.pool() is not pg_env.pool()
        assert _net_subset(pools[0]["kwargs"]) == expected_defaults
        assert _net_subset(pools[1]["kwargs"]) == {"tcp_user_timeout": 0, "keepalives": 0}

        async def _check_async_keys() -> None:
            e_def = pg_default.async_engine()
            e_eq = pg_explicit_default.async_engine()
            e_dis = pg_disabled.async_engine()
            e_dsn = pg_dsn_off.async_engine()
            assert e_def is e_eq
            assert e_def is not e_dis
            assert e_def is not e_dsn
            assert _net_subset(async_calls[0][1]["connect_args"]) == expected_defaults
            assert _net_subset(async_calls[1][1]["connect_args"]) == {
                "tcp_user_timeout": 0,
                "keepalives": 0,
            }
            assert _net_subset(async_calls[2][1]["connect_args"]) == {}
            assert async_calls[2][0].query["tcp_user_timeout"] == "4000"
            assert async_calls[2][0].query["keepalives"] == "0"

        asyncio.run(_check_async_keys())

        t_def = pg_default.thread_async_engine()
        t_eq = pg_explicit_default.thread_async_engine()
        t_dis = pg_disabled.thread_async_engine()
        assert t_def is t_eq
        assert t_def is not t_dis
    finally:
        Postgres.close_pools()


def test_postgres_dropped_packets_abort_within_client_bound() -> None:
    """#648: live kernel veth drop aborts established sync and async connections within bound."""
    import os
    import pathlib
    import subprocess
    import sys

    try:
        probe = subprocess.run(
            ["unshare", "-Urn", "ip", "link", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"unshare -Urn unavailable: {exc}")
    if probe.returncode != 0:
        pytest.skip(f"unshare -Urn unavailable: {probe.stderr.strip() or probe.returncode}")

    child_script = r"""
import asyncio, json, socket, struct, subprocess, sys, threading, time
from sqlalchemy import text
from infra2_sdk.storage import Postgres, unavailable_store

srv_code = r'''
import socket, struct, subprocess, threading, time

def recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)

def msg(tag, payload):
    return tag + struct.pack("!I", len(payload) + 4) + payload

def row_desc(cols):
    body = struct.pack("!H", len(cols))
    for name, oid, size in cols:
        body += name.encode() + b"\x00" + struct.pack("!Ihihih", 0, 0, oid, size, -1, 0)
    return msg(b"T", body)

def data_row(vals):
    body = struct.pack("!H", len(vals))
    for v in vals:
        vb = v.encode()
        body += struct.pack("!I", len(vb)) + vb
    return msg(b"D", body)

def handle(conn):
    try:
        while True:
            hdr = recv_exact(conn, 8)
            if not hdr:
                return
            length, code = struct.unpack("!II", hdr)
            if length > 8:
                recv_exact(conn, length - 8)
            if code == 80877103:
                conn.sendall(b"N")
                continue
            break
        conn.sendall(b"R\x00\x00\x00\x08\x00\x00\x00\x00")
        conn.sendall(msg(b"S", b"server_version\x0016.0\x00"))
        conn.sendall(msg(b"S", b"client_encoding\x00UTF8\x00"))
        conn.sendall(msg(b"S", b"standard_conforming_strings\x00on\x00"))
        conn.sendall(b"Z\x00\x00\x00\x05I")
        tx = b"I"
        last_p = ""
        while True:
            tag = recv_exact(conn, 1)
            if not tag:
                return
            len_b = recv_exact(conn, 4)
            if not len_b:
                return
            mlen = struct.unpack("!I", len_b)[0]
            payload = recv_exact(conn, mlen - 4) if mlen > 4 else b""
            if tag == b"Q":
                q = payload.rstrip(b"\x00").decode(errors="replace").strip().upper()
                if q == "":
                    conn.sendall(msg(b"I", b"") + b"Z\x00\x00\x00\x05" + tx)
                elif q.startswith("BEGIN"):
                    tx = b"T"
                    conn.sendall(msg(b"C", b"BEGIN\x00") + b"Z\x00\x00\x00\x05" + tx)
                elif q.startswith("COMMIT"):
                    tx = b"I"
                    conn.sendall(msg(b"C", b"COMMIT\x00") + b"Z\x00\x00\x00\x05" + tx)
                elif q.startswith("ROLLBACK TO"):
                    conn.sendall(msg(b"C", b"ROLLBACK\x00") + b"Z\x00\x00\x00\x05" + tx)
                elif q.startswith("ROLLBACK"):
                    tx = b"I"
                    conn.sendall(msg(b"C", b"ROLLBACK\x00") + b"Z\x00\x00\x00\x05" + tx)
                elif q.startswith("SAVEPOINT"):
                    conn.sendall(msg(b"C", b"SAVEPOINT\x00") + b"Z\x00\x00\x00\x05" + tx)
                elif q.startswith("RELEASE"):
                    conn.sendall(msg(b"C", b"RELEASE\x00") + b"Z\x00\x00\x00\x05" + tx)
                elif "PG_CATALOG.VERSION" in q:
                    conn.sendall(
                        row_desc([("version", 25, -1)])
                        + data_row(["PostgreSQL 16.0"])
                        + msg(b"C", b"SELECT 1\x00")
                        + b"Z\x00\x00\x00\x05"
                        + tx
                    )
                elif "CURRENT_SCHEMA" in q:
                    conn.sendall(
                        row_desc([("current_schema", 25, -1)])
                        + data_row(["public"])
                        + msg(b"C", b"SELECT 1\x00")
                        + b"Z\x00\x00\x00\x05"
                        + tx
                    )
                elif "ISOLATION LEVEL" in q:
                    conn.sendall(
                        row_desc([("transaction_isolation", 25, -1)])
                        + data_row(["read committed"])
                        + msg(b"C", b"SHOW\x00")
                        + b"Z\x00\x00\x00\x05"
                        + tx
                    )
                elif "SHOW " in q:
                    conn.sendall(
                        row_desc([("val", 25, -1)])
                        + data_row(["on"])
                        + msg(b"C", b"SHOW\x00")
                        + b"Z\x00\x00\x00\x05"
                        + tx
                    )
                else:
                    conn.sendall(
                        row_desc([("?column?", 23, 4)])
                        + data_row(["1"])
                        + msg(b"C", b"SELECT 1\x00")
                        + b"Z\x00\x00\x00\x05"
                        + tx
                    )
            elif tag == b"P":
                parts = payload.split(b"\x00", 2)
                last_p = (parts[1] if len(parts) > 1 else b"").decode(errors="replace").upper()
                conn.sendall(msg(b"1", b""))
            elif tag == b"B":
                conn.sendall(msg(b"2", b""))
            elif tag == b"D":
                if payload[:1] == b"S":
                    conn.sendall(msg(b"t", struct.pack("!H", 0)))
                elif "PG_TYPE" in last_p:
                    conn.sendall(
                        row_desc(
                            [
                                ("name", 25, -1),
                                ("oid", 23, 4),
                                ("array_oid", 23, 4),
                                ("regtype", 25, -1),
                                ("delimiter", 25, -1),
                            ]
                        )
                    )
                else:
                    conn.sendall(row_desc([("?column?", 23, 4)]))
            elif tag == b"E":
                if "PG_TYPE" in last_p:
                    conn.sendall(msg(b"C", b"SELECT 0\x00"))
                else:
                    conn.sendall(data_row(["1"]) + msg(b"C", b"SELECT 1\x00"))
            elif tag == b"S":
                conn.sendall(b"Z\x00\x00\x00\x05" + tx)
            elif tag == b"X":
                return
    except Exception:
        return

while True:
    out = subprocess.run(
        ["ip", "-o", "addr", "show", "dev", "veth1"],
        capture_output=True,
        text=True,
    )
    if "10.200.0.2" in out.stdout:
        break
    time.sleep(0.02)

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("10.200.0.2", 0))
port = srv.getsockname()[1]
srv.listen(16)
print(f"READY {port}", flush=True)
conns = []
while True:
    c, _ = srv.accept()
    conns.append(c)
    threading.Thread(target=handle, args=(c,), daemon=True).start()
'''

srv_proc = subprocess.Popen(
    ["unshare", "-n", sys.executable, "-c", srv_code],
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
)
def _ns_ip(*args):
    subprocess.run(["nsenter", "-t", str(srv_proc.pid), "-n", "ip", *args], check=True)
try:
    subprocess.run(
        ["ip", "link", "add", "veth0", "type", "veth", "peer", "name", "veth1"],
        check=True,
    )
    subprocess.run(["ip", "link", "set", "veth1", "netns", str(srv_proc.pid)], check=True)
    subprocess.run(["ip", "addr", "add", "10.200.0.1/30", "dev", "veth0"], check=True)
    subprocess.run(["ip", "link", "set", "veth0", "up"], check=True)
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    _ns_ip("addr", "add", "10.200.0.2/30", "dev", "veth1")
    _ns_ip("link", "set", "veth1", "up")
    _ns_ip("link", "set", "lo", "up")
    ready = srv_proc.stdout.readline().strip()
    assert ready.startswith("READY "), f"server failed: {ready!r} err={srv_proc.stderr.read()}"
    port = int(ready.split()[1])

    results = {}
    pg = Postgres(
        url=f"postgresql://u:p@10.200.0.2:{port}/db?sslmode=disable",
        tcp_user_timeout=0.8,
        keepalives_idle=1,
        keepalives_interval=1,
        keepalives_count=1,
    )
    try:
        with pg.pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone() == (1,)
            _ns_ip("link", "set", "veth1", "down")
            t0 = time.monotonic()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                raise AssertionError("sync SELECT 1 unexpectedly succeeded after veth1 down")
            except Exception as exc:
                results["sync"] = {
                    "elapsed": time.monotonic() - t0,
                    "store": unavailable_store(exc),
                    "type": type(exc).__name__,
                }
    finally:
        pg.close()

    async def _run_async():
        _ns_ip("link", "set", "veth1", "up")
        try:
            async with pg.async_session() as session:
                res = await session.execute(text("SELECT 1"))
                assert res.scalar() == 1
                _ns_ip("link", "set", "veth1", "down")
                t0 = time.monotonic()
                try:
                    await session.execute(text("SELECT 1"))
                    raise AssertionError("async SELECT 1 unexpectedly succeeded after veth1 down")
                except Exception as exc:
                    results["async"] = {
                        "elapsed": time.monotonic() - t0,
                        "store": unavailable_store(exc),
                        "type": type(exc).__name__,
                    }
        finally:
            await Postgres.aclose_engines()

    asyncio.run(_run_async())
    print(json.dumps(results), flush=True)
finally:
    srv_proc.terminate()
    try:
        srv_proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        srv_proc.kill()
        srv_proc.wait(timeout=3)
"""
    import json

    src_dir = str(pathlib.Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{src_dir}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir
    run = subprocess.run(
        ["unshare", "-Urn", sys.executable, "-c", child_script],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert run.returncode == 0, f"stdout={run.stdout}\nstderr={run.stderr}"
    payload = json.loads(run.stdout.strip().splitlines()[-1])
    for mode in ("sync", "async"):
        assert payload[mode]["store"] == "postgres", payload
        assert payload[mode]["elapsed"] < 3.5, payload


async def test_live_postgres_session_round_trip() -> None:
    """Exercise Postgres async_session commit, rollback, and sync connection on a live DB."""
    import os
    import secrets

    from sqlalchemy import text

    url = os.environ.get("POSTGRES_TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("POSTGRES_TEST_DATABASE_URL is not set")

    table = f"sdk_live_session_{secrets.token_hex(4)}"
    pg = Postgres(url=url)
    try:
        async with pg.async_session() as session, session.begin():
            await session.execute(
                text(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, note TEXT NOT NULL)')
            )
            await session.execute(
                text(f'INSERT INTO "{table}" (id, note) VALUES (:id, :note)'),
                {"id": 1, "note": "committed"},
            )

        async with pg.async_session() as session:
            row = (
                await session.execute(
                    text(f'SELECT id, note FROM "{table}" WHERE id = :id'),
                    {"id": 1},
                )
            ).one()
            assert row == (1, "committed")

        with pytest.raises(RuntimeError, match="rollback check"):
            async with pg.async_session() as session, session.begin():
                await session.execute(
                    text(f'INSERT INTO "{table}" (id, note) VALUES (:id, :note)'),
                    {"id": 2, "note": "rolled-back"},
                )
                raise RuntimeError("rollback check")

        async with pg.async_session() as session:
            count = (await session.execute(text(f'SELECT COUNT(*) FROM "{table}"'))).scalar_one()
            assert count == 1

        with pg.connection() as conn, conn.cursor() as cur:
            cur.execute(f'SELECT id, note FROM "{table}" ORDER BY id')
            assert cur.fetchall() == [(1, "committed")]
    finally:
        try:
            async with pg.async_session() as session, session.begin():
                await session.execute(text(f'DROP TABLE IF EXISTS "{table}"'))
        finally:
            await Postgres.aclose_engines()
            pg.close()
