"""Symmetrical PostgreSQL, Redis, and S3 standard-package adapters and probes."""

from __future__ import annotations

import contextlib as _contextlib
import math as _math
import os as _os
import re as _re
import secrets as _secrets
import sys as _sys
import threading as _threading
import time as _time
from collections.abc import Mapping as _Mapping
from typing import Any as _Any
from typing import Self as _Self
from urllib.parse import urlsplit as _urlsplit

from pydantic import Field as _Field
from pydantic import PrivateAttr as _PrivateAttr
from pydantic import field_validator as _field_validator

from infra2_sdk._core import (
    ContractModel as _ContractModel,
)
from infra2_sdk._core import (
    normalize_postgres_dsn as _normalize_postgres_dsn,
)
from infra2_sdk._core import (
    redact_value as _redact_value,
)
from infra2_sdk._core import (
    require_optional as _require_optional,
)
from infra2_sdk._core import (
    shared_env_group_names as _shared_env_group_names,
)
from infra2_sdk._core import (
    validate_http_url as _validate_http_url,
)
from infra2_sdk.telemetry import ProbeResult as _ProbeResult
from infra2_sdk.telemetry import get_tracer as _get_tracer

_DEFAULT_CONNECT_TIMEOUT = 5.0
_PROBE_TABLE_RE = _re.compile(r"\A[A-Za-z_][A-Za-z0-9_]{0,62}\Z")


def _storage_env_key(name: str) -> str:
    allowed = _shared_env_group_names("storage")
    if name not in allowed:  # pragma: no cover
        raise ValueError(f"{name!r} is not declared in shared_env.yaml storage group")
    return name


def _mark_span_error(span: _Any, detail: str) -> None:
    span.set_attribute("error.detail", detail)
    if (ot := _sys.modules.get("opentelemetry.trace")) is not None:
        span.set_status(ot.StatusCode.ERROR, detail)


def _validate_positive_timeout(value: float, *, label: str) -> float:
    if isinstance(value, bool) or not _math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be finite and positive")
    return float(value)


def _validate_redis_url(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("Redis URL must not be empty")
    parsed = _urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in {"redis", "rediss"}:
        raise ValueError(f"unsupported Redis URL scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("Redis URL must include a hostname")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("Redis URL port must be between 1 and 65535") from None
    db_raw = parsed.path.lstrip("/")
    if db_raw and not db_raw.isdigit():
        raise ValueError(f"invalid Redis database index {db_raw!r}")
    return text


class Postgres(_ContractModel):
    """Standard ``psycopg`` adapter initialized from ``DATABASE_URL``."""

    url: str = _Field(repr=False)
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    statement_timeout: float | None = None

    @_field_validator("url")
    @classmethod
    def _validate_pg_url(cls, value: str) -> str:
        _normalize_postgres_dsn(value)
        return value.strip()

    @_field_validator("connect_timeout")
    @classmethod
    def _validate_connect_timeout(cls, value: float) -> float:
        return _validate_positive_timeout(value, label="connect_timeout")

    @_field_validator("statement_timeout")
    @classmethod
    def _validate_stmt_timeout(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return _validate_positive_timeout(value, label="statement_timeout")

    @property
    def dsn(self) -> str:
        """Return normalized libpq ``postgresql://`` DSN for direct ``psycopg`` calls."""
        return _normalize_postgres_dsn(self.url)

    @classmethod
    def from_env(
        cls,
        environ: _Mapping[str, str] | None = None,
        *,
        env_var: str = "",
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        statement_timeout: float | None = None,
    ) -> _Self:
        env = _os.environ if environ is None else environ
        key = env_var or _storage_env_key("DATABASE_URL")
        raw = env.get(key, "").strip()
        if not raw:
            raise ValueError(f"{key} is required")
        return cls(
            url=raw,
            connect_timeout=connect_timeout,
            statement_timeout=statement_timeout,
        )

    def connect(self, **kwargs: _Any) -> _Any:
        """Open a ``psycopg`` connection with normalized DSN and timeout defaults."""
        psycopg = _require_optional("psycopg", extra="postgres")
        connect_kw = dict(kwargs)
        timeout_arg = max(1, int(_math.ceil(self.connect_timeout)))
        connect_kw.setdefault("connect_timeout", timeout_arg)
        if self.statement_timeout is not None and "options" not in connect_kw:
            stmt_ms = max(1, int(_math.ceil(self.statement_timeout * 1000)))
            connect_kw["options"] = f"-c statement_timeout={stmt_ms}"
        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("postgres.connect"):
            return psycopg.connect(self.dsn, **connect_kw)

    def probe(
        self,
        *,
        write: bool = False,
        name: str = "postgres",
        probe_table: str = "infra2_sdk_probe",
    ) -> _ProbeResult:
        """Verify PostgreSQL connectivity (`SELECT 1`) and optional temp-table round-trip."""
        if not _PROBE_TABLE_RE.fullmatch(probe_table):
            raise ValueError("probe_table must be a valid SQL identifier")
        psycopg = _require_optional("psycopg", extra="postgres")
        started = _time.perf_counter()
        tracer = _get_tracer("infra2_sdk.storage")
        timeout_arg = max(1, int(_math.ceil(self.connect_timeout)))
        eff_stmt = (
            self.statement_timeout if self.statement_timeout is not None else float(timeout_arg)
        )
        stmt_ms = max(1, int(_math.ceil(eff_stmt * 1000)))
        with tracer.start_as_current_span("postgres.probe") as span:
            span.set_attribute("db.system.name", "postgresql")
            try:
                with (
                    psycopg.connect(
                        self.dsn,
                        connect_timeout=timeout_arg,
                        options=f"-c statement_timeout={stmt_ms}",
                    ) as conn,
                    conn.cursor() as cur,
                ):
                    cur.execute("SELECT 1")
                    row = cur.fetchone()
                    if not row or row[0] != 1:
                        _mark_span_error(span, "SELECT 1 returned unexpected result")
                        return _ProbeResult(
                            name=name,
                            ok=False,
                            detail="SELECT 1 returned unexpected result",
                            duration_ms=(_time.perf_counter() - started) * 1000,
                        )
                    if write:
                        quoted = f'"{probe_table}"'
                        cur.execute("SET LOCAL transaction_read_only = off")
                        cur.execute(
                            f"CREATE TEMP TABLE IF NOT EXISTS {quoted} "
                            "(id TEXT PRIMARY KEY, title TEXT NOT NULL)"
                        )
                        cur.execute(
                            f"INSERT INTO {quoted} (id, title) VALUES ('probe-1', 'ok') "
                            "ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title"
                        )
                        cur.execute(f"SELECT title FROM {quoted} WHERE id = 'probe-1'")
                        w_row = cur.fetchone()
                        cur.execute(f"DELETE FROM {quoted} WHERE id = 'probe-1'")
                        if not w_row or w_row[0] != "ok":
                            msg = f"temp-table round-trip returned {w_row!r}"
                            _mark_span_error(span, msg)
                            return _ProbeResult(
                                name=name,
                                ok=False,
                                detail=msg,
                                duration_ms=(_time.perf_counter() - started) * 1000,
                            )
                return _ProbeResult(
                    name=name,
                    ok=True,
                    detail="ok (write verified)" if write else "ok",
                    duration_ms=(_time.perf_counter() - started) * 1000,
                )
            except Exception as exc:  # noqa: BLE001
                detail = _redact_value(exc, extra_secrets=(self.url, self.dsn))
                _mark_span_error(span, detail)
                return _ProbeResult(
                    name=name,
                    ok=False,
                    detail=detail,
                    duration_ms=(_time.perf_counter() - started) * 1000,
                )


class Redis(_ContractModel):
    """Standard ``redis`` (``redis-py``) adapter initialized from ``REDIS_URL``."""

    url: str = _Field(repr=False)
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    socket_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    tls_verify: bool = True

    @_field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        return _validate_redis_url(value)

    @_field_validator("connect_timeout", "socket_timeout")
    @classmethod
    def _validate_timeouts(cls, value: float) -> float:
        return _validate_positive_timeout(value, label="timeout")

    @classmethod
    def from_env(
        cls,
        environ: _Mapping[str, str] | None = None,
        *,
        env_var: str = "",
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        socket_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        tls_verify: bool = True,
    ) -> _Self:
        env = _os.environ if environ is None else environ
        key = env_var or _storage_env_key("REDIS_URL")
        raw = env.get(key, "").strip()
        if not raw:
            raise ValueError(f"{key} is required")
        return cls(
            url=raw,
            connect_timeout=connect_timeout,
            socket_timeout=socket_timeout,
            tls_verify=tls_verify,
        )

    def _client_kwargs(self, overrides: _Mapping[str, _Any]) -> dict[str, _Any]:
        kw = dict(overrides)
        kw.setdefault("socket_connect_timeout", self.connect_timeout)
        kw.setdefault("socket_timeout", self.socket_timeout)
        if self.url.lower().startswith("rediss://") and not self.tls_verify:
            kw.setdefault("ssl_cert_reqs", "none")
        return kw

    def client(self, **kwargs: _Any) -> _Any:
        """Create a synchronous ``redis.Redis`` client from ``REDIS_URL``."""
        redis_mod = _require_optional("redis", extra="redis")
        return redis_mod.Redis.from_url(self.url, **self._client_kwargs(kwargs))

    def probe(
        self,
        *,
        write: bool = False,
        key_prefix: str = "sdk:probe:",
        name: str = "redis",
    ) -> _ProbeResult:
        """Verify Redis connectivity with PING and optional SETEX/GET/DEL round-trip."""
        redis_mod = _require_optional("redis", extra="redis")
        started = _time.perf_counter()
        tracer = _get_tracer("infra2_sdk.storage")
        client: _Any | None = None
        with tracer.start_as_current_span("redis.probe") as span:
            span.set_attribute("db.system.name", "redis")
            try:
                client = redis_mod.Redis.from_url(
                    self.url,
                    **self._client_kwargs({"decode_responses": True}),
                )
                if not client.ping():
                    raise RuntimeError("Redis PING did not return PONG")
                if write:
                    key = f"{key_prefix}{_secrets.token_hex(8)}"
                    token = _secrets.token_hex(12)
                    client.setex(key, 30, token)
                    try:
                        fetched = client.get(key)
                        if fetched != token:
                            raise RuntimeError(
                                f"Redis GET returned {fetched!r}, expected {token!r}"
                            )
                    finally:
                        with _contextlib.suppress(Exception):
                            client.delete(key)
                return _ProbeResult(
                    name=name,
                    ok=True,
                    detail="ok (write verified)" if write else "ok",
                    duration_ms=(_time.perf_counter() - started) * 1000,
                )
            except Exception as exc:  # noqa: BLE001
                detail = _redact_value(exc, extra_secrets=(self.url,))
                _mark_span_error(span, detail)
                return _ProbeResult(
                    name=name,
                    ok=False,
                    detail=detail,
                    duration_ms=(_time.perf_counter() - started) * 1000,
                )
            finally:
                if client is not None and hasattr(client, "close"):
                    with _contextlib.suppress(Exception):
                        client.close()


def _is_s3_not_found(exc: BaseException) -> bool:
    resp = getattr(exc, "response", None)
    if not isinstance(resp, _Mapping):
        return False
    code = str(resp.get("Error", {}).get("Code", ""))
    status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 404 or code in {"404", "NoSuchKey", "NoSuchBucket", "NotFound"}


class S3(_ContractModel):
    """Standard ``boto3`` S3 adapter with lazy client caching and public presigning."""

    endpoint_url: str
    bucket: str
    access_key_id: str = _Field(repr=False)
    secret_access_key: str = _Field(repr=False)
    region: str = "us-east-1"
    use_path_style: bool = True
    public_endpoint_url: str | None = None
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = 10.0

    _lock: _threading.Lock = _PrivateAttr(default_factory=_threading.Lock)
    _internal_client: _Any | None = _PrivateAttr(default=None)
    _public_client: _Any | None = _PrivateAttr(default=None)

    @_field_validator("endpoint_url")
    @classmethod
    def _validate_endpoint(cls, value: str) -> str:
        text = value.strip()
        _validate_http_url(text, label="S3 endpoint_url")
        return text

    @_field_validator("public_endpoint_url", mode="before")
    @classmethod
    def _validate_public_endpoint(cls, value: _Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("S3 public_endpoint_url must be a string")
        text = value.strip()
        if not text:
            return None
        _validate_http_url(text, label="S3 public_endpoint_url")
        return text

    @_field_validator("bucket", "access_key_id", "secret_access_key", "region")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("S3 setting value must not be empty")
        return text

    @_field_validator("connect_timeout", "read_timeout")
    @classmethod
    def _validate_timeouts(cls, value: float) -> float:
        return _validate_positive_timeout(value, label="timeout")

    @classmethod
    def from_env(
        cls,
        environ: _Mapping[str, str] | None = None,
        *,
        bucket_env: str = "",
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = 10.0,
    ) -> _Self:
        """Build ``S3`` from canonical ``shared_env.yaml`` S3 variables."""
        env = _os.environ if environ is None else environ
        style_key = _storage_env_key("S3_USE_PATH_STYLE")
        style_raw = env.get(style_key, "true").strip().lower()
        if style_raw in {"1", "true", "yes"}:
            use_path_style = True
        elif style_raw in {"0", "false", "no"}:
            use_path_style = False
        else:
            raise ValueError(f"{style_key} must be a boolean (true/false), got {style_raw!r}")
        return cls(
            endpoint_url=env.get(_storage_env_key("S3_ENDPOINT"), ""),
            bucket=env.get(bucket_env or _storage_env_key("S3_BUCKET"), ""),
            access_key_id=env.get(_storage_env_key("S3_ACCESS_KEY"), ""),
            secret_access_key=env.get(_storage_env_key("S3_SECRET_KEY"), ""),
            region=env.get(_storage_env_key("S3_REGION"), "").strip() or "us-east-1",
            use_path_style=use_path_style,
            public_endpoint_url=env.get(_storage_env_key("S3_PUBLIC_ENDPOINT"), "").strip() or None,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )

    def _build_client(self, endpoint: str) -> _Any:
        boto3 = _require_optional("boto3", extra="s3")
        botocore_config = _require_optional("botocore.config", extra="s3")
        cfg = botocore_config.Config(
            region_name=self.region,
            signature_version="s3v4",
            connect_timeout=self.connect_timeout,
            read_timeout=self.read_timeout,
            s3={"addressing_style": "path" if self.use_path_style else "virtual"},
        )
        return boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            region_name=self.region,
            config=cfg,
        )

    @property
    def raw(self) -> _Any:
        """Return lazily cached internal ``boto3`` S3 client."""
        with self._lock:
            if self._internal_client is None:
                self._internal_client = self._build_client(self.endpoint_url)
            return self._internal_client

    def _presign_client(self, *, public: bool) -> _Any:
        if (
            not public
            or not self.public_endpoint_url
            or self.public_endpoint_url == self.endpoint_url
        ):
            return self.raw
        with self._lock:
            if self._public_client is None:
                self._public_client = self._build_client(self.public_endpoint_url)
            return self._public_client

    def close(self) -> None:
        with self._lock:
            for attr in ("_internal_client", "_public_client"):
                client = getattr(self, attr)
                if client is not None and hasattr(client, "close") and callable(client.close):
                    with _contextlib.suppress(Exception):
                        client.close()
                setattr(self, attr, None)

    def __enter__(self) -> _Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False

    def _resolve_bucket(self, bucket: str | None) -> str:
        target = (self.bucket if bucket is None else bucket).strip()
        if not target:
            raise ValueError("bucket must not be empty")
        return target

    @staticmethod
    def _require_key(key: str) -> str:
        cleaned = key.strip()
        if not cleaned:
            raise ValueError("key must not be empty")
        return cleaned

    def ensure_bucket(self, bucket: str | None = None) -> None:
        """Create the configured (or given) bucket idempotently."""
        target = self._resolve_bucket(bucket)
        client = self.raw
        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.ensure_bucket"):
            try:
                client.head_bucket(Bucket=target)
                return
            except Exception as exc:
                if not _is_s3_not_found(exc):
                    raise
            kwargs: dict[str, _Any] = {"Bucket": target}
            if self.region and self.region != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": self.region}
            try:
                client.create_bucket(**kwargs)
            except Exception as exc:
                resp = getattr(exc, "response", None)
                code = (
                    str(resp.get("Error", {}).get("Code", "")) if isinstance(resp, _Mapping) else ""
                )
                if code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                    raise

    def put(
        self,
        key: str,
        data: bytes,
        *,
        bucket: str | None = None,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload raw bytes to S3 and return the unquoted ETag."""
        target = self._resolve_bucket(bucket)
        cleaned_key = self._require_key(key)
        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.put"):
            resp = self.raw.put_object(
                Bucket=target, Key=cleaned_key, Body=data, ContentType=content_type
            )
            return str(resp.get("ETag", "")).strip('"')

    def get(
        self,
        key: str,
        *,
        bucket: str | None = None,
        missing_ok: bool = False,
    ) -> bytes | None:
        """Download object bytes; return ``None`` when ``missing_ok=True`` and key is absent."""
        target = self._resolve_bucket(bucket)
        cleaned_key = self._require_key(key)
        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.get"):
            try:
                resp = self.raw.get_object(Bucket=target, Key=cleaned_key)
            except Exception as exc:
                if missing_ok and _is_s3_not_found(exc):
                    return None
                raise
            body = resp["Body"]
            try:
                return bytes(body.read())
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    with _contextlib.suppress(Exception):
                        close_fn()

    def delete(self, key: str, *, bucket: str | None = None) -> None:
        """Delete one object key from S3."""
        target = self._resolve_bucket(bucket)
        cleaned_key = self._require_key(key)
        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.delete"):
            self.raw.delete_object(Bucket=target, Key=cleaned_key)

    def presign_get(
        self,
        key: str,
        *,
        bucket: str | None = None,
        expires_in: int = 3600,
        public: bool = True,
        response_content_disposition: str | None = None,
        response_content_type: str | None = None,
    ) -> str:
        """Generate a presigned GET URL using the cached public endpoint client when configured."""
        cleaned_key = self._require_key(key)
        if (
            isinstance(expires_in, bool)
            or not isinstance(expires_in, int)
            or not (1 <= expires_in <= 604800)
        ):
            raise ValueError("expires_in must be an integer between 1 and 604800")
        target_bucket = self._resolve_bucket(bucket)

        params: dict[str, _Any] = {"Bucket": target_bucket, "Key": cleaned_key}
        if response_content_disposition is not None:
            params["ResponseContentDisposition"] = response_content_disposition
        if response_content_type is not None:
            params["ResponseContentType"] = response_content_type

        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.presign_get"):
            return str(
                self._presign_client(public=public).generate_presigned_url(
                    "get_object",
                    Params=params,
                    ExpiresIn=expires_in,
                )
            )

    def probe(
        self,
        *,
        write: bool = False,
        key_prefix: str = "sdk/probe/",
        name: str = "s3",
    ) -> _ProbeResult:
        """Verify S3 bucket reachability and optional put/get/delete round-trip."""
        _require_optional("boto3", extra="s3")
        started = _time.perf_counter()
        tracer = _get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.probe") as span:
            span.set_attribute("rpc.system", "aws-api")
            try:
                self.raw.head_bucket(Bucket=self.bucket)
                if write:
                    key = f"{key_prefix}{_secrets.token_hex(8)}.txt"
                    payload = _secrets.token_hex(8).encode("utf-8")
                    self.put(key, payload, content_type="text/plain")
                    try:
                        got = self.get(key)
                    finally:
                        with _contextlib.suppress(Exception):
                            self.delete(key)
                    if got != payload:
                        raise RuntimeError("S3 round-trip content mismatch")
                return _ProbeResult(
                    name=name,
                    ok=True,
                    detail="ok (write verified)" if write else "ok",
                    duration_ms=(_time.perf_counter() - started) * 1000,
                )
            except Exception as exc:  # noqa: BLE001
                detail = _redact_value(
                    exc,
                    extra_secrets=(self.access_key_id, self.secret_access_key),
                )
                _mark_span_error(span, detail)
                return _ProbeResult(
                    name=name,
                    ok=False,
                    detail=detail,
                    duration_ms=(_time.perf_counter() - started) * 1000,
                )


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "Postgres",
    "Redis",
    "S3",
)
