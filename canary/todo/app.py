#!/usr/bin/env python3
"""Canary Todo Service proving all eight `infra2_sdk` modules end-to-end."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import hashlib
import html
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from opentelemetry import context as otel_context
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.propagate import inject
from pydantic import AfterValidator, BaseModel, Field, StrictBool, StrictStr
from starlette.exceptions import HTTPException as StarletteHTTPException

from infra2_sdk import __version__ as _SDK_VERSION
from infra2_sdk.analytics import track_event
from infra2_sdk.auth import Auth, AuthUser
from infra2_sdk.config import (
    EnvironmentManifest,
    EnvironmentTier,
    assert_env,
    resolve_tier,
)
from infra2_sdk.http import (
    KeyedRateLimiter,
    RateLimitWindow,
    create_async_http_client,
)
from infra2_sdk.llm import DecodingSpec, LlmSettings, create_llm_agent, stream_text
from infra2_sdk.service import (
    HealthVerdict,
    ProbeResult,
    init_service,
    serve,
    sse_response,
)
from infra2_sdk.storage import (
    S3,
    Postgres,
    Redis,
    S3NotFoundError,
    S3UnavailableError,
    unavailable_store,
)
from infra2_sdk.telemetry import (
    bind_log_context,
    current_request_id,
    redact,
)

try:
    import feed
    from canary_schema import CANARY_CAPABILITY_ENUM_NAME, CANARY_CAPABILITY_LABELS
    from canary_settings import CanarySettings
    from operations import OPERATION_LOG, OPERATION_METRIC, OPERATIONS, REMINDER_FLOW
    from report import build_prompt
    from ui import (
        HTML_TEMPLATE,
        browser_telemetry_env,
        render_browser_otel_script,
        render_openpanel_script,
    )
except ImportError:
    _todo_dir = str(Path(__file__).resolve().parent)
    if _todo_dir not in sys.path:
        sys.path.insert(0, _todo_dir)
    import feed
    from canary_schema import CANARY_CAPABILITY_ENUM_NAME, CANARY_CAPABILITY_LABELS
    from canary_settings import CanarySettings
    from operations import OPERATION_LOG, OPERATION_METRIC, OPERATIONS, REMINDER_FLOW
    from report import build_prompt
    from ui import (
        HTML_TEMPLATE,
        browser_telemetry_env,
        render_browser_otel_script,
        render_openpanel_script,
    )

_BOOT_CFG = CanarySettings.from_environ(os.environ)
LOGGER = logging.getLogger(_BOOT_CFG.canary_service_name)
SERVICE_TRACER_NAME = _BOOT_CFG.canary_service_name

CHECK_DEADLINE_SECONDS = 8.0
PASS, FAIL, UNCONFIGURED = "pass", "fail", "unconfigured"
GATING_CHECKS = ("postgres", "redis", "s3")
CRITICAL_CHECKS = ("postgres",)
INFORMATIONAL_CHECKS = ("signoz", "openpanel", "authentik")
TODO_SUMMARY_CALL_SITE = "todo.summary"
TODO_SUMMARY_DECODING = DecodingSpec(
    decoding_version="todo.summary.v2",
    thinking=False,
    temperature=0.0,
    max_tokens=512,
    timeout=20.0,
)
SUMMARY_RATE_LIMIT = RateLimitWindow(max_requests=30, window_seconds=60.0)
# Anyone can register, so one account does not get the whole budget of the model.
SUMMARY_USER_REQUESTS = 5
_SUMMARY_USER_LIMITER_MAX_KEYS = 1024
_SUMMARY_USER_LIMITER: KeyedRateLimiter | None = None
_SUMMARY_USER_LIMITER_CAP: int | None = None
_SUMMARY_USER_LIMITER_LOCK = threading.Lock()


def _summary_user_limiter() -> KeyedRateLimiter:
    """Return a bounded per-account limiter matching the current ``SUMMARY_USER_REQUESTS``."""
    global _SUMMARY_USER_LIMITER, _SUMMARY_USER_LIMITER_CAP
    with _SUMMARY_USER_LIMITER_LOCK:
        if _SUMMARY_USER_LIMITER is None or _SUMMARY_USER_LIMITER_CAP != SUMMARY_USER_REQUESTS:
            _SUMMARY_USER_LIMITER = KeyedRateLimiter(
                max_requests=SUMMARY_USER_REQUESTS,
                window_seconds=60.0,
                max_keys=_SUMMARY_USER_LIMITER_MAX_KEYS,
            )
            _SUMMARY_USER_LIMITER_CAP = SUMMARY_USER_REQUESTS
        return _SUMMARY_USER_LIMITER


# An avatar is a small picture: the page scales it down before it sends it.
AVATAR_PREFIX = "avatars/"
AVATAR_MAX_BYTES = 256 * 1024
# The type that the client names, the bytes that such a file starts with, and its suffix.
AVATAR_TYPES: dict[str, tuple[bytes, str]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n", "png"),
    "image/jpeg": (b"\xff\xd8\xff", "jpg"),
    "image/webp": (b"RIFF", "webp"),
}
# The most todos that one weekly report reads, newest first.
REPORT_READ_MAX = 500
TODO_COLUMNS = (
    "id, title, completed, capability, created_at, "
    "project, due_at, completed_at, remind_at, reminded_at, owner_id"
)
# The columns of a todo and of its author. No email: everyone reads this.
TODO_SELECT = (
    "SELECT "
    + ", ".join(f"t.{name.strip()}" for name in TODO_COLUMNS.split(","))
    + ", u.display_name, u.avatar_key FROM todos t LEFT JOIN users u ON u.id = t.owner_id"
)
SESSION_COOKIE = "todo_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
SESSION_VIEWS = ("all", "last_week", "next_week")

_METER_LOCK = threading.Lock()
_METER_INSTRUMENTS: tuple[Any, Any, Any] | None = None
_STORAGE_LOCK = threading.Lock()
_STORAGE_CACHE: dict[str, tuple[type[Any], str, Any]] = {}
SERVER_START_TIME = time.time()


class _LlmNotConfigured(RuntimeError):
    """Raised when ``LLM_API_KEY`` is set and another LLM variable is missing or wrong."""


class _TodoStoreUnavailable(RuntimeError):
    """Raised when persistent PostgreSQL storage for todos is not configured."""


def _settings() -> CanarySettings:
    return CanarySettings.from_environ(os.environ)


class _AccountHooks:
    """What the To Do adds to an account of the SDK: its avatar goes with it, and the list, which
    shows the authors, is new. The todos go with the row of the account (the table cascades)."""

    avatar_key: str | None = None

    async def on_before_delete(self, user: Any, request: Any = None) -> None:
        try:
            self.avatar_key = await asyncio.to_thread(_avatar_key, user.id)
        except Exception as exc:  # noqa: BLE001
            if _db_unavailable_response(exc) is None:
                raise
            raise StarletteHTTPException(503, detail="Account store unavailable") from None

    async def on_after_delete(self, user: Any, request: Any = None) -> None:
        def forget() -> None:
            _delete_object(_settings(), self.avatar_key)
            _feed_changed()

        await asyncio.to_thread(forget)


def _auth_postgres() -> Postgres | None:
    raw = _settings().database_url.strip()
    if not raw:
        return None
    return _get_postgres(raw)


# The accounts: FastAPI Users on the Postgres and the Redis of this slot.
AUTH = Auth(
    postgres=_auth_postgres,
    redis_url=lambda: _settings().redis_url,
    key_prefix=lambda: f"{_settings().redis_key_prefix}auth:",
    cookie_name="todo_login",
    # Each run of the journey registers two accounts, and the runs of a release come close
    # together.
    register_limit="60/hour",
    hooks=_AccountHooks,
)


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


def _outcome(status: str, detail: str, *, latency_ms: float) -> dict[str, Any]:
    return {"status": status, "latency_ms": round(latency_ms, 1), "detail": detail}


def _to_outcome(res: ProbeResult) -> dict[str, Any]:
    return _outcome(PASS if res.ok else FAIL, res.detail, latency_ms=res.duration_ms)


def _unconfigured(start: float, detail: str) -> dict[str, Any]:
    return _outcome(UNCONFIGURED, detail, latency_ms=_elapsed_ms(start))


_MISSING_TABLE = "the todos table is missing: run `alembic -c alembic.ini upgrade head`"


def _close_adapter(adapter: Any) -> None:
    if adapter is None:
        return
    close_fn = getattr(adapter, "close", None)
    if callable(close_fn):
        with contextlib.suppress(Exception):
            close_fn()


def _get_cached_adapter(
    slot: str,
    adapter_cls: type[Any],
    raw_url: str,
    **kwargs: Any,
) -> Any:
    """Return a thread-safe module-level adapter singleton keyed by class and URL."""
    cleaned = raw_url.strip()
    stale: Any | None = None
    with _STORAGE_LOCK:
        entry = _STORAGE_CACHE.get(slot)
        if entry is not None:
            cached_cls, cached_url, cached_obj = entry
            if cached_cls is adapter_cls and cached_url == cleaned:
                return cached_obj
            stale = _STORAGE_CACHE.pop(slot)[2]
        try:
            created = adapter_cls(url=cleaned, **kwargs)
        except Exception:
            if stale is not None:
                _close_adapter(stale)
            raise
        _STORAGE_CACHE[slot] = (adapter_cls, cleaned, created)
    if stale is not None:
        _close_adapter(stale)
    return created


def _get_postgres(raw_url: str) -> Any:
    return _get_cached_adapter(
        "postgres",
        Postgres,
        raw_url,
        connect_timeout=5.0,
        statement_timeout=5.0,
    )


def _get_redis(raw_url: str) -> Any:
    return _get_cached_adapter(
        "redis",
        Redis,
        raw_url,
        connect_timeout=2.0,
        socket_timeout=2.0,
    )


def _close_storage_clients() -> None:
    """Close cached PostgreSQL and Redis singletons and all active Postgres pools."""
    with _STORAGE_LOCK:
        adapters = [entry[2] for entry in _STORAGE_CACHE.values()]
        _STORAGE_CACHE.clear()
    for adapter in adapters:
        _close_adapter(adapter)
    close_pools = getattr(Postgres, "close_pools", None)
    if callable(close_pools):
        with contextlib.suppress(Exception):
            close_pools()


def _with_todo_conn(fn: Callable[[Any], Any]) -> Any:
    raw = CanarySettings.read(os.environ, "database_url").strip()
    if not raw:
        raise _TodoStoreUnavailable("Missing PostgreSQL todo storage configuration")
    try:
        pg = _get_postgres(raw)
    except ValueError as exc:
        raise _TodoStoreUnavailable(redact(exc, extra_secrets=(raw,))) from None
    with pg.connection() as conn:
        exists_row = conn.execute("SELECT to_regclass('public.todos')").fetchone()
        if not exists_row or not exists_row[0]:
            # The app makes no table: a request has no right to, and two would race.
            raise _TodoStoreUnavailable(_MISSING_TABLE)
        return fn(conn)


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _avatar_url(user_id: Any, key: str | None) -> str | None:
    """The address of an avatar; `v` changes with the picture, so a browser may keep it."""
    return f"/api/users/{user_id}/avatar?v={key.rsplit('/', 1)[-1]}" if key else None


def _row_to_todo(row: tuple[Any, ...]) -> dict[str, Any]:
    """One row of `TODO_SELECT`."""
    owner = None if row[10] is None else str(row[10])
    return {
        "id": int(row[0]),
        "title": str(row[1]),
        "completed": bool(row[2]),
        "capability": str(row[3] or "general"),
        "created_at": _stamp(row[4]) or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "project": row[5],
        "due_at": _stamp(row[6]),
        "completed_at": _stamp(row[7]),
        "remind_at": _stamp(row[8]),
        "reminded_at": _stamp(row[9]),
        "author_id": owner,
        "author_name": row[11],
        "author_avatar": _avatar_url(owner, row[12]),
    }


def _todo_by_id(conn: Any, todo_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"{TODO_SELECT} WHERE t.id = %s", (todo_id,)).fetchone()
    return _row_to_todo(row) if row else None


def _list_todos_db(
    limit: int | None = None, project: str | None = None, owner: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """Newest first: each todo, or at most ``limit``, of ``project`` or of ``owner``."""

    def _query(conn: Any) -> list[dict[str, Any]]:
        filters = [("t.project = %s", project), ("t.owner_id = %s", owner)]
        where = " AND ".join(clause for clause, value in filters if value is not None)
        params = [value for _, value in filters if value is not None]
        sql = TODO_SELECT + (f" WHERE {where}" if where else "")
        sql += " ORDER BY t.created_at DESC, t.id DESC"
        if limit is not None:
            sql, params = f"{sql} LIMIT %s", [*params, limit]
        return [_row_to_todo(r) for r in conn.execute(sql, tuple(params)).fetchall()]

    return _with_todo_conn(_query)


def _feed() -> tuple[Any, str] | None:
    """The Redis client and key prefix of the feed; None without Redis."""
    cfg = _settings()
    if not cfg.redis_url:
        return None
    try:
        return _get_redis(cfg.redis_url).client(), f"{cfg.redis_key_prefix}feed:"
    except Exception as exc:  # noqa: BLE001 - a wrong address: the list comes from the database
        LOGGER.warning("feed cache unavailable: %s", redact(exc, extra_secrets=(cfg.redis_url,)))
        return None


def _list_feed() -> list[dict[str, Any]]:
    if (cache := _feed()) is None:
        return _list_todos_db()
    return feed.read(*cache, _list_todos_db)


def _feed_changed() -> None:
    """After a change to a todo or to an author is committed."""
    if (cache := _feed()) is not None:
        feed.changed(*cache)


def _not_changed(conn: Any, todo_id: int) -> Response:
    """Why no row of this user matched: another user's todo, or none."""
    if conn.execute("SELECT id FROM todos WHERE id = %s", (todo_id,)).fetchone():
        return JSONResponse(status_code=403, content={"error": "Not your todo"})
    return JSONResponse(status_code=404, content={"error": "Todo not found"})


class TodoErrorResponse(BaseModel):
    error: str
    detail: str | None = None


class TodoItem(BaseModel):
    id: int
    title: str
    completed: bool
    capability: str = "general"
    created_at: str
    project: str | None = None
    due_at: str | None = None
    completed_at: str | None = None
    remind_at: str | None = None
    reminded_at: str | None = None
    # Who made it. None for a todo from before the App had accounts: nobody changes such a one.
    author_id: str | None = None
    author_name: str | None = None
    author_avatar: str | None = None


def _in_range(value: datetime) -> datetime:
    """A year far outside these cannot be read back, and one such row would fail every list."""
    if not 1900 <= value.year <= 2200:
        raise ValueError("a date of a task lies between the years 1900 and 2200")
    return value


TaskDate = Annotated[datetime, AfterValidator(_in_range)]

# Everyone reads every title, so one account must not make the list large for all.
TITLE_MAX = 200
# The list is read in full, so one account holds at most this many todos.
TODOS_PER_ACCOUNT = 200


def _one_line(value: str) -> str:
    if any(unicodedata.category(char) in ("Cc", "Cs") for char in value):
        raise ValueError("a title or project is one line of text, without control characters")
    return value


TaskTitle = Annotated[StrictStr, Field(max_length=TITLE_MAX), AfterValidator(_one_line)]
TaskProject = Annotated[StrictStr, Field(max_length=64), AfterValidator(_one_line)]


def _known_capability(value: str) -> str:
    if value not in CANARY_CAPABILITY_LABELS:
        raise ValueError(f"a capability is one of {', '.join(CANARY_CAPABILITY_LABELS)}")
    return value


TaskCapability = Annotated[StrictStr, AfterValidator(_known_capability)]


class TodoCreateRequest(BaseModel):
    title: TaskTitle | None = None
    completed: StrictBool = False
    capability: TaskCapability = "general"
    project: TaskProject | None = None
    due_at: TaskDate | None = None
    completed_at: TaskDate | None = None


class TodoPatchRequest(BaseModel):
    """A field that is absent stays. `due_at` and `project` are cleared with `null`."""

    title: TaskTitle | None = None
    completed: StrictBool | None = None
    capability: TaskCapability | None = None
    project: TaskProject | None = None
    due_at: TaskDate | None = None


class RemindRequest(BaseModel):
    seconds: int = Field(default=10, ge=1, le=3600)


class SessionRequest(BaseModel):
    view: StrictStr


class TodoDeleteResponse(BaseModel):
    ok: bool
    deleted_id: int
    item: TodoItem


class CanaryCheckOutcome(BaseModel):
    status: str
    latency_ms: float | None = None
    detail: str


class CanaryStatusResponse(BaseModel):
    ok: bool
    unconfigured: list[str]
    failed: list[str]
    service: str
    domain: str
    timestamp: str
    gating: list[str]
    informational: list[str]
    checks: dict[str, CanaryCheckOutcome]
    capabilities: dict[str, Any] = Field(default_factory=dict)


class AuthMeResponse(BaseModel):
    authenticated: bool
    username: str | None = None
    name: str | None = None
    email: str | None = None
    groups: list[str]


class TodoSummaryOutput(BaseModel):
    headline: str
    open_count: int
    completed_count: int
    focus: str
    done_last_week: str = ""
    overdue: str = ""
    next_week: str = ""


class TodoSummaryRequest(BaseModel):
    limit: int = Field(default=20, ge=1, le=50)
    stream: StrictBool = False
    project: StrictStr | None = Field(default=None, max_length=64)
    as_of: date | None = None


class TodoSummaryResponse(BaseModel):
    status: str
    summary: TodoSummaryOutput | None = None
    todo_count: int = 0
    model: str | None = None
    decoding_version: str
    prompt_sha256: str | None = None
    request_sha256: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    detail: str = ""


def _check_postgres(raw_url: str) -> dict[str, Any]:
    started = time.perf_counter()
    cleaned = raw_url.strip()
    if not cleaned:
        return _unconfigured(started, "DATABASE_URL is not configured")
    try:
        pg = _get_postgres(cleaned)
        res = pg.probe(write=True, pooled=True)
        if not res.ok:
            return _to_outcome(res)
        with pg.connection() as conn:
            exists_row = conn.execute("SELECT to_regclass('public.todos')").fetchone()
            if not exists_row or not exists_row[0]:
                return _outcome(FAIL, _MISSING_TABLE, latency_ms=_elapsed_ms(started))
            cap = conn.execute(f"SELECT 'postgres'::{CANARY_CAPABILITY_ENUM_NAME}::text").fetchone()
            cnt = conn.execute("SELECT count(*) FROM todos").fetchone()
            if not cap or cap[0] != "postgres" or cnt is None:
                return _outcome(
                    FAIL,
                    "todos schema verification returned unexpected row",
                    latency_ms=_elapsed_ms(started),
                )
    except Exception as exc:  # noqa: BLE001
        return _outcome(
            FAIL, redact(exc, extra_secrets=(cleaned,)), latency_ms=_elapsed_ms(started)
        )
    return _outcome(PASS, "ok (write + schema verified)", latency_ms=_elapsed_ms(started))


def _check_redis(raw_url: str) -> dict[str, Any]:
    started = time.perf_counter()
    cleaned = raw_url.strip()
    if not cleaned:
        return _unconfigured(started, "REDIS_URL is not configured")
    try:
        rds = _get_redis(cleaned)
    except ValueError as exc:
        return _outcome(
            FAIL, redact(exc, extra_secrets=(cleaned,)), latency_ms=_elapsed_ms(started)
        )
    if not urllib.parse.urlsplit(rds.url).password:
        return _unconfigured(
            started, "REDIS_URL has no password; the canary cannot prove an authenticated write"
        )
    return _to_outcome(rds.probe(write=True, key_prefix=_settings().redis_key_prefix, pooled=True))


def _check_s3(cfg: CanarySettings) -> dict[str, Any]:
    started = time.perf_counter()
    missing = [
        name
        for name, val in (
            ("S3_ENDPOINT", cfg.s3_endpoint),
            ("S3_BUCKET", cfg.s3_bucket),
            ("S3_ACCESS_KEY", cfg.s3_access_key),
            ("S3_SECRET_KEY", cfg.s3_secret_key),
        )
        if not val
    ]
    if missing:
        return _unconfigured(started, f"{', '.join(missing)} not configured")
    try:
        with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
            res = s3.probe(write=True, key_prefix=cfg.s3_key_prefix)
            if not res.ok:
                return _to_outcome(res)
            probe_key = f"{cfg.s3_key_prefix}presign-check-{secrets.token_hex(6)}.txt"
            payload = secrets.token_hex(8).encode("utf-8")
            client = s3.client()
            client.put_object(
                Bucket=s3.bucket,
                Key=probe_key,
                Body=payload,
                ContentType="text/plain",
            )
            try:
                for public_flag in (False, True) if cfg.s3_public_endpoint else (False,):
                    signed_url = s3.presign_get(
                        probe_key,
                        expires_in=60,
                        public=public_flag,
                    )
                    redacted = redact(signed_url)
                    sig_vals = urllib.parse.parse_qs(urllib.parse.urlsplit(signed_url).query).get(
                        "X-Amz-Signature", []
                    )
                    if not signed_url.startswith(("http://", "https://")) or any(
                        s and s in redacted for s in sig_vals
                    ):
                        return _outcome(
                            FAIL,
                            "S3 presign or URL redaction invariant failed",
                            latency_ms=_elapsed_ms(started),
                        )
                    if not public_flag:
                        with urllib.request.urlopen(signed_url, timeout=3.0) as resp:
                            if resp.status != 200 or resp.read() != payload:
                                return _outcome(
                                    FAIL,
                                    f"S3 presign HTTP GET mismatch ({resp.status})",
                                    latency_ms=_elapsed_ms(started),
                                )
            finally:
                with contextlib.suppress(Exception):
                    client.delete_object(Bucket=s3.bucket, Key=probe_key)
            return _outcome(
                PASS, "ok (round-trip + presign GET verified)", latency_ms=_elapsed_ms(started)
            )
    except Exception as exc:  # noqa: BLE001
        return _outcome(FAIL, redact(exc), latency_ms=_elapsed_ms(started))


# Each gating dependency has one probe. `init_service` runs it for `/health` and `/api/health`,
# and `run_all_checks` for `/api/canary/status`. A test replaces a `_check_*` function by name.
_GATING_RUNNERS: dict[str, Callable[[CanarySettings], dict[str, Any]]] = {
    "postgres": lambda cfg: _check_postgres(cfg.database_url),
    "redis": lambda cfg: _check_redis(cfg.redis_url),
    "s3": lambda cfg: _check_s3(cfg),
}


def _gating_probe(name: str) -> Callable[[], ProbeResult]:
    """The check of `init_service` for one gating dependency: pass only when the probe passes
    (`fail` and `unconfigured` both make `/health` report `degraded`)."""

    def probe() -> ProbeResult:
        outcome = _GATING_RUNNERS[name](_settings())
        return ProbeResult(
            name=name,
            ok=outcome["status"] == PASS,
            detail=str(outcome["detail"]),
            duration_ms=float(outcome["latency_ms"]),
        )

    return probe


async def _check_http(label: str, url: str, *, client: Any | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    if not url:
        return _unconfigured(started, f"{label} is not configured")

    async def _get(http_client: Any) -> dict[str, Any]:
        try:
            resp = await http_client.get(url)
        except Exception as exc:  # noqa: BLE001
            return _outcome(FAIL, redact(exc), latency_ms=_elapsed_ms(started))
        ok = 200 <= resp.status_code < 400
        return _outcome(
            PASS if ok else FAIL, f"HTTP {resp.status_code}", latency_ms=_elapsed_ms(started)
        )

    if client is not None:
        return await _get(client)
    async with create_async_http_client(
        timeout=3.0, max_attempts=2, backoff_base=0.05
    ) as local_client:
        return await _get(local_client)


def _record_probe_telemetry(
    name: str,
    result: dict[str, Any],
    *,
    wall_ms: float | None = None,
) -> None:
    global _METER_INSTRUMENTS
    meter = otel_metrics.get_meter(SERVICE_TRACER_NAME)
    with _METER_LOCK:
        if _METER_INSTRUMENTS is None or _METER_INSTRUMENTS[0] is not meter:
            _METER_INSTRUMENTS = (
                meter,
                meter.create_histogram("canary.probe.duration_ms", unit="ms"),
                meter.create_counter("canary.probe.outcomes", unit="1"),
            )
        hist, counter = _METER_INSTRUMENTS[1], _METER_INSTRUMENTS[2]
    attrs = {"canary.check": name, "canary.status": str(result.get("status", "unknown"))}
    hist.record(float(result.get("latency_ms") or 0.0), attrs)
    counter.add(1, attrs)
    if result["status"] != PASS:
        timing = f" (wall_ms={wall_ms:.2f})" if wall_ms is not None else ""
        LOGGER.warning(
            "canary check %s is %s: %s%s", name, result["status"], result["detail"], timing
        )


_IN_FLIGHT_SYNC_LOCK = threading.Lock()
_IN_FLIGHT_SYNC_PROBES: set[str] = set()


def _run_sync_in_daemon_thread(
    name: str,
    fn: Callable[[], dict[str, Any]],
) -> asyncio.Future[dict[str, Any]]:
    """Run a blocking probe in its own daemon thread (#374).

    `asyncio.to_thread` uses the default executor, and `asyncio.run()` joins that executor when
    it returns: a hung driver call then holds the run past `CHECK_DEADLINE_SECONDS`. A daemon
    thread is not joined, so the deadline of `asyncio.wait_for` holds, and at most one thread per
    probe name runs at a time.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    with _IN_FLIGHT_SYNC_LOCK:
        if name in _IN_FLIGHT_SYNC_PROBES:
            future.set_result(
                _outcome(FAIL, "previous probe thread is still blocked", latency_ms=0.0)
            )
            return future
        _IN_FLIGHT_SYNC_PROBES.add(name)

    def _settle(result: dict[str, Any] | None, exc: BaseException | None) -> None:
        if future.done():
            return
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def _target() -> None:
        result: dict[str, Any] | None = None
        error: BaseException | None = None
        try:
            result = fn()
        except BaseException as exc:  # noqa: BLE001
            error = exc
        finally:
            with _IN_FLIGHT_SYNC_LOCK:
                _IN_FLIGHT_SYNC_PROBES.discard(name)
        # The loop is closed when the probe answers after the deadline: drop the answer.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_settle, result, error)

    ctx = contextvars.copy_context()
    threading.Thread(
        target=ctx.run, args=(_target,), name=f"canary-probe-{name}", daemon=True
    ).start()
    return future


async def _sample_loop_lag(stop: asyncio.Event, interval: float = 0.05) -> float:
    max_lag_ms = 0.0
    while not stop.is_set():
        tick = time.perf_counter()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            break
        except TimeoutError:
            lag_ms = max(0.0, (time.perf_counter() - tick - interval) * 1000.0)
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms
    return round(max_lag_ms, 2)


def run_all_checks() -> dict[str, Any]:
    """Execute all gating and informational dependency probes concurrently with bounded timeouts."""
    cfg = _settings()
    browser_env = browser_telemetry_env()
    tracer = otel_trace.get_tracer(SERVICE_TRACER_NAME)

    async def _run_one(
        name: str, fn: Callable[[], Any], *, is_async: bool = False
    ) -> tuple[str, dict[str, Any]]:
        started = time.perf_counter()
        with tracer.start_as_current_span(
            f"canary.check.{name}", attributes={"canary.check": name}
        ) as span:
            try:
                awaitable = fn() if is_async else _run_sync_in_daemon_thread(name, fn)
                res = await asyncio.wait_for(awaitable, timeout=CHECK_DEADLINE_SECONDS)
            except TimeoutError:
                res = _outcome(
                    FAIL,
                    f"probe timed out after {CHECK_DEADLINE_SECONDS:g}s",
                    latency_ms=CHECK_DEADLINE_SECONDS * 1000,
                )
            except Exception as exc:  # noqa: BLE001
                res = _outcome(FAIL, redact(exc), latency_ms=_elapsed_ms(started))
            wall_ms = _elapsed_ms(started)
            span.set_attribute("canary.status", res["status"])
            span.set_attribute("canary.latency_ms", res["latency_ms"])
            span.set_attribute("canary.wall_ms", wall_ms)
            _record_probe_telemetry(name, res, wall_ms=wall_ms)
            return name, res

    async def _gather_all() -> tuple[dict[str, dict[str, Any]], float, float]:
        stop = asyncio.Event()
        loop_cpu0 = time.thread_time()
        lag_task = asyncio.create_task(_sample_loop_lag(stop))
        try:
            async with create_async_http_client(
                timeout=3.0, max_attempts=2, backoff_base=0.05
            ) as http_client:
                specs: tuple[tuple[str, Callable[[], Any], bool], ...] = (
                    *(
                        (name, lambda name=name: _GATING_RUNNERS[name](cfg), False)
                        for name in GATING_CHECKS
                    ),
                    (
                        "signoz",
                        lambda: _check_http(
                            "SIGNOZ_OTEL_COLLECTOR",
                            cfg.signoz_otel_collector,
                            client=http_client,
                        ),
                        True,
                    ),
                    (
                        "openpanel",
                        lambda: _check_http(
                            "OPENPANEL_API_URL",
                            cfg.openpanel_health_url or cfg.openpanel_api_url,
                            client=http_client,
                        ),
                        True,
                    ),
                    (
                        "authentik",
                        lambda: _check_http(
                            "AUTHENTIK_ENDPOINT",
                            cfg.authentik_endpoint,
                            client=http_client,
                        ),
                        True,
                    ),
                )
                pairs = await asyncio.gather(*(_run_one(n, fn, is_async=a) for n, fn, a in specs))
        finally:
            stop.set()
            max_loop_lag_ms = await lag_task
        loop_cpu_ms = round((time.thread_time() - loop_cpu0) * 1000.0, 2)
        return dict(pairs), max_loop_lag_ms, loop_cpu_ms

    with tracer.start_as_current_span("canary.run") as run_span:
        final_checks, max_loop_lag_ms, loop_cpu_ms = asyncio.run(_gather_all())
        unconfigured = [n for n in GATING_CHECKS if final_checks[n]["status"] == UNCONFIGURED]
        failed = [n for n in GATING_CHECKS if final_checks[n]["status"] not in (PASS, UNCONFIGURED)]
        all_pass = not failed and not unconfigured
        run_span.set_attribute("canary.ok", all_pass)
        run_span.set_attribute("canary.max_loop_lag_ms", max_loop_lag_ms)
        run_span.set_attribute("canary.loop_cpu_ms", loop_cpu_ms)
        if all_pass:
            LOGGER.info("canary run ok: %d write paths passed", len(GATING_CHECKS))
        else:
            LOGGER.error(
                "canary run red: failed=%s unconfigured=%s max_loop_lag_ms=%.2f loop_cpu_ms=%.2f",
                ",".join(failed) or "-",
                ",".join(unconfigured) or "-",
                max_loop_lag_ms,
                loop_cpu_ms,
            )

    return {
        "ok": all_pass,
        "unconfigured": unconfigured,
        "failed": failed,
        "service": cfg.infra_service_id,
        "domain": cfg.canary_domain,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "gating": list(GATING_CHECKS),
        "informational": list(INFORMATIONAL_CHECKS),
        "checks": final_checks,
        "capabilities": {
            "openpanel_configured": bool(browser_env["OPENPANEL_CLIENT_ID"]),
            "openpanel_api_url_set": bool(cfg.openpanel_api_url),
            "openpanel_script_url_set": bool(browser_env["OPENPANEL_SCRIPT_URL"]),
            "browser_otel_configured": bool(browser_env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]),
            "browser_deployment_environment": (
                browser_env["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"] or None
            ),
            "browser_git_sha": browser_env["NEXT_PUBLIC_GIT_SHA"] or None,
            "llm_configured": bool(cfg.llm_api_key),
            "s3_public_endpoint_set": bool(cfg.s3_public_endpoint),
            "prefect_configured": bool(cfg.prefect_api_url),
            "schema_enum": CANARY_CAPABILITY_ENUM_NAME,
        },
    }


def _todo_health_extra() -> dict[str, Any]:
    """The facts of the slot that `/health` and `/api/health` add to the SDK body. The verdict
    of the dependencies is the SDK `status` and `checks`, which the body already holds."""
    cfg = _settings()
    return {
        "request_id": current_request_id(),
        "infra_service_id": cfg.infra_service_id,
        "domain": cfg.canary_domain,
        "environment": cfg.environment or "unknown",
        "configuration_sha256": cfg.configuration_sha256 or "unknown",
        "sdk_version": _SDK_VERSION,
        "uptime_seconds": round(time.time() - SERVER_START_TIME, 1),
        "verdicts": [
            HealthVerdict(
                name="todo_store_contract",
                ok=True,
                critical=True,
            ),
            HealthVerdict(
                name="llm_configured",
                ok=True if cfg.llm_api_key else None,
                critical=False,
            ),
        ],
    }


def _db_unavailable_response(exc: Exception) -> JSONResponse | None:
    if not (
        isinstance(exc, (_TodoStoreUnavailable, ConnectionError, TimeoutError))
        or unavailable_store(exc) == "postgres"
    ):
        return None
    scrubbed = redact(exc, extra_secrets=(CanarySettings.read(os.environ, "database_url"),))
    LOGGER.warning("Todo PostgreSQL storage unavailable: %s", scrubbed)
    return JSONResponse(
        status_code=503, content={"error": "Todo database unavailable", "detail": scrubbed}
    )


def _run_todo_db(fn: Callable[[], Response]) -> Response:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        if (resp := _db_unavailable_response(exc)) is not None:
            return resp
        raise


@asynccontextmanager
async def _canary_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await asyncio.to_thread(_close_storage_clients)


def _operation_outcome(status: int) -> str:
    """``ok``; ``rejected``: the request was wrong; ``failed``: the App could not do it."""
    if status < 400:
        return "ok"
    return "rejected" if status < 500 else "failed"


def _record_when_sent(body: Any, record: Callable[[bool], None]) -> Any:
    """``body``, then ``record(sent in full)`` in the trace of the request: a stream can fail after
    its status line says 200."""
    request_context = otel_context.get_current()

    async def sent() -> Any:
        in_full = False
        try:
            async for chunk in body:
                yield chunk
            in_full = True
        finally:
            token = otel_context.attach(request_context)
            try:
                record(in_full)
            finally:
                otel_context.detach(token)

    return sent()


def _record_operation(operation: str, outcome: str, properties: Mapping[str, Any]) -> None:
    """The metric and the log line of one thing that a user did, and, when it worked, its
    product event. All three carry the trace of the request."""
    otel_metrics.get_meter(SERVICE_TRACER_NAME).create_counter(OPERATION_METRIC, unit="1").add(
        1, {"operation": operation, "outcome": outcome}
    )
    LOGGER.info(OPERATION_LOG, operation, outcome)
    if outcome != "ok":
        return
    context = otel_trace.get_current_span().get_span_context()
    trace = {"trace_id": format(context.trace_id, "032x")} if context.is_valid else {}
    track_event(operation, {"service": _settings().canary_service_name, **trace, **properties})


class _ObservedRoute(APIRoute):
    """A route of `OPERATIONS` records itself, inside the span of its request."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handle = super().get_route_handler()
        path = self.path

        async def observed(request: Request) -> Response:
            operation = OPERATIONS.get((request.method, path))
            if operation is None:
                return await handle(request)
            try:
                response = await handle(request)
            except RequestValidationError:
                _record_operation(operation, "rejected", {})
                raise
            except StarletteHTTPException as exc:
                _record_operation(operation, _operation_outcome(exc.status_code), {})
                raise
            except Exception:
                _record_operation(operation, "failed", {})
                raise

            def record(in_full: bool = True) -> None:
                # A route that answers 200 without doing the work says so in operation_outcome.
                said = getattr(request.state, "operation_outcome", None)
                _record_operation(
                    operation,
                    (said or _operation_outcome(response.status_code)) if in_full else "failed",
                    getattr(request.state, "event_properties", {}),
                )

            if isinstance(response, StreamingResponse):
                response.body_iterator = _record_when_sent(response.body_iterator, record)
            else:
                record()
            return response

        return observed


async def _observe_account(request: Request) -> AsyncIterator[None]:
    """`_ObservedRoute` for the account routes of the SDK, which it does not build."""
    operation = OPERATIONS.get((request.method, request.url.path))
    if operation is None:
        route = request.scope.get("route")
        route_path = getattr(route, "path", "")
        if route_path and not route_path.startswith("/api/users"):
            operation = OPERATIONS.get((request.method, f"/api/users{route_path}"))
    if operation is None:
        yield
        return
    try:
        yield
    except RequestValidationError:
        _record_operation(operation, "rejected", {})
        raise
    except StarletteHTTPException as exc:
        _record_operation(operation, _operation_outcome(exc.status_code), {})
        raise
    except Exception:
        _record_operation(operation, "failed", {})
        raise
    else:
        if request.method == "PATCH":  # the list shows the name of an author
            await asyncio.to_thread(_feed_changed)
        _record_operation(operation, "ok", {})


CANARY_ENV_MANIFEST = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
fastapi_app = FastAPI(
    title="Canary Todo",
    description="Canary Service",
    docs_url="/docs",
    redoc_url=None,
    lifespan=_canary_lifespan,
)
fastapi_app.router.route_class = _ObservedRoute


def _local_only_cors() -> bool:
    """Cross-origin requests only for a local run. A deployed slot serves its page and its
    API from one origin, and the platform probes call it server to server."""
    try:
        tier = resolve_tier(_settings().environment)
    except ValueError:
        return False
    return tier in {
        EnvironmentTier.LOCAL_DEV,
        EnvironmentTier.LOCAL_TEST,
        EnvironmentTier.SANDBOX,
    }


if _local_only_cors():
    fastapi_app.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
    )
init_service(
    fastapi_app,
    name=_BOOT_CFG.canary_service_name,
    checks={name: _gating_probe(name) for name in GATING_CHECKS},
    critical_checks=CRITICAL_CHECKS,
    manifest=CANARY_ENV_MANIFEST,
    check_timeout_seconds=CHECK_DEADLINE_SECONDS,
    health_extra=_todo_health_extra,
)
fastapi_app.include_router(
    AUTH.router, prefix="/api/users", dependencies=[Depends(_observe_account, scope="function")]
)


@fastapi_app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    # The field only: `str(exc)` holds the whole input and a path of this server.
    where = ".".join(str(part) for part in first.get("loc", ()))
    return JSONResponse(
        status_code=400, content={"error": first.get("msg", "Invalid request"), "detail": where}
    )


_STATUS_LOCK = threading.Lock()
_STATUS_RUN: concurrent.futures.Future[dict[str, Any]] | None = None


def _shared_status_run() -> dict[str, Any]:
    """One run of `run_all_checks` for the requests that arrive while it runs, and no longer.

    The probe guard of `_run_sync_in_daemon_thread` answers a second simultaneous run with a red
    "previous probe thread is still blocked": two healthy requests at once would give 503. The
    followers wait for the run of the first and take its answer; the answer is not kept.
    """
    global _STATUS_RUN
    with _STATUS_LOCK:
        run = _STATUS_RUN
        leader = run is None
        if run is None:
            run = _STATUS_RUN = concurrent.futures.Future()
    if not leader:
        return run.result()
    try:
        run.set_result(run_all_checks())
    except BaseException as exc:
        run.set_exception(exc)
        raise
    finally:
        with _STATUS_LOCK:
            _STATUS_RUN = None
    return run.result()


@fastapi_app.get(
    "/api/canary/status",
    tags=["Observability"],
    response_model=CanaryStatusResponse,
    responses={503: {"model": CanaryStatusResponse}},
)
@fastapi_app.head("/api/canary/status", include_in_schema=False)
def fastapi_api_canary_status() -> Response:
    result = _shared_status_run()
    return JSONResponse(status_code=200 if result.get("ok") else 503, content=result)


@fastapi_app.get(
    "/api/todos",
    tags=["Todos"],
    response_model=list[TodoItem],
    responses={503: {"model": TodoErrorResponse}},
)
@fastapi_app.head("/api/todos", include_in_schema=False)
def fastapi_get_todos() -> Response:
    """Everyone's todos, newest first, from the Redis feed. No session needed."""
    return _run_todo_db(lambda: JSONResponse(status_code=200, content=_list_feed()))


@fastapi_app.get(
    "/api/todos/mine",
    tags=["Todos"],
    response_model=list[TodoItem],
    responses={401: {"model": TodoErrorResponse}, 503: {"model": TodoErrorResponse}},
)
def fastapi_get_my_todos(user: AuthUser = Depends(AUTH.current_user)) -> Response:
    return _run_todo_db(
        lambda: JSONResponse(status_code=200, content=_list_todos_db(owner=user.id))
    )


@fastapi_app.get(
    "/api/key/todos/{todo_id}",
    tags=["Todos"],
    response_model=TodoItem,
    responses={
        401: {"model": TodoErrorResponse},
        404: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
def fastapi_get_todo_by_api_key(
    todo_id: int, principal: Any = Depends(AUTH.current_api_key)
) -> Response:
    """Read one todo belonging to the API key owner."""

    def _do() -> Response:
        def _read(conn: Any) -> dict[str, Any] | None:
            todo = _todo_by_id(conn, todo_id)
            if todo is None or todo["author_id"] != str(principal.user.id):
                return None
            return todo

        found = _with_todo_conn(_read)
        if found is None:
            return JSONResponse(status_code=404, content={"error": "Todo not found"})
        return JSONResponse(status_code=200, content=found)

    return _run_todo_db(_do)


@fastapi_app.post(
    "/api/todos",
    tags=["Todos"],
    status_code=201,
    response_model=TodoItem,
    responses={
        400: {"model": TodoErrorResponse},
        409: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
def fastapi_create_todo(
    payload: TodoCreateRequest, request: Request, user: AuthUser = Depends(AUTH.current_user)
) -> Response:
    title = payload.title.strip() if payload.title is not None else f"Todo #{int(time.time())}"
    if not title:
        return JSONResponse(status_code=400, content={"error": "Field 'title' must not be blank"})

    completed_at = payload.completed_at or (datetime.now(UTC) if payload.completed else None)

    def _do() -> Response:
        def _insert(conn: Any) -> dict[str, Any] | Response:
            # The lock makes the creates of one account wait for each other, so the count holds.
            locked = conn.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user.id,))
            if not locked.fetchone():  # deleted since the session was read
                return JSONResponse(status_code=401, content={"error": "Unauthorized"})
            held = conn.execute(
                "SELECT count(*) FROM todos WHERE owner_id = %s", (user.id,)
            ).fetchone()
            if held and held[0] >= TODOS_PER_ACCOUNT:
                full = f"An account holds at most {TODOS_PER_ACCOUNT} todos; delete one first"
                return JSONResponse(status_code=409, content={"error": full})
            row = conn.execute(
                "INSERT INTO todos (title, completed, capability, project, due_at, completed_at, "
                "owner_id) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    title,
                    bool(payload.completed),
                    str(payload.capability),
                    payload.project,
                    payload.due_at,
                    completed_at,
                    user.id,
                ),
            ).fetchone()
            made = _todo_by_id(conn, row[0]) if row else None
            if made is None:
                raise _TodoStoreUnavailable("INSERT into todos returned no row")
            return made

        created = _with_todo_conn(_insert)
        if isinstance(created, Response):
            return created
        _feed_changed()
        request.state.event_properties = {"capability": created["capability"]}
        return JSONResponse(status_code=201, content=created)

    return _run_todo_db(_do)


@fastapi_app.patch(
    "/api/todos/{todo_id}",
    tags=["Todos"],
    response_model=TodoItem,
    responses={
        400: {"model": TodoErrorResponse},
        404: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
def fastapi_update_todo(
    todo_id: int,
    payload: TodoPatchRequest | None = Body(default=None),
    user: AuthUser = Depends(AUTH.current_user),
) -> Response:
    patch = payload or TodoPatchRequest()
    title = patch.title.strip() if patch.title is not None else None
    if patch.title is not None and not title:
        return JSONResponse(status_code=400, content={"error": "Field 'title' must not be blank"})

    def _do() -> Response:
        def _update(conn: Any) -> dict[str, Any] | Response:
            updates, params = [], []
            for col, val in (
                ("title", title),
                ("completed", patch.completed),
                ("capability", patch.capability),
            ):
                if val is not None:
                    updates.append(f"{col} = %s")
                    params.append(val)
            if patch.completed:  # a task that was done keeps the day it was done
                updates.append(
                    "completed_at = CASE WHEN completed THEN completed_at ELSE now() END"
                )
            elif patch.completed is not None:
                updates.append("completed_at = NULL")
            for col in ("project", "due_at"):
                if col in patch.model_fields_set:
                    updates.append(f"{col} = %s")
                    params.append(getattr(patch, col))
            if not updates:
                updates.append("completed = NOT completed")
                updates.append("completed_at = CASE WHEN completed THEN NULL ELSE now() END")
            params += [todo_id, user.id]
            row = conn.execute(
                f"UPDATE todos SET {', '.join(updates)} WHERE id = %s AND owner_id = %s "
                "RETURNING id",
                tuple(params),
            ).fetchone()
            if not row:
                return _not_changed(conn, todo_id)
            return _todo_by_id(conn, todo_id) or _not_changed(conn, todo_id)

        updated = _with_todo_conn(_update)
        if isinstance(updated, Response):
            return updated
        _feed_changed()
        return JSONResponse(status_code=200, content=updated)

    return _run_todo_db(_do)


@fastapi_app.delete(
    "/api/todos/{todo_id}",
    tags=["Todos"],
    response_model=TodoDeleteResponse,
    responses={404: {"model": TodoErrorResponse}, 503: {"model": TodoErrorResponse}},
)
def fastapi_delete_todo(todo_id: int, user: AuthUser = Depends(AUTH.current_user)) -> Response:
    def _do() -> Response:
        def _delete(conn: Any) -> dict[str, Any] | Response:
            before = _todo_by_id(conn, todo_id)
            row = conn.execute(
                "DELETE FROM todos WHERE id = %s AND owner_id = %s RETURNING id",
                (todo_id, user.id),
            ).fetchone()
            return before if row and before else _not_changed(conn, todo_id)

        removed = _with_todo_conn(_delete)
        if isinstance(removed, Response):
            return removed
        _feed_changed()
        return JSONResponse(
            status_code=200, content={"ok": True, "deleted_id": todo_id, "item": removed}
        )

    return _run_todo_db(_do)


def _schedule_reminder(todo_id: int, at: datetime, service: str) -> None:
    """Queue one reminder job for ``at`` (``reminders.py`` runs it). The trace of this
    request goes with it, so the delivery is part of the same trace."""
    from infra2_sdk.config import RuntimeEnvKey
    from infra2_sdk.jobs import Jobs

    cfg = _settings()
    queue = os.environ.get(RuntimeEnvKey.JOBS_QUEUE.value, "").strip() or service
    carrier: dict[str, str] = {}
    inject(carrier)
    Jobs(queue=queue, api_url=cfg.prefect_api_url).enqueue_sync(
        REMINDER_FLOW,
        {
            "todo_id": str(todo_id),
            "remind_at": at.isoformat(),
            "traceparent": carrier.get("traceparent", ""),
        },
        at=at,
    )


@fastapi_app.post(
    "/api/todos/{todo_id}/remind",
    tags=["Todos"],
    status_code=202,
    response_model=TodoItem,
    responses={
        404: {"model": TodoErrorResponse},
        502: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
def fastapi_remind_todo(
    todo_id: int,
    payload: RemindRequest | None = Body(default=None),
    user: AuthUser = Depends(AUTH.current_user),
) -> Response:
    """Ask for one message about this todo after ``seconds``."""
    cfg = _settings()
    if not cfg.prefect_api_url:
        return JSONResponse(
            status_code=503,
            content={"error": "Prefect is not configured", "detail": "prefect_unconfigured"},
        )
    at = datetime.now(UTC) + timedelta(seconds=(payload or RemindRequest()).seconds)

    def _ask(conn: Any) -> tuple[dict[str, Any], tuple[Any, ...]] | Response:
        before = conn.execute(
            "SELECT remind_at, reminded_at FROM todos WHERE id = %s AND owner_id = %s FOR UPDATE",
            (todo_id, user.id),
        ).fetchone()
        if not before:
            return _not_changed(conn, todo_id)
        conn.execute(
            "UPDATE todos SET remind_at = %s, reminded_at = NULL WHERE id = %s RETURNING id",
            (at, todo_id),
        )
        asked = _todo_by_id(conn, todo_id)
        return (asked, tuple(before)) if asked else _not_changed(conn, todo_id)

    def _put_back(before: tuple[Any, ...]) -> None:
        # Only while it still holds what this request wrote: a newer request keeps its own.
        _with_todo_conn(
            lambda conn: conn.execute(
                "UPDATE todos SET remind_at = %s, reminded_at = %s "
                "WHERE id = %s AND remind_at = %s RETURNING id",
                (*before, todo_id, at),
            )
        )

    def _do() -> Response:
        asked = _with_todo_conn(_ask)
        if isinstance(asked, Response):
            return asked
        todo, before = asked
        _feed_changed()
        try:
            _schedule_reminder(todo_id, at, cfg.canary_service_name)
        except Exception as exc:  # noqa: BLE001 - no run: the todo must not wait for this one
            _put_back(before)
            _feed_changed()
            detail = redact(exc)
            LOGGER.warning("reminder not scheduled: %s", detail)
            return JSONResponse(
                status_code=502, content={"error": "Reminder not scheduled", "detail": detail}
            )
        return JSONResponse(status_code=202, content=todo)

    return _run_todo_db(_do)


def _with_session_redis(fn: Callable[[Any, str], Response]) -> Response:
    """Run ``fn`` with a Redis client and the key prefix of the sessions of this slot."""
    cfg = _settings()
    if not cfg.redis_url:
        return JSONResponse(
            status_code=503,
            content={"error": "Redis is not configured", "detail": "redis_unconfigured"},
        )
    try:
        return fn(_get_redis(cfg.redis_url).client(), f"{cfg.redis_key_prefix}session:")
    except Exception as exc:  # noqa: BLE001
        detail = redact(exc, extra_secrets=(cfg.redis_url,))
        LOGGER.warning("Todo session store unavailable: %s", detail)
        return JSONResponse(
            status_code=503, content={"error": "Session store unavailable", "detail": detail}
        )


def _session_id(request: Request) -> str | None:
    value = request.cookies.get(SESSION_COOKIE, "")
    return value if re.fullmatch(r"[A-Za-z0-9_-]{20,64}", value) else None


def _session_response(request: Request, sid: str, view: str, *, new: bool) -> Response:
    response = JSONResponse(status_code=200, content={"view": view, "new": new})
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        SESSION_COOKIE,
        sid,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=secure,
    )
    return response


@fastapi_app.get("/api/session", tags=["Session"])
def fastapi_get_session(request: Request) -> Response:
    """The session of the cookie; without one, a new session."""

    def _do(redis: Any, prefix: str) -> Response:
        sid = _session_id(request)
        stored = redis.get(prefix + sid) if sid else None
        if stored is None:
            sid, view, new = secrets.token_urlsafe(24), "all", True
        else:
            view, new = json.loads(stored)["view"], False
        redis.setex(prefix + sid, SESSION_TTL_SECONDS, json.dumps({"view": view}))
        return _session_response(request, sid, view, new=new)

    return _with_session_redis(_do)


@fastapi_app.put("/api/session", tags=["Session"])
def fastapi_put_session(payload: SessionRequest, request: Request) -> Response:
    """Keep the view that the user chose."""
    if payload.view not in SESSION_VIEWS:
        return JSONResponse(
            status_code=400, content={"error": f"view must be one of {', '.join(SESSION_VIEWS)}"}
        )

    def _do(redis: Any, prefix: str) -> Response:
        sid = _session_id(request)
        if not sid or redis.get(prefix + sid) is None:
            return JSONResponse(status_code=404, content={"error": "No session"})
        redis.setex(prefix + sid, SESSION_TTL_SECONDS, json.dumps({"view": payload.view}))
        return _session_response(request, sid, payload.view, new=False)

    return _with_session_redis(_do)


@fastapi_app.delete("/api/session", tags=["Session"])
def fastapi_delete_session(request: Request) -> Response:
    def _do(redis: Any, prefix: str) -> Response:
        if sid := _session_id(request):
            redis.delete(prefix + sid)
        response = JSONResponse(status_code=200, content={"ended": True})
        response.delete_cookie(SESSION_COOKIE)
        return response

    return _with_session_redis(_do)


@functools.lru_cache(maxsize=4)
def _summary_agent(settings: LlmSettings, *, structured: bool, max_attempts: int) -> Any:
    """One agent for each configuration: its requests share connections."""
    output: dict[str, Any] = {"output_type": TodoSummaryOutput} if structured else {}
    return create_llm_agent(
        TODO_SUMMARY_CALL_SITE,
        role="small",
        settings=settings,
        decoding=TODO_SUMMARY_DECODING,
        instructions=(
            "Write a weekly review of a to-do list, concisely. Say what was done in the last seven "
            "days, what is overdue, and what is due in the next seven days. Report open_count, "
            "completed_count, a brief headline and the next focus."
        ),
        max_attempts=max_attempts,
        **output,
    )


def _prepare_todo_summary(
    *,
    limit: int,
    project: str | None = None,
    as_of: date | None = None,
    todos_loader: Callable[[int], list[dict[str, Any]]] | None = None,
    max_attempts: int = 3,
    usage_limits: Any | None = None,
    structured: bool = True,
) -> tuple[int, str, str, str, Any, Any] | None:
    """The input of one summary run. The last two items are the agent and its usage limit."""
    if not _settings().llm_api_key:
        return None
    from pydantic_ai.exceptions import UserError

    try:
        settings = LlmSettings.from_env(os.environ)
        model_label = settings.role_model("small")
        agent = _summary_agent(settings, structured=structured, max_attempts=max_attempts)
    except (ValueError, UserError) as exc:
        # pydantic_ai raises UserError for a model name that the provider cannot use.
        raise _LlmNotConfigured(redact(exc)) from None

    bounded = max(1, min(int(limit), 50))
    loader = todos_loader or functools.partial(_list_todos_db, project=project)
    prompt_text, count = build_prompt(
        loader(REPORT_READ_MAX), as_of=as_of or datetime.now(UTC).date(), limit=bounded
    )
    p_sha = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    from pydantic_ai import UsageLimits

    eff_limits = usage_limits or UsageLimits(
        request_limit=1,
        output_tokens_limit=1024,
        total_tokens_limit=4096,
        cost_limit=Decimal("0.05"),
    )
    return count, prompt_text, p_sha, model_label, agent, eff_limits


async def summarize_recent_todos(
    *,
    limit: int = 20,
    project: str | None = None,
    as_of: date | None = None,
    stream: bool = False,
    model_override: Any | None = None,
    todos_loader: Callable[[int], list[dict[str, Any]]] | None = None,
    max_attempts: int = 3,
    usage_limits: Any | None = None,
) -> TodoSummaryResponse:
    """The weekly review of the persisted todos through `infra2_sdk.llm.create_llm_agent`."""
    prepared = _prepare_todo_summary(
        limit=limit,
        project=project,
        as_of=as_of,
        todos_loader=todos_loader,
        max_attempts=max_attempts,
        usage_limits=usage_limits,
        structured=True,
    )
    if prepared is None:
        return TodoSummaryResponse(
            status=UNCONFIGURED,
            decoding_version=TODO_SUMMARY_DECODING.decoding_version,
            detail="Missing LLM_API_KEY",
        )
    count, prompt_text, p_sha, model_label, agent, limits = prepared
    run_kw: dict[str, Any] = {"usage_limits": limits, "model": model_override}
    s_sha = hashlib.sha256(
        json.dumps(
            TodoSummaryOutput.model_json_schema(), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    r_sha = hashlib.sha256(
        json.dumps(
            {
                "model": model_label,
                "prompt": p_sha,
                "schema": s_sha,
                "decoding": TODO_SUMMARY_DECODING.model_dump(exclude_none=True),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    with bind_log_context(
        **{
            "infra.llm.call_site": TODO_SUMMARY_CALL_SITE,
            "infra.llm.decoding_version": TODO_SUMMARY_DECODING.decoding_version,
            "infra.llm.prompt_sha256": p_sha,
        }
    ):
        if stream:
            async with agent.run_stream(prompt_text, **run_kw) as stream_res:
                summary_out, usage = await stream_res.get_output(), stream_res.usage
        else:
            run_res = await agent.run(prompt_text, **run_kw)
            summary_out, usage = run_res.output, run_res.usage
        LOGGER.info("todo summary ok: todos=%d stream=%s model=%s", count, stream, model_label)

    return TodoSummaryResponse(
        status=PASS,
        summary=summary_out,
        todo_count=count,
        model=model_label,
        decoding_version=TODO_SUMMARY_DECODING.decoding_version,
        prompt_sha256=p_sha,
        request_sha256=r_sha,
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        detail=f"summarized {count} todo item(s)",
    )


@fastapi_app.post(
    "/api/todos/summary",
    tags=["Todos"],
    response_model=TodoSummaryResponse,
    responses={
        429: {"model": TodoErrorResponse},
        502: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
async def fastapi_summarize_todos(
    request: Request,
    payload: TodoSummaryRequest | None = Body(default=None),
    user: AuthUser = Depends(AUTH.current_user),
) -> Response:
    allowed, retry_after = _summary_user_limiter().hit(str(user.id))
    if allowed:  # a refused account takes nothing from the budget of the others
        allowed, retry_after = SUMMARY_RATE_LIMIT.acquire()
    if not allowed:
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            content={
                "error": "Summary rate limit exceeded",
                "detail": "rate_limited",
                "request_id": current_request_id(),
            },
        )
    req = payload or TodoSummaryRequest()
    own = functools.partial(_list_todos_db, project=req.project, owner=user.id)
    if req.stream:
        return await _stream_todos_summary_sse(
            limit=req.limit,
            project=req.project,
            as_of=req.as_of,
            todos_loader=own,
            on_failure=lambda: setattr(request.state, "operation_outcome", "failed"),
        )
    try:
        res = await summarize_recent_todos(
            limit=req.limit,
            project=req.project,
            as_of=req.as_of,
            stream=req.stream,
            todos_loader=own,
        )
    except Exception as exc:  # noqa: BLE001
        return _summary_error_response(exc)
    if res.status != PASS:  # no model: 200 for the caller, and no report was made
        request.state.operation_outcome = "failed"
    return JSONResponse(status_code=200, content=res.model_dump(mode="json"))


def _summary_error(exc: BaseException) -> tuple[int, str, str]:
    """Map a failed summary to an HTTP status, an error title and a safe detail.

    429: a usage limit. 503: a later request can pass, or the LLM is not configured.
    502: the provider refused the request, or the application failed.
    """
    from pydantic_ai.capabilities import TRANSIENT_MODEL_ERRORS
    from pydantic_ai.exceptions import ModelAPIError, UsageLimitExceeded

    if isinstance(exc, UsageLimitExceeded):
        return 429, "LLM usage limit exceeded", type(exc).__name__
    if isinstance(exc, _LlmNotConfigured):
        return 503, "LLM is not configured", str(exc)
    status = 503 if isinstance(exc, TRANSIENT_MODEL_ERRORS) else 502
    # Only the SDK removes the provider text, and only from a `ModelAPIError`.
    detail = str(exc) if isinstance(exc, ModelAPIError) else type(exc).__name__
    return status, "LLM summary failed", detail


def _summary_error_response(exc: Exception) -> Response:
    if (db_resp := _db_unavailable_response(exc)) is not None:
        return db_resp
    status, error, detail = _summary_error(exc)
    LOGGER.warning("todo summary failed: %s", detail)
    retry_after = getattr(exc, "retry_after", None)
    headers = None if retry_after is None else {"Retry-After": str(math.ceil(retry_after))}
    return JSONResponse(
        status_code=status, content={"error": error, "detail": detail}, headers=headers
    )


async def _stream_todos_summary_sse(
    *,
    limit: int = 20,
    project: str | None = None,
    as_of: date | None = None,
    todos_loader: Callable[[int], list[dict[str, Any]]] | None = None,
    on_failure: Callable[[], None] | None = None,
) -> Response:
    def _failed(exc: BaseException) -> tuple[int, str, str]:
        if on_failure is not None:
            on_failure()
        return _summary_error(exc)

    try:
        prepared = _prepare_todo_summary(
            limit=limit,
            project=project,
            as_of=as_of,
            todos_loader=todos_loader,
            structured=False,
        )
    except Exception as exc:  # noqa: BLE001
        return _summary_error_response(exc)
    if prepared is None:
        return JSONResponse(
            status_code=503,
            content={"error": "LLM stream unavailable", "detail": "Missing LLM_API_KEY"},
        )
    count, prompt_text, p_sha, model_label, agent, limits = prepared
    usage_out: dict[str, int] = {}
    return await sse_response(
        stream_text(agent, prompt_text, usage_limits=limits, usage_out=usage_out),
        meta={
            "model": model_label,
            "todo_count": count,
            "decoding_version": TODO_SUMMARY_DECODING.decoding_version,
            "prompt_sha256": p_sha,
        },
        done=usage_out,
        on_error=_failed,
    )


def _s3_unconfigured_response(cfg: CanarySettings) -> JSONResponse | None:
    if cfg.s3_endpoint and cfg.s3_bucket and cfg.s3_access_key and cfg.s3_secret_key:
        return None
    return JSONResponse(
        status_code=503, content={"error": "S3 is not configured", "detail": "s3_unconfigured"}
    )


async def _set_avatar_async(user_id: uuid.UUID, key: str | None) -> str | None:
    """Name the new avatar of a user via the SQLAlchemy session. Returns the replaced key."""
    raw = CanarySettings.read(os.environ, "database_url").strip()
    if not raw:
        raise _TodoStoreUnavailable("Missing PostgreSQL todo storage configuration")
    try:
        pg = _get_postgres(raw)
    except ValueError as exc:
        raise _TodoStoreUnavailable(redact(exc, extra_secrets=(raw,))) from None
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    try:
        async with pg.async_session() as session, session.begin():
            lock_clause = " FOR UPDATE" if session.get_bind().dialect.name == "postgresql" else ""
            row = (
                await session.execute(
                    text(f"SELECT avatar_key FROM users WHERE id = :user_id{lock_clause}"),
                    {"user_id": str(user_id)},
                )
            ).first()
            await session.execute(
                text("UPDATE users SET avatar_key = :key WHERE id = :user_id"),
                {"key": key, "user_id": str(user_id)},
            )
    except SQLAlchemyError as exc:
        raise _TodoStoreUnavailable(redact(exc, extra_secrets=(raw,))) from None
    return row[0] if row else None


def _avatar_key(user_id: uuid.UUID) -> str | None:
    def _query(conn: Any) -> str | None:
        row = conn.execute("SELECT avatar_key FROM users WHERE id = %s", (user_id,)).fetchone()
        return row[0] if row else None

    return _with_todo_conn(_query)


async def _avatar_key_async(user_id: uuid.UUID) -> str | None:
    raw = CanarySettings.read(os.environ, "database_url").strip()
    if not raw:
        raise _TodoStoreUnavailable("Missing PostgreSQL todo storage configuration")
    try:
        pg = _get_postgres(raw)
    except ValueError as exc:
        raise _TodoStoreUnavailable(redact(exc, extra_secrets=(raw,))) from None
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    try:
        async with pg.async_session() as session:
            result = await session.execute(
                text("SELECT avatar_key FROM users WHERE id = :user_id"),
                {"user_id": str(user_id)},
            )
            row = result.first()
    except SQLAlchemyError as exc:
        raise _TodoStoreUnavailable(redact(exc, extra_secrets=(raw,))) from None
    return row[0] if row else None


def _delete_object(cfg: CanarySettings, key: str | None) -> None:
    """Remove a replaced picture. One that stays costs space only, so a failure is a warning."""
    if not key or _s3_unconfigured_response(cfg) is not None:
        return
    try:
        with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
            s3.client().delete_object(Bucket=s3.bucket, Key=f"{cfg.s3_key_prefix}{key}")
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("old avatar not removed: %s", type(exc).__name__)


def _s3_unavailable(cfg: CanarySettings, exc: Exception) -> JSONResponse:
    LOGGER.warning(
        "Object store unavailable: %s", redact(exc, extra_secrets=(cfg.s3_secret_key or "",))
    )
    return JSONResponse(
        status_code=503, content={"error": "Object store unavailable", "detail": "s3_unavailable"}
    )


def _avatar_not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "No avatar", "detail": "not_found"})


@fastapi_app.put(
    "/api/users/me/avatar",
    tags=["Users"],
    responses={400: {"model": TodoErrorResponse}, 413: {"model": TodoErrorResponse}},
)
async def fastapi_put_avatar(
    request: Request, user: AuthUser = Depends(AUTH.current_user)
) -> Response:
    """Keep the raw body, a PNG, JPEG or WebP picture, as the avatar of the signed-in user."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in AVATAR_TYPES:
        return JSONResponse(
            status_code=415,
            content={"error": "Only PNG, JPEG or WebP", "detail": "unsupported_media_type"},
        )
    body = bytearray()
    async for chunk in request.stream():  # stop at the limit, whatever Content-Length says
        body += chunk
        if len(body) > AVATAR_MAX_BYTES:
            return JSONResponse(
                status_code=413, content={"error": "Picture is too large", "detail": "too_large"}
            )
    start, suffix = AVATAR_TYPES[content_type]
    if not body.startswith(start) or (suffix == "webp" and body[8:12] != b"WEBP"):
        return JSONResponse(
            status_code=400,
            content={"error": "Not a picture of that type", "detail": "invalid_image"},
        )
    cfg = _settings()
    if (unconfigured := _s3_unconfigured_response(cfg)) is not None:
        return unconfigured
    key = f"{AVATAR_PREFIX}{user.id}/{secrets.token_hex(8)}.{suffix}"

    try:
        with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
            await s3.aput_bytes(
                f"{cfg.s3_key_prefix}{key}",
                bytes(body),
                content_type=content_type,
            )
    except S3UnavailableError as exc:
        return _s3_unavailable(cfg, exc)

    try:
        old_key = await _set_avatar_async(user.id, key)
    except Exception as exc:  # noqa: BLE001
        if (resp := _db_unavailable_response(exc)) is not None:
            return resp
        raise
    await asyncio.to_thread(_delete_object, cfg, old_key)
    await asyncio.to_thread(_feed_changed)
    return JSONResponse(status_code=200, content={"avatar": _avatar_url(user.id, key)})


@fastapi_app.get("/api/users/me/avatar", tags=["Users"])
def fastapi_get_my_avatar(user: AuthUser = Depends(AUTH.current_user)) -> Response:
    """The address of the avatar of the signed-in user, or null."""
    return _run_todo_db(
        lambda: JSONResponse(
            status_code=200, content={"avatar": _avatar_url(user.id, _avatar_key(user.id))}
        )
    )


@fastapi_app.delete("/api/users/me/avatar", tags=["Users"])
async def fastapi_delete_avatar(user: AuthUser = Depends(AUTH.current_user)) -> Response:
    try:
        old_key = await _set_avatar_async(user.id, None)
    except Exception as exc:  # noqa: BLE001
        if (resp := _db_unavailable_response(exc)) is not None:
            return resp
        raise
    await asyncio.to_thread(_delete_object, _settings(), old_key)
    await asyncio.to_thread(_feed_changed)
    return JSONResponse(status_code=200, content={"avatar": None})


@fastapi_app.get("/api/users/{user_id}/avatar", tags=["Users"])
async def fastapi_get_avatar(user_id: uuid.UUID) -> Response:
    """The avatar of one user, through the App: the object store need not be reachable."""
    cfg = _settings()
    if (unconfigured := _s3_unconfigured_response(cfg)) is not None:
        return unconfigured
    try:
        key = await _avatar_key_async(user_id)
    except Exception as exc:  # noqa: BLE001
        if (resp := _db_unavailable_response(exc)) is not None:
            return resp
        raise
    if not key:
        return _avatar_not_found()
    try:
        with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
            body = await s3.aget_bytes(f"{cfg.s3_key_prefix}{key}")
    except S3NotFoundError:
        return _avatar_not_found()
    except S3UnavailableError as exc:
        return _s3_unavailable(cfg, exc)
    suffix = key.rsplit(".", 1)[-1]
    media = next(media for media, (_, known) in AVATAR_TYPES.items() if known == suffix)
    return Response(
        content=body,
        media_type=media,
        # The address names the picture (`v`). Five minutes: a removed picture goes soon.
        headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@fastapi_app.get("/api/users/{user_id}/avatar/link", tags=["Users"])
def fastapi_link_avatar(
    user_id: uuid.UUID, _user: AuthUser = Depends(AUTH.current_user)
) -> Response:
    """A short-lived signed URL of the object store for one avatar. It names the store's address
    and access key id, so it is for a signed-in user."""
    cfg = _settings()
    if (unconfigured := _s3_unconfigured_response(cfg)) is not None:
        return unconfigured

    def _do() -> Response:
        if not (key := _avatar_key(user_id)):
            return _avatar_not_found()
        with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
            url = s3.presign_get(
                f"{cfg.s3_key_prefix}{key}", expires_in=300, public=bool(cfg.s3_public_endpoint)
            )
        return JSONResponse(status_code=200, content={"url": url, "expires_in": 300})

    return _run_todo_db(_do)


def _extract_auth_identity(headers: Mapping[str, str]) -> dict[str, Any]:
    """Extract SSO identity from Authentik forward-auth or Cloudflare Access headers."""
    ak_username = headers.get("X-authentik-username", "").strip()
    if ak_username:
        groups = [g.strip() for g in headers.get("X-authentik-groups", "").split(",") if g.strip()]
        return {
            "authenticated": True,
            "username": ak_username,
            "name": headers.get("X-authentik-name", "").strip() or None,
            "email": headers.get("X-authentik-email", "").strip() or None,
            "groups": groups,
        }
    cf_email = headers.get("Cf-Access-Authenticated-User-Email", "").strip()
    if cf_email:
        return {
            "authenticated": True,
            "username": cf_email,
            "name": None,
            "email": cf_email,
            "groups": [],
        }
    cf_client_id = headers.get("Cf-Access-Client-Id", "").strip()
    cf_jwt = headers.get("Cf-Access-Jwt-Assertion", "").strip()
    if cf_client_id or cf_jwt:
        return {
            "authenticated": True,
            "username": cf_client_id or "cf-access-service-token",
            "name": None,
            "email": None,
            "groups": [],
        }
    return {
        "authenticated": False,
        "username": None,
        "name": None,
        "email": None,
        "groups": [],
    }


@fastapi_app.get("/api/auth/me", tags=["Auth"], response_model=AuthMeResponse)
@fastapi_app.head("/api/auth/me", include_in_schema=False)
def fastapi_auth_me(request: Request) -> Response:
    return JSONResponse(status_code=200, content=_extract_auth_identity(request.headers))


def _openpanel_init_script(cfg: CanarySettings) -> str:
    browser_env = browser_telemetry_env()
    return render_openpanel_script(
        client_id=browser_env["OPENPANEL_CLIENT_ID"],
        api_url=cfg.openpanel_api_url,
        script_url=browser_env["OPENPANEL_SCRIPT_URL"],
        environment=browser_env["OPENPANEL_ENVIRONMENT"] or cfg.environment.strip(),
        service=cfg.canary_service_name,
    )


def _browser_otel_init_script(cfg: CanarySettings, resolved_sha: str) -> str:
    browser_env = browser_telemetry_env()
    return render_browser_otel_script(
        endpoint=browser_env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"],
        service=cfg.canary_service_name,
        environment=browser_env["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"] or cfg.environment.strip(),
        git_sha=browser_env["NEXT_PUBLIC_GIT_SHA"] or resolved_sha,
    )


@fastapi_app.get("/", tags=["UI"], response_class=HTMLResponse)
@fastapi_app.head("/", include_in_schema=False)
@fastapi_app.get("/index.html", include_in_schema=False, response_class=HTMLResponse)
@fastapi_app.head("/index.html", include_in_schema=False)
def fastapi_ui_index(request: Request) -> HTMLResponse:
    cfg = _settings()
    identity = _extract_auth_identity(request.headers)
    user_display = identity["name"] or identity["username"]
    badge = f"SSO: {html.escape(user_display)}" if identity["authenticated"] else "Direct mode"
    resolved_sha = getattr(fastapi_app.state, "service_release", {}).get("git_sha", "unknown")
    sha = resolved_sha[:7] if resolved_sha != "unknown" else "unknown"
    return HTMLResponse(
        content=HTML_TEMPLATE.replace("${GIT_COMMIT_SHA}", sha)
        .replace("${AUTH_BADGE}", badge)
        .replace("${CANARY_DOMAIN}", cfg.canary_domain)
        .replace("${OPENPANEL_INIT_SCRIPT}", _openpanel_init_script(cfg))
        .replace("${BROWSER_OTEL_INIT_SCRIPT}", _browser_otel_init_script(cfg, sha)),
        status_code=200,
    )


app = fastapi_app


def validate_startup_environment(environ: Mapping[str, str] | None = None) -> None:
    """Fail closed at startup when any required variable in CanarySettings is missing."""
    assert_env(CANARY_ENV_MANIFEST, environ=environ)


def main() -> None:
    validate_startup_environment()
    LOGGER.info("Canary Todo starting")
    serve(fastapi_app)


if __name__ == "__main__":  # pragma: no cover
    main()
