"""Email and password accounts for a FastAPI App: FastAPI Users on the App's Postgres and Redis.

FastAPI Users does the passwords, the sessions, the routes and, with its SQLAlchemy adapter, the
``users`` table. This module gives it what an App has (the address of its Postgres, its Redis) and
adds what the library does not have: a change of the password that asks for the old one, the end of
every session of an account, a limit on sign-in and sign-up attempts, a sign-up policy, a check
that a request which changes data comes from the App's own page, and a command for the operator.
`docs/auth.md` states the table and the routes.
"""

import argparse
import asyncio
import contextlib
import contextvars
import functools
import getpass
import hashlib
import hmac
import importlib
import importlib.util
import logging
import math
import os
import secrets
import sys
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, StrictInt

from infra2_sdk._core import (
    ContractModel,
    ProbeResult,
    RuntimeEnvKey,
    missing_shared_env_requirements,
    redact_value,
    require_optional,
    validate_http_url,
)
from infra2_sdk.http import KeyedRateLimiter
from infra2_sdk.storage import Postgres, Redis, unavailable_store

__all__ = ("Auth", "AuthUser")

_LOGGER = logging.getLogger("infra2_sdk.auth")
_READS = frozenset({"GET", "HEAD", "OPTIONS"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
_PASSWORD_MIN, _PASSWORD_MAX = 8, 128
_NAME_MAX = 40
_API_KEY_PREFIX = "i2k_"
_API_KEY_DISPLAY_CHARS = 8
_API_KEY_NAME_MAX = 80
_API_KEY_SCOPE_MAX = 256
# A password hash is slow on purpose and takes 64 MiB: this many run at once.
_HASH_THREADS = 2
_REGISTRATION = ("open", "first", "closed")
_OAUTH_PROVIDERS = ("google", "github")
_UNUSABLE_OAUTH_PASSWORD = "!oauth"
_PASSWORDLESS_DETAIL = (
    "No password is set on this account; use password reset mail to set one first"
)
# The Postgres advisory lock that makes "the first account only" hold for two requests at once.
_FIRST_ACCOUNT_LOCK = 0x61757468


class AuthUser(ContractModel):
    """One account. ``email`` is private: show other users ``display_name``."""

    id: uuid.UUID
    email: str
    hashed_password: str = Field(repr=False)
    is_active: bool
    is_superuser: bool
    is_verified: bool
    display_name: str


class _ApiKeyPrincipal(ContractModel):
    """An authenticated personal API key: owning account, key identity, and opaque scope."""

    user: AuthUser
    scope: str | None = None
    key_id: uuid.UUID
    name: str


class _AuthMetadata:
    """Descriptor exposing the SDK ``MetaData`` on both ``Auth`` and its instances."""

    def __get__(self, obj: Any, objtype: type | None = None) -> Any:
        return _tables()[0].metadata


class Auth:
    """The accounts of one App. Include ``router``; guard a route with ``current_user``.

    Each address is a function that is called when a request needs it, so an App can be built
    before its environment is read. An empty address answers 503.

    - ``router``: ``POST /register``, ``POST /login``, ``POST /logout``, ``POST /bearer/login``,
      ``POST /bearer/logout``, ``POST /logout-all``, ``GET /me``, ``PATCH /me`` (``display_name``
      only), ``POST /me/password``, ``DELETE /me``, ``POST /api-keys``, ``GET /api-keys``, and
      ``DELETE /api-keys/{key_id}``. On startup, when a database is configured, it checks that
      ``users``, ``api_keys``, and ``oauth_accounts`` tables exist and raises ``RuntimeError``
      naming any missing table.
      When ``APP_PUBLIC_URL``, ``AUTH_TOKEN_SECRET``, and a mail channel in ``NOTIFY_URLS`` (or
      ``notify``) are all set, ``router`` also mounts ``POST /forgot-password``,
      ``POST /reset-password``, ``POST /request-verify-token``, and ``POST /verify``, and
      ``POST /register`` sends a verification mail.
      When a provider's client id and secret (``GOOGLE_OAUTH_CLIENT_ID`` /
      ``GOOGLE_OAUTH_CLIENT_SECRET`` or ``GITHUB_OAUTH_CLIENT_ID`` /
      ``GITHUB_OAUTH_CLIENT_SECRET``), ``APP_PUBLIC_URL``, and ``AUTH_TOKEN_SECRET`` are all set,
      ``router`` also mounts ``GET /oauth/<provider>/authorize`` and
      ``GET /oauth/<provider>/callback`` (redirecting to ``APP_PUBLIC_URL`` +
      ``oauth_landing_path`` with a session cookie, storing no provider tokens, and refusing email
      collisions with existing accounts).
    - ``current_user``: a dependency that gives the signed-in ``AuthUser`` from the session
      cookie or an ``Authorization: Bearer`` token (never falling back to the cookie when a
      ``Bearer`` header is present). It answers 401 without a session, and 403 to a cookie-backed
      request that changes data and names another origin; ``Bearer`` requests skip the origin check.
      Personal API keys (``i2k_...``) are always refused by ``current_user``.
    - ``current_api_key``: a dependency that validates an ``Authorization: Bearer i2k_...``
      personal API key and returns an object with ``user``, ``scope``, ``key_id`` and ``name``.
    - ``cookie_name``: the session cookie. It is ``Secure`` and ``HttpOnly``.
    - ``library``: the ``FastAPIUsers`` object, for the routers of the library that ``router``
      does not include, such as the reset of a forgotten password.
    - ``metadata``: the SQLAlchemy ``MetaData`` holding the SDK ``users``, ``api_keys``, and
      ``oauth_accounts`` tables (accessible on both ``Auth.metadata`` and instances) so an App
      generates migrations from the SDK's own models.
    - ``from_env(...)``: builds an ``Auth`` wired to ``Postgres.from_env()`` and
      ``Redis.from_env()`` (using ``REDIS_URL`` and ``key_prefix``).
    - ``probe()``: checks both PostgreSQL and Redis and returns a combined ``ProbeResult``.

    ``registration`` is who may sign up: anyone (``open``), only while there is no account
    (``first``), or nobody (``closed``). ``login_limit`` counts attempts for one email from one
    client address, ``account_login_limit`` counts attempts for one email across all client
    addresses (or ``None`` to turn it off), ``register_limit`` for one client address, in the
    notation of the ``limits`` package. ``client_address`` names the caller; the default is the
    peer of the connection, which behind a proxy is the proxy unless uvicorn is told to trust it.
    ``hooks`` is a class with methods of the library's ``UserManager``, such as
    ``on_before_delete``.
    """

    metadata = _AuthMetadata()

    def __init__(
        self,
        *,
        postgres: Postgres | Callable[[], Postgres | None] | None = None,
        database_url: Callable[[], str] | None = None,
        redis_url: Callable[[], str],
        key_prefix: Callable[[], str],
        session_seconds: int = 7 * 24 * 3600,
        cookie_name: str = "session",
        registration: str = "open",
        login_limit: str = "10/5minutes",
        account_login_limit: str | None = "30/5minutes",
        register_limit: str = "20/hour",
        client_address: Callable[[Any], str] | None = None,
        hooks: type | None = None,
        public_url: str | Callable[[], str] | None = None,
        token_secret: str | Callable[[], str] | None = None,
        notify: Any | Callable[[], Any | None] | None = None,
        mail_tag: str = "mail",
        mail_dispatch: Callable[[str, uuid.UUID], Awaitable[None]] | None = None,
        mail_limit: str = "5/hour",
        token_ttl_seconds: int = 3600,
        reset_path: str = "/reset-password",
        verify_path: str = "/verify-email",
        require_verified: bool = False,
        google_client_id: str | Callable[[], str] | None = None,
        google_client_secret: str | Callable[[], str] | None = None,
        github_client_id: str | Callable[[], str] | None = None,
        github_client_secret: str | Callable[[], str] | None = None,
        oauth_landing_path: str = "/",
        oauth_provider_urls: Mapping[str, str | tuple[str, str]] | None = None,
    ) -> None:
        if postgres is None and database_url is None:
            raise ValueError("pass postgres or database_url")
        if registration not in _REGISTRATION:
            raise ValueError(f"registration is one of {', '.join(_REGISTRATION)}")
        self.cookie_name = cookie_name
        self._postgres_source = postgres
        self._database_url_source = database_url
        self._redis_url_source = redis_url
        self._key_prefix_source = key_prefix
        (
            self.router,
            self.current_user,
            self.current_api_key,
            self.library,
            self._manage,
            self._send_account_mail,
        ) = _build(
            postgres=postgres,
            database_url=database_url,
            redis_url=redis_url,
            key_prefix=key_prefix,
            session_seconds=session_seconds,
            cookie_name=cookie_name,
            registration=registration,
            login_limit=login_limit,
            account_login_limit=account_login_limit,
            register_limit=register_limit,
            client_address=client_address or _peer,
            hooks=hooks,
            public_url=public_url,
            token_secret=token_secret,
            notify=notify,
            mail_tag=mail_tag,
            mail_dispatch=mail_dispatch,
            mail_limit=mail_limit,
            token_ttl_seconds=token_ttl_seconds,
            reset_path=reset_path,
            verify_path=verify_path,
            require_verified=require_verified,
            google_client_id=google_client_id,
            google_client_secret=google_client_secret,
            github_client_id=github_client_id,
            github_client_secret=github_client_secret,
            oauth_landing_path=oauth_landing_path,
            oauth_provider_urls=oauth_provider_urls,
        )

    async def send_account_mail(self, kind: str, user_id: uuid.UUID) -> None:
        """Mint a single-use token in Redis and send a ``reset`` or ``verify`` mail."""
        await self._send_account_mail(kind, user_id)

    @classmethod
    def from_env(
        cls,
        *,
        key_prefix: str | Callable[[], str] = "auth:",
        postgres: Postgres | Callable[[], Postgres | None] | None = None,
        environ: Any = None,
        **kwargs: Any,
    ) -> "Auth":
        """Build an ``Auth`` wired to ``Postgres.from_env()`` and ``Redis.from_env()``."""
        env = os.environ if environ is None else environ
        if missing_auth := missing_shared_env_requirements(env, groups=("auth",)):
            _LOGGER.warning(
                "auth OAuth configuration incomplete; skipping half-configured provider routes "
                "(missing: %s)",
                ", ".join(missing_auth),
            )
        prefix_fn = key_prefix if callable(key_prefix) else (lambda: key_prefix)
        db_source: Postgres | Callable[[], Postgres | None]
        if postgres is not None:
            db_source = postgres
        else:

            def _env_pg() -> Postgres:
                return Postgres.from_env(environ)

            db_source = _env_pg

        def _env_redis_url() -> str:
            return Redis.from_env(environ).url

        return cls(
            postgres=db_source,
            redis_url=_env_redis_url,
            key_prefix=prefix_fn,
            **kwargs,
        )

    def probe(self, *, name: str = "auth") -> ProbeResult:
        """Check both PostgreSQL and Redis backing stores and return a redacted ``ProbeResult``."""
        start = time.monotonic()
        failures: list[str] = []
        pg: Postgres | None = None
        raw_db = ""
        try:
            if self._postgres_source is not None:
                pg = (
                    self._postgres_source()
                    if callable(self._postgres_source)
                    else self._postgres_source
                )
            elif self._database_url_source is not None:
                raw_db = self._database_url_source().strip()
                pg = Postgres(url=raw_db) if raw_db else None
        except Exception as exc:  # noqa: BLE001
            failures.append(f"postgres: {redact_value(exc, extra_secrets=(raw_db,))}")
            pg = None
        if pg is None and not failures:
            failures.append("postgres: not configured")
        elif pg is not None:
            pg_res = pg.probe(name="postgres")
            if not pg_res.ok:
                failures.append(f"postgres: {pg_res.detail}")

        rd: Redis | None = None
        raw_redis = ""
        try:
            raw_redis = self._redis_url_source().strip()
            rd = (
                Redis(url=raw_redis, connect_timeout=2.0, socket_timeout=2.0) if raw_redis else None
            )
        except Exception as exc:  # noqa: BLE001
            failures.append(f"redis: {redact_value(exc, extra_secrets=(raw_redis,))}")
            rd = None
        if rd is None and not any(item.startswith("redis:") for item in failures):
            failures.append("redis: not configured")
        elif rd is not None:
            try:
                rd_res = rd.probe(name="redis", pooled=False)
            finally:
                rd.close()
            if not rd_res.ok:
                failures.append(f"redis: {rd_res.detail}")

        duration_ms = round((time.monotonic() - start) * 1000.0, 2)
        if failures:
            return ProbeResult(
                name=name,
                ok=False,
                detail="; ".join(failures),
                duration_ms=duration_ms,
            )
        return ProbeResult(name=name, ok=True, detail="ok", duration_ms=duration_ms)


def _peer(request: Any) -> str:
    return request.client.host if request.client else ""


def _event(name: str, user_id: uuid.UUID | None = None) -> None:
    """One line for each thing that happens to an account. It names no email and no address."""
    _LOGGER.info("auth event=%s user=%s", name, user_id or "-")


def _clean_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= _NAME_MAX or not name.isprintable():
        raise ValueError(f"display_name is 1 to {_NAME_MAX} printable characters")
    return name


_Name = Annotated[str, AfterValidator(_clean_name)]


def _clean_api_key_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= _API_KEY_NAME_MAX or not name.isprintable():
        raise ValueError(f"name is 1 to {_API_KEY_NAME_MAX} printable characters")
    return name


def _clean_api_key_scope(value: str | None) -> str | None:
    if value is None:
        return None
    scope = value.strip()
    if not scope:
        return None
    if len(scope) > _API_KEY_SCOPE_MAX or not _is_text(scope) or not scope.isprintable():
        raise ValueError(f"scope is at most {_API_KEY_SCOPE_MAX} printable characters")
    return scope


_ApiKeyName = Annotated[str, AfterValidator(_clean_api_key_name)]
_ApiKeyScope = Annotated[str | None, AfterValidator(_clean_api_key_scope)]


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _is_text(value: str) -> bool:
    """A lone surrogate comes through JSON or a form, and no store or hash takes it."""
    return not any("\ud800" <= char <= "\udfff" for char in value)


def _mark(user: Any) -> str:
    """Changes with the password. A session holds it, so a change ends every earlier session."""
    return hashlib.sha256(user.hashed_password.encode()).hexdigest()[:32]


def _clean_public_url(value: str) -> str:
    """Validate and normalize ``APP_PUBLIC_URL``; empty means account mails are off."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("public_url must be an http or https URL without whitespace")
    parts = urlsplit(cleaned)
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("public_url must be an http or https URL without query or fragment")
    return cleaned.rstrip("/")


def _clean_route_path(value: str, *, name: str) -> str:
    """Validate a path appended to ``APP_PUBLIC_URL`` in account mail links."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        raise ValueError(f"{name} must start with a single '/'")
    if "\\" in value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError(f"{name} must not contain whitespace, control characters, or '\\'")
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        raise ValueError(f"{name} must be a path only without scheme, host, query, or fragment")
    return value


def _token_digest(secret: str, kind: str, token: str) -> str:
    """HMAC-SHA256 digest of a reset/verify token with domain separation by ``kind``."""
    return hmac.new(
        secret.encode("utf-8"),
        f"{kind}:{token}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _email_digest(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8", "surrogatepass")).hexdigest()


def _derive_library_secret(secret: str, purpose: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), purpose, hashlib.sha256).hexdigest()


def _rate(value: str) -> Any:
    """One limit, such as ``10/5minutes``: ``limits`` would drop all but the first of several."""
    rates = require_optional("limits", extra="auth").parse_many(value)
    if len(rates) != 1:
        raise ValueError(f"a limit is one rate, such as 10/5minutes, not {value!r}")
    return rates[0]


def _clean_oauth_display_name(raw: str | None, email: str) -> str:
    """Derive a valid ``users.display_name`` from a provider name or email local-part."""
    for candidate in (raw or "", email.split("@", 1)[0]):
        cleaned = "".join(ch for ch in candidate if _is_text(ch) and ch.isprintable()).strip()
        cleaned = " ".join(cleaned.split())
        if cleaned:
            truncated = cleaned[:_NAME_MAX].strip()
            if truncated:
                return truncated
    return "User"


@functools.lru_cache(maxsize=1)
def _tables() -> tuple[Any, Any, Any]:
    """The ORM models for ``users``, ``api_keys``, and ``oauth_accounts`` on one base."""
    library = require_optional("fastapi_users.db", extra="auth")
    generics = require_optional("fastapi_users_db_sqlalchemy.generics", extra="auth")
    orm = require_optional("sqlalchemy.orm", extra="auth")
    sql = require_optional("sqlalchemy", extra="auth")

    class Base(orm.DeclarativeBase):
        pass

    class Account(library.SQLAlchemyBaseUserTableUUID, Base):
        __tablename__ = "users"
        email: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        hashed_password: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        is_active: orm.Mapped[bool] = orm.mapped_column(
            sql.Boolean, nullable=False, default=True, server_default=sql.text("true")
        )
        is_superuser: orm.Mapped[bool] = orm.mapped_column(
            sql.Boolean, nullable=False, default=False, server_default=sql.text("false")
        )
        is_verified: orm.Mapped[bool] = orm.mapped_column(
            sql.Boolean, nullable=False, default=False, server_default=sql.text("false")
        )
        display_name: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)

    sql.Index("ix_users_email_lower", sql.func.lower(Account.__table__.c.email), unique=True)

    class ApiKey(Base):
        __tablename__ = "api_keys"

        id: orm.Mapped[uuid.UUID] = orm.mapped_column(
            generics.GUID, primary_key=True, default=uuid.uuid4
        )
        user_id: orm.Mapped[uuid.UUID] = orm.mapped_column(
            generics.GUID,
            sql.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
        name: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        prefix: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        key_hash: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        scope: orm.Mapped[str | None] = orm.mapped_column(sql.Text, nullable=True)
        expires_at: orm.Mapped[datetime | None] = orm.mapped_column(
            sql.DateTime(timezone=True), nullable=True
        )
        created_at: orm.Mapped[datetime] = orm.mapped_column(
            sql.DateTime(timezone=True),
            nullable=False,
            default=lambda: datetime.now(UTC),
            server_default=sql.func.now(),
        )
        revoked_at: orm.Mapped[datetime | None] = orm.mapped_column(
            sql.DateTime(timezone=True), nullable=True
        )

    sql.Index("ix_api_keys_key_hash", ApiKey.__table__.c.key_hash, unique=True)

    class OAuthAccount(Base):
        __tablename__ = "oauth_accounts"

        id: orm.Mapped[uuid.UUID] = orm.mapped_column(
            generics.GUID, primary_key=True, default=uuid.uuid4
        )
        user_id: orm.Mapped[uuid.UUID] = orm.mapped_column(
            generics.GUID,
            sql.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
        oauth_name: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        account_id: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)
        account_email: orm.Mapped[str] = orm.mapped_column(sql.Text, nullable=False)

    sql.Index(
        "ix_oauth_accounts_oauth_name_account_id",
        OAuthAccount.__table__.c.oauth_name,
        OAuthAccount.__table__.c.account_id,
        unique=True,
    )

    return Account, ApiKey, OAuthAccount


def _build(
    *,
    postgres: Postgres | Callable[[], Postgres | None] | None,
    database_url: Callable[[], str] | None,
    redis_url: Callable[[], str],
    key_prefix: Callable[[], str],
    session_seconds: int,
    cookie_name: str,
    registration: str,
    login_limit: str,
    account_login_limit: str | None,
    register_limit: str,
    client_address: Callable[[Any], str],
    hooks: type | None,
    public_url: str | Callable[[], str] | None,
    token_secret: str | Callable[[], str] | None,
    notify: Any | Callable[[], Any | None] | None,
    mail_tag: str,
    mail_dispatch: Callable[[str, uuid.UUID], Awaitable[None]] | None,
    mail_limit: str,
    token_ttl_seconds: int,
    reset_path: str,
    verify_path: str,
    require_verified: bool,
    google_client_id: str | Callable[[], str] | None,
    google_client_secret: str | Callable[[], str] | None,
    github_client_id: str | Callable[[], str] | None,
    github_client_secret: str | Callable[[], str] | None,
    oauth_landing_path: str,
    oauth_provider_urls: Mapping[str, str | tuple[str, str]] | None,
) -> tuple[
    Any,
    Callable[..., Any],
    Callable[..., Any],
    Any,
    Callable[..., Any],
    Callable[[str, uuid.UUID], Coroutine[Any, Any, None]],
]:
    fastapi = require_optional("fastapi", extra="auth")
    forms = require_optional("fastapi.security", extra="auth")
    security_utils = require_optional("fastapi.security.utils", extra="auth")
    users = require_optional("fastapi_users", extra="auth")
    schemas = require_optional("fastapi_users.schemas", extra="auth")
    transports = require_optional("fastapi_users.authentication", extra="auth")
    auth_router = require_optional("fastapi_users.router.auth", extra="auth")
    library_db = require_optional("fastapi_users.db", extra="auth")
    password_mod = require_optional("fastapi_users.password", extra="auth")
    sql = require_optional("sqlalchemy", extra="auth")
    sql_errors = require_optional("sqlalchemy.exc", extra="auth")
    orm_errors = require_optional("sqlalchemy.orm.exc", extra="auth")
    require_optional("psycopg", extra="auth")
    require_optional("redis.exceptions", extra="auth")
    Depends, HTTPException, Request = fastapi.Depends, fastapi.HTTPException, fastapi.Request
    Account, ApiKey, OAuthAccount = _tables()
    _rate(login_limit)
    if account_login_limit is not None:
        _rate(account_login_limit)
    _rate(register_limit)
    _rate(mail_limit)
    if not isinstance(mail_tag, str) or not mail_tag.strip() or any(c.isspace() for c in mail_tag):
        raise ValueError("mail_tag must be a non-empty tag name without whitespace")
    if (
        not isinstance(token_ttl_seconds, int)
        or isinstance(token_ttl_seconds, bool)
        or token_ttl_seconds < 1
    ):
        raise ValueError("token_ttl_seconds must be a positive integer")
    reset_path = _clean_route_path(reset_path, name="reset_path")
    verify_path = _clean_route_path(verify_path, name="verify_path")
    oauth_landing_path = _clean_route_path(oauth_landing_path, name="oauth_landing_path")
    provider_url_overrides: dict[str, tuple[str, str]] = {}
    if oauth_provider_urls is not None:
        for provider_name, raw_url in oauth_provider_urls.items():
            if provider_name not in _OAUTH_PROVIDERS:
                raise ValueError(
                    f"oauth_provider_urls keys must be among {', '.join(_OAUTH_PROVIDERS)}, "
                    f"not {provider_name!r}"
                )
            if isinstance(raw_url, str):
                cleaned_base = raw_url.strip().rstrip("/")
                validate_http_url(
                    cleaned_base,
                    label=f"oauth_provider_urls[{provider_name!r}]",
                    allow_fragment=False,
                )
                provider_url_overrides[provider_name] = (cleaned_base, cleaned_base)
            elif isinstance(raw_url, tuple) and len(raw_url) == 2:
                raw_internal, raw_public = raw_url
                if not isinstance(raw_internal, str) or not isinstance(raw_public, str):
                    raise ValueError(
                        f"oauth_provider_urls[{provider_name!r}] tuple items must be http(s) URLs"
                    )
                internal_base = raw_internal.strip().rstrip("/")
                public_base = raw_public.strip().rstrip("/")
                validate_http_url(
                    internal_base,
                    label=f"oauth_provider_urls[{provider_name!r}][0]",
                    allow_fragment=False,
                )
                validate_http_url(
                    public_base,
                    label=f"oauth_provider_urls[{provider_name!r}][1]",
                    allow_fragment=False,
                )
                provider_url_overrides[provider_name] = (internal_base, public_base)
            else:
                raise ValueError(
                    f"oauth_provider_urls[{provider_name!r}] must be a URL string or "
                    "(internal_url, public_url) tuple"
                )

    def resolve_public_url() -> str:
        raw = (
            os.environ.get(RuntimeEnvKey.APP_PUBLIC_URL.value, "")
            if public_url is None
            else (public_url() if callable(public_url) else public_url)
        )
        return _clean_public_url(raw)

    def resolve_token_secret() -> str:
        raw = (
            os.environ.get(RuntimeEnvKey.AUTH_TOKEN_SECRET.value, "")
            if token_secret is None
            else (token_secret() if callable(token_secret) else token_secret)
        )
        if not raw.strip():
            return ""
        if len(raw) < 32:
            raise ValueError("AUTH_TOKEN_SECRET (or token_secret=) must be at least 32 characters")
        return raw

    configured_public_url = resolve_public_url()
    configured_secret = resolve_token_secret()

    def resolve_notifier() -> Any | None:
        if notify is not None:
            return notify() if callable(notify) else notify
        if not require_verified and not (configured_public_url and configured_secret):
            return None
        raw = os.environ.get(RuntimeEnvKey.NOTIFY_URLS.value, "")
        if not raw.strip():
            return None
        if not require_verified and importlib.util.find_spec("apprise") is None:
            return None
        from infra2_sdk.notify import Notify

        return Notify(raw)

    def has_mail_channel(notifier: Any | None) -> bool:
        if notifier is None or mail_tag not in notifier.tags:
            return False
        if hasattr(notifier, "_is_mail_channel"):
            return bool(notifier._is_mail_channel(mail_tag))
        return True

    configured_mail = has_mail_channel(resolve_notifier())
    account_mails_enabled = bool(configured_public_url and configured_secret and configured_mail)
    if require_verified and not account_mails_enabled:
        missing: list[str] = []
        if not configured_public_url:
            missing.append("APP_PUBLIC_URL (or public_url=)")
        if not configured_secret:
            missing.append("AUTH_TOKEN_SECRET (or token_secret=)")
        if not configured_mail:
            missing.append(f"a mail channel tagged {mail_tag!r} in NOTIFY_URLS (or notify=)")
        raise ValueError(f"require_verified=True requires {', '.join(missing)}")

    def extract_bearer(request: Any) -> str | None:
        """Return a single ``Bearer`` token, ``""`` for duplicate headers with Bearer, or None."""
        values = request.headers.getlist("authorization")
        if not values:
            return None
        if len(values) != 1:
            return "" if has_bearer(request) else None
        scheme, param = security_utils.get_authorization_scheme_param(values[0].lstrip())
        if scheme.lower() != "bearer":
            return None
        return param

    def has_bearer(request: Any) -> bool:
        """True when any ``Authorization`` header uses the ``Bearer`` scheme."""
        for value in request.headers.getlist("authorization"):
            scheme, _ = security_utils.get_authorization_scheme_param(value.lstrip())
            if scheme.lower() == "bearer":
                return True
        return False

    def has_api_key_bearer(request: Any) -> bool:
        """True when a single ``Authorization: Bearer`` header carries a personal API key."""
        token = extract_bearer(request)
        return token is not None and token.startswith(_API_KEY_PREFIX)

    def request_session_token(request: Request) -> str | None:
        return extract_bearer(request) if has_bearer(request) else request.cookies.get(cookie_name)

    class Moved(HTTPException):
        """The password changed since it was read: what was read is not the password now."""

        def __init__(self) -> None:
            super().__init__(409, detail="The password changed meanwhile")

    def _is_unavailable(exc: BaseException) -> bool:
        return unavailable_store(exc) is not None or isinstance(
            exc, (ConnectionError, TimeoutError)
        )

    def unavailable(exc: BaseException | str, address: str = "") -> Exception:
        # The first line only: the lines of a database error that follow can quote a whole row.
        said = next(iter(str(exc).splitlines()), "")
        _LOGGER.warning(
            "account store unavailable: %s", redact_value(said, extra_secrets=(address,))
        )
        return HTTPException(503, detail="Account store unavailable")

    def refused_by_table(exc: Any) -> Exception:
        """A rule of the App on ``users`` refuses an account: a fault of the App, so 500. The
        database's own error is left behind, because it quotes the row with its password hash."""
        diagnosis = getattr(exc.orig, "diag", None)
        rule = getattr(diagnosis, "constraint_name", None) or getattr(
            diagnosis, "column_name", None
        )
        rule = rule or type(exc.orig).__name__
        return RuntimeError(f"a rule of the table users refuses the account: {rule}")

    # FastAPI Users hashes on the event loop, where one login would stop every other request.
    hashing = ThreadPoolExecutor(max_workers=_HASH_THREADS, thread_name_prefix="auth-password")

    def resolve_db_url() -> str:
        if postgres is not None:
            try:
                adapter = postgres() if callable(postgres) else postgres
            except (ValueError, sql_errors.ArgumentError):
                return ""
            return adapter.url if adapter is not None else ""
        return database_url().strip() if database_url is not None else ""

    # Request handlers share the pooled SQLAlchemy engine from ``Postgres``. Worker threads
    # run their own event loop and get a per-thread ``NullPool`` engine from ``Postgres`` so no
    # engine or asyncio lock is ever shared across two concurrent event loops.
    def database(*, unpooled: bool = False) -> Any:
        if postgres is not None:
            try:
                adapter = postgres() if callable(postgres) else postgres
            except (ValueError, sql_errors.ArgumentError) as exc:
                raise unavailable(exc) from None
            if adapter is None:
                raise unavailable("no database adapter")
            try:
                return adapter.async_session_factory(unpooled=unpooled)
            except (ValueError, sql_errors.ArgumentError) as exc:
                raise unavailable(exc, adapter.url) from None
        assert database_url is not None
        url = database_url().strip()
        if not url:
            raise unavailable("no database address")
        try:
            adapter = Postgres(url=url)
            return adapter.async_session_factory(unpooled=unpooled)
        except (ValueError, sql_errors.ArgumentError) as exc:
            raise unavailable(exc, url) from None

    # One adapter for each address: it keeps one client for each event loop.
    adapters: dict[str, Redis] = {}

    def redis_client() -> Any:
        url = redis_url().strip()
        if not url:
            raise unavailable("no Redis address")
        try:
            adapter = adapters.get(url)
            if adapter is None:
                adapter = adapters[url] = Redis(url=url, connect_timeout=2.0, socket_timeout=2.0)
        except ValueError as exc:
            raise unavailable(exc, url) from None
        return adapter.async_client()

    limiters: weakref.WeakKeyDictionary[Any, dict[str, KeyedRateLimiter]] = (
        weakref.WeakKeyDictionary()
    )

    def limiter(kind: str, rate: str) -> KeyedRateLimiter:
        client = redis_client()
        by_kind = limiters.get(client)
        if by_kind is None:
            by_kind = limiters[client] = {}
        made = by_kind.get(kind)
        if made is None:
            made = by_kind[kind] = KeyedRateLimiter(
                limit=rate,
                redis_client=client,
                key_prefix=f"{key_prefix()}limit",
            )
        return made

    async def spend(rate: str, kind: str, *who: str) -> str:
        """Count one attempt, or answer 429. Returns the name that the attempt is counted on."""
        # A digest: a key holds no email, and a caller cannot make it long.
        name = hashlib.sha256("\0".join(who).encode("utf-8", "surrogatepass")).hexdigest()
        try:
            allowed, retry_after = await limiter(kind, rate).async_hit(f"{kind}/{name}")
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc) from None
        if allowed:
            return name
        _event(f"{kind}_limited")
        wait = max(1, math.ceil(retry_after))
        raise HTTPException(429, detail="Too many attempts", headers={"Retry-After": str(wait)})

    async def revoke_all_api_keys(user_id: uuid.UUID) -> None:
        """Revoke every active personal API key belonging to ``user_id``."""
        now = datetime.now(UTC)
        try:
            async with database()() as session:
                # Lock the account row so revocation serializes with concurrent key creation.
                await session.execute(
                    sql.select(Account.id).where(Account.id == user_id).with_for_update()
                )
                await session.execute(
                    sql.update(ApiKey)
                    .where(ApiKey.user_id == user_id, ApiKey.revoked_at.is_(None))
                    .values(revoked_at=now)
                )
                await session.commit()
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc, resolve_db_url()) from None

    class Table(library_db.SQLAlchemyUserDatabase):
        """The library's adapter. A database that does not answer is 503, not 500, and a password
        is written only over the one that was read."""

        upgrading_hash = False

        async def _guard(self, work: Coroutine[Any, Any, Any]) -> Any:
            try:
                return await work
            except sql_errors.IntegrityError:  # a rule of the table: the caller says which
                raise
            except orm_errors.StaleDataError:  # deleted since it was read
                raise HTTPException(401, detail="Unauthorized") from None
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc, resolve_db_url()) from None

        async def get(self, id: uuid.UUID) -> Any:
            return await self._guard(super().get(id))

        async def get_by_email(self, email: str) -> Any:
            if "\x00" in email:  # no address holds it, and Postgres refuses it as an error
                return None
            return await self._guard(super().get_by_email(email))

        async def folded(self, email: str) -> str:
            """``email`` as the lookup compares it: Python and Postgres lower some letters apart."""
            if "\x00" in email:
                return email
            return await self._guard(self.session.scalar(sql.select(sql.func.lower(email))))

        async def create(self, create_dict: dict[str, Any]) -> Any:
            try:
                return await self._guard(super().create(create_dict))
            except sql_errors.IntegrityError as exc:
                await self.session.rollback()
                if await self.get_by_email(create_dict["email"]) is None:  # not the address
                    raise refused_by_table(exc) from None
                raise users.exceptions.UserAlreadyExists() from None

        async def update(self, user: Any, update_dict: dict[str, Any]) -> Any:
            changing_password = "hashed_password" in update_dict
            disabling = update_dict.get("is_active") is False
            if changing_password or disabling:
                read = user.hashed_password
                # The row is locked until the write is committed. FOR NO KEY UPDATE serializes
                # against concurrent FOR UPDATE (e.g. create_api_key) and other updates while
                # letting the App insert rows that reference this account.
                lock = self.session.get(
                    Account, user.id, with_for_update={"key_share": True}, populate_existing=True
                )
                held = await self._guard(lock)
                if changing_password:
                    if held is None or held.hashed_password != read:
                        raise Moved()
                elif held is None:
                    raise users.exceptions.UserNotExists()
                user = held
            try:
                if disabling or (changing_password and not self.upgrading_hash):
                    await self._guard(
                        self.session.execute(
                            sql.update(ApiKey)
                            .where(ApiKey.user_id == user.id, ApiKey.revoked_at.is_(None))
                            .values(revoked_at=datetime.now(UTC))
                        )
                    )
                return await self._guard(super().update(user, update_dict))
            except sql_errors.IntegrityError as exc:
                raise refused_by_table(exc) from None

        async def delete(self, user: Any) -> None:
            account = user.id
            try:
                await self._guard(super().delete(user))
            except sql_errors.IntegrityError:
                _LOGGER.warning("a row of the App still names the account: user=%s", account)
                detail = "The account still has data that stops its deletion"
                raise HTTPException(409, detail=detail) from None

        async def any_account(self) -> bool:
            """Is there an account? Until this transaction ends, no other one can ask."""

            async def ask() -> bool:
                if self.session.get_bind().dialect.name == "postgresql":
                    lock = sql.func.pg_advisory_xact_lock(_FIRST_ACCOUNT_LOCK)
                    await self.session.execute(sql.select(lock))
                return await self.session.scalar(sql.select(Account.id).limit(1)) is not None

            return await self._guard(ask())

        async def get_by_oauth_account(self, oauth: str, account_id: str) -> Any:
            statement = (
                sql.select(Account)
                .join(OAuthAccount, OAuthAccount.user_id == Account.id)
                .where(
                    OAuthAccount.oauth_name == oauth,
                    OAuthAccount.account_id == account_id,
                )
            )
            return await self._guard(self.session.scalar(statement))

        async def update_oauth_email(self, oauth: str, account_id: str, account_email: str) -> None:
            statement = (
                sql.update(OAuthAccount)
                .where(
                    OAuthAccount.oauth_name == oauth,
                    OAuthAccount.account_id == account_id,
                    OAuthAccount.account_email != account_email,
                )
                .values(account_email=account_email)
            )

            async def _run() -> None:
                await self.session.execute(statement)
                await self.session.commit()

            await self._guard(_run())

        async def create_with_oauth_account(
            self,
            *,
            email: str,
            display_name: str,
            is_verified: bool,
            oauth_name: str,
            account_id: str,
            first_only: bool = False,
        ) -> Any:
            """Create a passwordless user and its token-free ``oauth_accounts`` link atomically."""
            if first_only and await self.any_account():
                _event("registration_refused")
                raise HTTPException(403, detail="Registration is closed")
            if await self.get_by_email(email) is not None:
                raise users.exceptions.UserAlreadyExists()
            user = Account(
                email=email,
                hashed_password=_UNUSABLE_OAUTH_PASSWORD,
                is_active=True,
                is_superuser=False,
                is_verified=is_verified,
                display_name=display_name,
            )
            link = OAuthAccount(
                oauth_name=oauth_name,
                account_id=account_id,
                account_email=email,
            )

            async def _insert() -> Any:
                self.session.add(user)
                await self.session.flush()
                link.user_id = user.id
                self.session.add(link)
                await self.session.commit()
                await self.session.refresh(user)
                return user, True

            try:
                return await self._guard(_insert())
            except sql_errors.IntegrityError as exc:
                await self.session.rollback()
                existing = await self.get_by_oauth_account(oauth_name, account_id)
                if existing is not None:
                    return existing, False
                if await self.get_by_email(email) is not None:
                    raise users.exceptions.UserAlreadyExists() from None
                raise refused_by_table(exc) from None

    async def off_loop(
        work: Callable[[Any], Coroutine[Any, Any, Any]], *, first_only: bool = False
    ) -> Any:
        """Run ``work`` on a thread, with a manager and a database session of its own."""

        async def run() -> Any:
            async with database(unpooled=True)() as session:
                table = Table(session, Account)
                return await work(Manager(table, worker=True, first_only=first_only))

        context = contextvars.copy_context()  # the trace of the request goes along
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(hashing, context.run, asyncio.run, run())

    pending_mail_tasks: set[asyncio.Task[Any]] = set()

    async def deliver_account_mail(kind: str, user: Any, *, raise_on_error: bool) -> None:
        base_url = resolve_public_url()
        secret = resolve_token_secret()
        notifier = resolve_notifier()
        if not base_url or not secret or not has_mail_channel(notifier):
            if raise_on_error:
                raise RuntimeError("account mail is not configured")
            _LOGGER.warning("account mail skipped: missing configuration kind=%s", kind)
            return
        token = secrets.token_urlsafe(32)
        redis_key = f"{key_prefix()}token:{kind}:{_token_digest(secret, kind, token)}"
        stored_value = f"{user.id} {_email_digest(user.email)}"
        client = redis_client()
        try:
            await client.set(redis_key, stored_value, ex=token_ttl_seconds)
        except Exception as exc:
            if raise_on_error:
                raise unavailable(exc) from None
            _LOGGER.warning("account mail token store failed: kind=%s", kind)
            return
        path = reset_path if kind == "reset" else verify_path
        link = f"{base_url}{path}?token={quote(token, safe='')}"
        if kind == "reset":
            subject = "Reset your password"
            body = f"Use this link to reset your password:\n\n{link}\n"
            event_name = "password_reset_sent"
        else:
            subject = "Verify your email address"
            body = f"Use this link to verify your email address:\n\n{link}\n"
            event_name = "verify_mail_sent"
        try:
            await notifier.send(
                mail_tag,
                subject,
                body,
                recipient=user.email,
            )
        except Exception as exc:
            with contextlib.suppress(Exception):
                await client.delete(redis_key)
            scrubbed = redact_value(exc, extra_secrets=(secret, token, link, user.email))
            _LOGGER.warning("account mail send failed: kind=%s error=%s", kind, scrubbed)
            if raise_on_error:
                raise RuntimeError(f"account mail send failed: {scrubbed}") from None
            return
        _event(event_name, user.id)

    async def send_account_mail(kind: str, user_id: uuid.UUID) -> None:
        if kind not in ("reset", "verify"):
            raise ValueError("kind must be 'reset' or 'verify'")
        async with database()() as session:
            user = await Table(session, Account).get(user_id)
        if user is None or not user.is_active:
            return
        if kind == "verify" and user.is_verified:
            return
        await deliver_account_mail(kind, user, raise_on_error=True)

    async def dispatch_account_mail(kind: str, raw_email: str) -> None:
        try:
            if not _is_text(raw_email) or "\x00" in raw_email:
                return
            email = raw_email.strip()
            if not email:
                return
            if email.isascii():
                normalized = email.lower()
            else:
                normalized = await off_loop(lambda on_thread: on_thread.user_db.folded(email))
            digest = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()
            allowed, _retry_after = await limiter("account_mail", mail_limit).async_hit(
                f"account_mail/{kind}/{digest}"
            )
            if not allowed:
                _event("account_mail_limited")
                return
            async with database()() as session:
                user = await Table(session, Account).get_by_email(email)
            if user is None or not user.is_active:
                return
            if kind == "verify" and user.is_verified:
                return
            if mail_dispatch is not None:
                await mail_dispatch(kind, user.id)
                return
            await deliver_account_mail(kind, user, raise_on_error=False)
        except Exception as exc:
            scrubbed = redact_value(exc, extra_secrets=(raw_email, resolve_token_secret()))
            _LOGGER.warning("account mail dispatch failed: kind=%s error=%s", kind, scrubbed)

    def schedule_account_mail(kind: str, raw_email: str) -> None:
        loop = asyncio.get_running_loop()
        task = loop.create_task(dispatch_account_mail(kind, raw_email))
        pending_mail_tasks.add(task)
        task.add_done_callback(pending_mail_tasks.discard)

    async def spawn_account_mail(kind: str, raw_email: str) -> None:
        schedule_account_mail(kind, raw_email)

    class Events:
        """The hooks of the library, before those of the App. A hook belongs to the loop of the
        request, so the manager on a hashing thread calls none."""

        worker = False

        async def on_after_register(self, user: Any, request: Any = None) -> None:
            if not self.worker:
                _event("registered", user.id)
                if account_mails_enabled and request is not None and not user.is_verified:
                    schedule_account_mail("verify", user.email)
                await super().on_after_register(user, request)

        async def on_after_update(self, user: Any, changes: Any, request: Any = None) -> None:
            if not self.worker:
                await super().on_after_update(user, changes, request)

        async def on_after_login(
            self, user: Any, request: Any = None, response: Any = None
        ) -> None:
            _event("signed_in", user.id)
            await super().on_after_login(user, request, response)

        async def on_after_reset_password(self, user: Any, request: Any = None) -> None:
            # Revoke before (so Redis outages cannot leave pre-existing keys live or wipe
            # sessions on PG commit failure), end sessions with no DB lock held, then revoke
            # again to sweep any key created before end_all finished.
            await revoke_all_api_keys(user.id)
            await (await sessions()).end_all(user.id)
            await revoke_all_api_keys(user.id)
            _event("password_reset", user.id)
            await super().on_after_reset_password(user, request)

        async def on_after_delete(self, user: Any, request: Any = None) -> None:
            _event("account_deleted", user.id)
            await super().on_after_delete(user, request)

    class _SafePasswordHelper(password_mod.PasswordHelper):
        """Reject unusable hashes and >72-byte bcrypt inputs instead of raising ValueError (500)."""

        def verify_and_update(
            self, plain_password: str, hashed_password: str
        ) -> tuple[bool, str | None]:
            if not hashed_password or hashed_password.startswith("!"):
                return False, None
            try:
                return super().verify_and_update(plain_password, hashed_password)
            except ValueError:
                return False, None

    safe_password_helper = _SafePasswordHelper()

    class Accounts(users.UUIDIDMixin, users.BaseUserManager):
        # Derived from AUTH_TOKEN_SECRET when set so library tokens survive restarts/replicas;
        # empty otherwise so callers cannot fall back to a throwaway per-process secret.
        reset_password_token_secret = (
            _derive_library_secret(configured_secret, b"reset-password")
            if configured_secret
            else ""
        )
        verification_token_secret = (
            _derive_library_secret(configured_secret, b"verify-email") if configured_secret else ""
        )

        async def forgot_password(self, user: Any, request: Any = None) -> None:
            if not self.reset_password_token_secret:
                raise RuntimeError("AUTH_TOKEN_SECRET is not configured")
            await super().forgot_password(user, request)

        async def reset_password(self, token: str, password: str, request: Any = None) -> Any:
            if not self.reset_password_token_secret:
                raise RuntimeError("AUTH_TOKEN_SECRET is not configured")
            return await super().reset_password(token, password, request)

        async def request_verify(self, user: Any, request: Any = None) -> None:
            if not self.verification_token_secret:
                raise RuntimeError("AUTH_TOKEN_SECRET is not configured")
            await super().request_verify(user, request)

        async def verify(self, token: str, request: Any = None) -> Any:
            if not self.verification_token_secret:
                raise RuntimeError("AUTH_TOKEN_SECRET is not configured")
            return await super().verify(token, request)

        def __init__(
            self,
            user_db: Any,
            *,
            request: Any = None,
            worker: bool = False,
            first_only: bool = False,
        ) -> None:
            super().__init__(user_db, password_helper=safe_password_helper)
            self.request = request
            self.worker = worker  # True: already on a hashing thread
            self.first_only = first_only

        async def authenticate(self, credentials: Any) -> Any:
            if self.worker:
                self.user_db.upgrading_hash = True
                try:
                    try:
                        return await super().authenticate(credentials)
                    except Moved:  # another write came before a newer hash of it: read it again
                        await self.user_db.session.rollback()
                    try:
                        return await super().authenticate(credentials)
                    except Moved:
                        return None
                finally:
                    self.user_db.upgrading_hash = False
            if not (_is_text(credentials.username) and _is_text(credentials.password)):
                _event("sign_in_failed")
                return None
            attempt = None
            account_attempt = None
            if self.request is not None:
                email = credentials.username
                if email.isascii():  # lowered alike by both: no query before the limit
                    email = email.lower()
                else:  # on a hashing thread, so that few connections are open for this at once
                    email = await off_loop(lambda on_thread: on_thread.user_db.folded(email))
                attempt = await spend(login_limit, "login", email, client_address(self.request))
                if account_login_limit is not None:
                    account_attempt = await spend(account_login_limit, "login_account", email)
            user = await off_loop(lambda on_thread: on_thread.authenticate(credentials))
            if user is None or not user.is_active:  # a disabled account keeps the count
                _event("sign_in_failed", None if user is None else user.id)
                return None
            if attempt is not None:  # the right password: earlier mistakes count no more
                try:
                    await limiter("login", login_limit).async_clear(f"login/{attempt}")
                    if account_attempt is not None and account_login_limit is not None:
                        await limiter("login_account", account_login_limit).async_clear(
                            f"login_account/{account_attempt}"
                        )
                except Exception as exc:
                    if not _is_unavailable(exc):
                        raise
                    raise unavailable(exc) from None
            return user

        async def create(self, user_create: Any, safe: bool = False, request: Any = None) -> Any:
            if self.worker:
                if self.first_only and await self.user_db.any_account():
                    _event("registration_refused")
                    raise HTTPException(403, detail="Registration is closed")
                return await super().create(user_create, safe, request)
            # `safe` is what the sign-up route passes: the policy does not bind the operator.
            made = await off_loop(
                lambda on_thread: on_thread.create(user_create, safe, request),
                first_only=safe and registration == "first",
            )
            await self.on_after_register(made, request)
            return made

        async def change_password(
            self, user: Any, password: str, request: Any = None, *, read: str | None = None
        ) -> Any:
            """Set the password, and give the account as it then is. With ``read``, a hash, only
            while that is still the password."""

            async def change(on_thread: Any) -> Any:
                fresh = await on_thread.get(user.id)
                if read is not None and fresh.hashed_password != read:
                    raise Moved()
                await on_thread.update(schemas.BaseUserUpdate(password=password), fresh, safe=True)
                return fresh

            made = await off_loop(change)
            await self.on_after_update(user, {"password": password}, request)
            return made

        def parse_id(self, value: Any) -> uuid.UUID:
            return super().parse_id(value.decode() if isinstance(value, bytes) else value)

        async def validate_password(self, password: str, user: Any) -> None:
            if not _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX:
                raise users.InvalidPasswordException(
                    reason=f"Password is {_PASSWORD_MIN} to {_PASSWORD_MAX} characters"
                )
            if not _is_text(password):
                raise users.InvalidPasswordException(reason="Password is not valid text")
            if password.lower() == str(user.email).lower():
                raise users.InvalidPasswordException(reason="Password is not your email")

    app_hooks = hooks if hooks is not None else type("NoHooks", (), {})

    class Manager(Events, app_hooks, Accounts):
        pass

    class Sessions(transports.RedisStrategy):
        """Sessions on Redis. Each holds the mark of the password it was opened with, so a change
        of the password ends them all, and a list for each account names them, so that all can end
        without one. A store that does not answer is 503, not 500."""

        def __init__(self, client: Any, prefix: str) -> None:
            super().__init__(
                client, lifetime_seconds=session_seconds, key_prefix=f"{prefix}session:"
            )
            self.listed = f"{prefix}sessions:"

        async def is_active_token(self, token: str | None, user: Any) -> bool:
            if not token or token.startswith(_API_KEY_PREFIX):
                return False
            try:
                held = await self.redis.get(f"{self.key_prefix}{token}")
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None
            if held is None:
                return False
            value = held.decode() if isinstance(held, bytes) else held
            user_id, _, mark = value.partition(" ")
            return user_id == str(user.id) and mark == _mark(user)

        async def read_token(self, token: str | None, user_manager: Any) -> Any:
            # Personal API keys must never be accepted or looked up as sessions.
            if not token or token.startswith(_API_KEY_PREFIX):
                return None
            try:
                held = await self.redis.get(f"{self.key_prefix}{token}")
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None
            if held is None:
                return None
            value = held.decode() if isinstance(held, bytes) else held
            user_id, _, mark = value.partition(" ")
            try:
                user = await user_manager.get(user_manager.parse_id(user_id))
            except (users.exceptions.UserNotExists, users.exceptions.InvalidID):
                user = None
            # The route of the App may run long: give the connection back before it starts.
            await user_manager.user_db.session.close()
            return user if user is not None and mark == _mark(user) else None

        async def write_token(self, user: Any) -> str:
            token = secrets.token_urlsafe()
            now, listing = time.time(), f"{self.listed}{user.id}"
            try:
                steps = self.redis.pipeline()
                value = f"{user.id} {_mark(user)}"
                steps.set(f"{self.key_prefix}{token}", value, ex=session_seconds)
                steps.zadd(listing, {token: now + session_seconds})
                steps.zremrangebyscore(listing, "-inf", now)  # those that have run out
                steps.zrevrange(listing, 0, 0, withscores=True)
                *_, ((_, last),) = await steps.execute()
                # As long as its longest session, which a shorter `session_seconds` leaves longer.
                await self.redis.expireat(listing, math.ceil(last))
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None
            return token

        async def destroy_token(self, token: str, user: Any) -> None:
            try:
                await super().destroy_token(token, user)
                await self.redis.zrem(f"{self.listed}{user.id}", token)
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None

        async def end_all(self, user_id: uuid.UUID) -> None:
            listing = f"{self.listed}{user_id}"
            try:
                # The sessions before their names: a failure half way leaves them to end again.
                while batch := await self.redis.zrange(listing, 0, 99):
                    tokens = [t.decode() if isinstance(t, bytes) else t for t in batch]
                    await self.redis.delete(*(f"{self.key_prefix}{token}" for token in tokens))
                    await self.redis.zrem(listing, *tokens)
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None

    async def sessions() -> Any:
        return Sessions(redis_client(), key_prefix())

    async def manager(request: Request) -> Any:
        async with database()() as session:
            yield Manager(Table(session, Account), request=request)

    class StrictBearerScheme(forms.OAuth2PasswordBearer):
        """Extracts a single ``Bearer`` token; duplicate headers with Bearer yield ``""`` (401)."""

        async def __call__(self, request: Request) -> str | None:
            return extract_bearer(request)

    backend = transports.AuthenticationBackend(
        name="session",
        transport=transports.CookieTransport(
            cookie_name=cookie_name, cookie_max_age=session_seconds
        ),
        get_strategy=sessions,
    )
    bearer_transport = transports.BearerTransport(tokenUrl="bearer/login")
    bearer_transport.scheme = StrictBearerScheme(tokenUrl="bearer/login", auto_error=False)
    bearer_backend = transports.AuthenticationBackend(
        name="bearer",
        transport=bearer_transport,
        get_strategy=sessions,
    )

    async def choose_backends(request: Request) -> list[Any]:
        """Never fall back to cookie auth when an ``Authorization: Bearer`` header is sent."""
        return [bearer_backend] if has_bearer(request) else [backend]

    class ExclusiveAuthenticator(transports.Authenticator):
        def current_user_token(
            self, *args: Any, get_enabled_backends: Any = None, **kwargs: Any
        ) -> Any:
            return super().current_user_token(
                *args, get_enabled_backends=get_enabled_backends or choose_backends, **kwargs
            )

        def current_user(self, *args: Any, get_enabled_backends: Any = None, **kwargs: Any) -> Any:
            return super().current_user(
                *args, get_enabled_backends=get_enabled_backends or choose_backends, **kwargs
            )

    library = users.FastAPIUsers(manager, [bearer_backend, backend])
    library.authenticator = ExclusiveAuthenticator([bearer_backend, backend], manager)
    library.current_user = library.authenticator.current_user
    cookie_authenticator = transports.Authenticator([backend], manager)
    bearer_authenticator = transports.Authenticator([bearer_backend], manager)

    class Read(schemas.BaseUser[uuid.UUID]):
        display_name: str

    class Create(schemas.BaseUserCreate):
        display_name: _Name

    # What `PATCH /me` takes: the name only, and a field that it does not name is refused (422).
    # A change of the password has a route of its own, which asks for the old one.
    class Update(schemas.CreateUpdateDictModel):
        model_config = ConfigDict(extra="forbid")

        display_name: _Name

    class NewPassword(ContractModel):
        old_password: str = Field(repr=False)
        new_password: str = Field(repr=False)

    class Password(ContractModel):
        password: str = Field(repr=False)

    def same_origin(request: Request) -> None:
        """Check ``Sec-Fetch-Site`` first, then ``Origin`` against ``Host``, on write requests."""
        if request.method in _READS:
            return
        fetch_sites = [
            value.strip().lower()
            for value in request.headers.getlist("sec-fetch-site")
            if value.strip()
        ]
        if fetch_sites:
            if len(fetch_sites) != 1 or fetch_sites[0] not in _ALLOWED_FETCH_SITES:
                raise HTTPException(403, detail="Cross-origin request")
            return
        origin = request.headers.get("origin")
        if origin is None:
            return
        if urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower():
            raise HTTPException(403, detail="Cross-origin request")

    def same_origin_or_bearer(request: Request) -> None:
        """Exempt ``Authorization: Bearer`` requests from the cookie origin check."""
        if has_bearer(request):
            return
        same_origin(request)

    signed_in = library.current_user(active=True, verified=require_verified)

    def current_user(request: Request, user: Annotated[Any, Depends(signed_in)]) -> Any:
        same_origin_or_bearer(request)
        return AuthUser.model_validate(user, from_attributes=True)

    async def current_api_key(request: Request) -> _ApiKeyPrincipal:
        """Validate ``Authorization: Bearer i2k_...`` against hashed ``api_keys``."""
        raw_key = extract_bearer(request)
        if not raw_key or not raw_key.startswith(_API_KEY_PREFIX) or not _is_text(raw_key):
            raise HTTPException(401, detail="Unauthorized")
        candidate_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        stmt = (
            sql.select(ApiKey, Account)
            .join(Account, ApiKey.user_id == Account.id)
            .where(ApiKey.key_hash == candidate_hash)
        )
        try:
            async with database()() as session:
                row = (await session.execute(stmt)).first()
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc, resolve_db_url()) from None
        if row is None:
            raise HTTPException(401, detail="Unauthorized")
        key_row, account_row = row
        if not hmac.compare_digest(key_row.key_hash, candidate_hash):
            raise HTTPException(401, detail="Unauthorized")
        if key_row.revoked_at is not None:
            raise HTTPException(401, detail="Unauthorized")
        expires = _as_utc(key_row.expires_at)
        if expires is not None and expires <= datetime.now(UTC):
            raise HTTPException(401, detail="Unauthorized")
        if not account_row.is_active:
            raise HTTPException(401, detail="Unauthorized")
        if require_verified and not account_row.is_verified:
            raise HTTPException(403, detail="EMAIL_NOT_VERIFIED")
        return _ApiKeyPrincipal(
            user=AuthUser.model_validate(account_row, from_attributes=True),
            scope=key_row.scope,
            key_id=key_row.id,
            name=key_row.name,
        )

    async def _verify_tables() -> None:
        db_url = resolve_db_url()
        if not db_url:
            return
        try:
            async with database()() as session:
                dialect = session.get_bind().dialect.name
                missing: list[str] = []
                for table_name in ("users", "api_keys", "oauth_accounts"):
                    if dialect == "postgresql":
                        exists = await session.scalar(
                            sql.text("SELECT to_regclass(:name)"), {"name": table_name}
                        )
                    elif dialect == "sqlite":
                        exists = await session.scalar(
                            sql.text(
                                "SELECT name FROM sqlite_master "
                                "WHERE type = 'table' AND name = :name"
                            ),
                            {"name": table_name},
                        )
                    else:
                        conn = await session.connection()
                        exists = await conn.run_sync(
                            lambda sync_conn, name=table_name: sql.inspect(sync_conn).has_table(
                                name
                            )
                        )
                    if not exists:
                        missing.append(table_name)
        except Exception as exc:
            if _is_unavailable(exc):
                said = next(iter(str(exc).splitlines()), "")
                _LOGGER.warning(
                    "auth startup table check skipped; account store unavailable: %s",
                    redact_value(said, extra_secrets=(db_url,)),
                )
                return
            raise
        if missing:
            raise RuntimeError(
                f"missing auth table(s): {', '.join(missing)}; run migrations before starting"
            )

    @asynccontextmanager
    async def _lifespan(_app: Any) -> AsyncIterator[None]:
        await _verify_tables()
        yield

    router = fastapi.APIRouter(tags=["Users"], lifespan=_lifespan)

    async def count_sign_up(request: Request) -> None:
        await spend(register_limit, "register", client_address(request))

    cookie_router = fastapi.APIRouter(dependencies=[Depends(same_origin)])
    if registration != "closed":
        cookie_router.include_router(
            library.get_register_router(Read, Create), dependencies=[Depends(count_sign_up)]
        )
    cookie_router.include_router(
        auth_router.get_auth_router(
            backend, manager, cookie_authenticator, requires_verification=require_verified
        )
    )
    if account_mails_enabled:

        class EmailPayload(ContractModel):
            email: EmailStr

        class ResetPasswordPayload(ContractModel):
            token: str = Field(repr=False)
            password: str = Field(repr=False)

        class VerifyTokenPayload(ContractModel):
            token: str = Field(repr=False)

        @cookie_router.post("/forgot-password", status_code=202)
        async def forgot_password(payload: EmailPayload) -> Any:
            tasks = fastapi.BackgroundTasks()
            tasks.add_task(spawn_account_mail, "reset", str(payload.email))
            return fastapi.responses.JSONResponse(
                status_code=202,
                content={"detail": "Accepted"},
                background=tasks,
            )

        @cookie_router.post("/reset-password", status_code=200, response_model=None)
        async def reset_password(
            payload: ResetPasswordPayload,
            request: Request,
            accounts: Annotated[Any, Depends(manager)],
            stored: Annotated[Any, Depends(sessions)],
        ) -> None:
            secret = resolve_token_secret()
            if not secret or not payload.token or not _is_text(payload.token):
                raise HTTPException(400, detail="RESET_PASSWORD_BAD_TOKEN")
            redis_key = f"{key_prefix()}token:reset:{_token_digest(secret, 'reset', payload.token)}"
            client = redis_client()
            try:
                raw = await client.get(redis_key)
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None
            if raw is None:
                raise HTTPException(400, detail="RESET_PASSWORD_BAD_TOKEN")
            decoded = raw.decode() if isinstance(raw, bytes) else raw
            raw_user_id, _, stored_email_digest = decoded.partition(" ")
            try:
                user = await accounts.get(accounts.parse_id(raw_user_id))
            except (users.exceptions.UserNotExists, users.exceptions.InvalidID):
                raise HTTPException(400, detail="RESET_PASSWORD_BAD_TOKEN") from None
            if (
                user is None
                or not user.is_active
                or not hmac.compare_digest(stored_email_digest, _email_digest(user.email))
            ):
                raise HTTPException(400, detail="RESET_PASSWORD_BAD_TOKEN")
            try:
                await accounts.validate_password(payload.password, user)
            except users.InvalidPasswordException as exc:
                detail = {"code": "RESET_PASSWORD_INVALID_PASSWORD", "reason": exc.reason}
                raise HTTPException(400, detail=detail) from None
            try:
                consumed = await client.getdel(redis_key)
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None
            if consumed is None or consumed != raw:
                raise HTTPException(400, detail="RESET_PASSWORD_BAD_TOKEN")
            # End sessions before writing the password so a Redis outage changes nothing.
            await stored.end_all(user.id)
            try:
                changed = await accounts.change_password(
                    user, payload.password, request, read=user.hashed_password
                )
            except Moved:
                raise HTTPException(400, detail="RESET_PASSWORD_BAD_TOKEN") from None
            await accounts.on_after_reset_password(changed, request)

        @cookie_router.post("/request-verify-token", status_code=202)
        async def request_verify_token(payload: EmailPayload) -> Any:
            tasks = fastapi.BackgroundTasks()
            tasks.add_task(spawn_account_mail, "verify", str(payload.email))
            return fastapi.responses.JSONResponse(
                status_code=202,
                content={"detail": "Accepted"},
                background=tasks,
            )

        @cookie_router.post("/verify", status_code=200, response_model=Read)
        async def verify_email(
            payload: VerifyTokenPayload,
            request: Request,
            accounts: Annotated[Any, Depends(manager)],
        ) -> Any:
            secret = resolve_token_secret()
            if not secret or not payload.token or not _is_text(payload.token):
                raise HTTPException(400, detail="VERIFY_USER_BAD_TOKEN")
            redis_key = (
                f"{key_prefix()}token:verify:{_token_digest(secret, 'verify', payload.token)}"
            )
            client = redis_client()
            try:
                consumed = await client.getdel(redis_key)
            except Exception as exc:
                if not _is_unavailable(exc):
                    raise
                raise unavailable(exc) from None
            if consumed is None:
                raise HTTPException(400, detail="VERIFY_USER_BAD_TOKEN")
            decoded = consumed.decode() if isinstance(consumed, bytes) else consumed
            raw_user_id, _, stored_email_digest = decoded.partition(" ")
            try:
                user = await accounts.get(accounts.parse_id(raw_user_id))
            except (users.exceptions.UserNotExists, users.exceptions.InvalidID):
                raise HTTPException(400, detail="VERIFY_USER_BAD_TOKEN") from None
            if (
                user is None
                or not user.is_active
                or not hmac.compare_digest(stored_email_digest, _email_digest(user.email))
            ):
                raise HTTPException(400, detail="VERIFY_USER_BAD_TOKEN")
            if user.is_verified:
                raise HTTPException(400, detail="VERIFY_USER_ALREADY_VERIFIED")
            updated = await accounts.user_db.update(user, {"is_verified": True})
            await accounts.on_after_verify(updated, request)
            _event("email_verified", updated.id)
            return Read.model_validate(updated)

    router.include_router(cookie_router)

    def _resolve_oauth_pair(
        cid_source: str | Callable[[], str] | None,
        secret_source: str | Callable[[], str] | None,
        cid_env: RuntimeEnvKey,
        secret_env: RuntimeEnvKey,
    ) -> tuple[str, str] | None:
        raw_id = (
            os.environ.get(cid_env.value, "")
            if cid_source is None
            else (cid_source() if callable(cid_source) else cid_source)
        ).strip()
        raw_secret = (
            os.environ.get(secret_env.value, "")
            if secret_source is None
            else (secret_source() if callable(secret_source) else secret_source)
        ).strip()
        if not raw_id or not raw_secret:
            return None
        return raw_id, raw_secret

    oauth_providers_enabled: list[tuple[str, str, str]] = []
    if configured_public_url and configured_secret:
        for _prov_name, _cid_src, _sec_src, _cid_env, _sec_env in (
            (
                "google",
                google_client_id,
                google_client_secret,
                RuntimeEnvKey.GOOGLE_OAUTH_CLIENT_ID,
                RuntimeEnvKey.GOOGLE_OAUTH_CLIENT_SECRET,
            ),
            (
                "github",
                github_client_id,
                github_client_secret,
                RuntimeEnvKey.GITHUB_OAUTH_CLIENT_ID,
                RuntimeEnvKey.GITHUB_OAUTH_CLIENT_SECRET,
            ),
        ):
            _pair = _resolve_oauth_pair(_cid_src, _sec_src, _cid_env, _sec_env)
            if _pair is not None:
                oauth_providers_enabled.append((_prov_name, _pair[0], _pair[1]))

    if oauth_providers_enabled:
        oauth_router_mod = require_optional("fastapi_users.router.oauth", extra="auth")
        oauth_jwt_mod = require_optional("fastapi_users.jwt", extra="auth")
        jwt_mod = require_optional("jwt", extra="auth")
        httpx_mod = require_optional("httpx", extra="auth")
        oauth_errors_mod = require_optional("httpx_oauth.oauth2", extra="auth")
        oauth_state_secret = _derive_library_secret(configured_secret, b"oauth-state")

        def _mount_oauth_provider(provider: str, client_id: str, client_secret: str) -> None:
            url_override = provider_url_overrides.get(provider)
            if provider == "google":
                google_mod = require_optional("httpx_oauth.clients.google", extra="auth")
                oauth_client = google_mod.GoogleOAuth2(client_id, client_secret)
                if url_override is not None:
                    internal_base, public_base = url_override
                    oauth_client.authorize_endpoint = f"{public_base}/o/oauth2/v2/auth"
                    oauth_client.access_token_endpoint = f"{internal_base}/token"
                    profile_endpoint = f"{internal_base}/v1/people/me"
                else:
                    profile_endpoint = google_mod.PROFILE_ENDPOINT
                oauth_scopes = list(google_mod.BASE_SCOPES)
            else:
                github_mod = require_optional("httpx_oauth.clients.github", extra="auth")
                oauth_client = github_mod.GitHubOAuth2(
                    client_id, client_secret, scopes=["read:user", "user:email"]
                )
                if url_override is not None:
                    internal_base, public_base = url_override
                    oauth_client.authorize_endpoint = f"{public_base}/login/oauth/authorize"
                    oauth_client.access_token_endpoint = f"{internal_base}/login/oauth/access_token"
                    profile_endpoint = f"{internal_base}/user"
                    emails_endpoint = f"{internal_base}/user/emails"
                else:
                    profile_endpoint = github_mod.PROFILE_ENDPOINT
                    emails_endpoint = github_mod.EMAILS_ENDPOINT
                oauth_scopes = ["read:user", "user:email"]

            csrf_cookie = f"{cookie_name}_oauth_{provider}"
            callback_route_name = f"oauth:{provider}.{backend.name}.callback"
            provider_router = fastapi.APIRouter(prefix=f"/oauth/{provider}")

            async def _fetch_identity(access_token: str) -> tuple[str, str, str, bool]:
                """Return ``(account_id, email, display_name, email_verified)``; drop token."""
                async with httpx_mod.AsyncClient(timeout=10.0) as http:
                    if provider == "google":
                        resp = await http.get(
                            profile_endpoint,
                            params={"personFields": "emailAddresses,names"},
                            headers={"Authorization": f"Bearer {access_token}"},
                        )
                        if resp.status_code >= 400:
                            raise HTTPException(400, detail="OAUTH_NOT_AVAILABLE_EMAIL")
                        profile = resp.json()
                        account_id = str(profile.get("resourceName") or "").strip()
                        addresses = profile.get("emailAddresses") or []
                        primary = next(
                            (
                                addr
                                for addr in addresses
                                if isinstance(addr, dict)
                                and isinstance(addr.get("metadata"), dict)
                                and addr["metadata"].get("primary") is True
                            ),
                            None,
                        )
                        if not account_id or not primary:
                            raise HTTPException(400, detail="OAUTH_NOT_AVAILABLE_EMAIL")
                        email = str(primary.get("value") or "").strip()
                        verified = primary["metadata"].get("verified") is True
                        names = profile.get("names") or []
                        raw_name = (
                            str(names[0].get("displayName") or "")
                            if names and isinstance(names[0], dict)
                            else ""
                        )
                    else:
                        headers = {
                            "Authorization": f"token {access_token}",
                            "Accept": "application/json",
                        }
                        prof_resp = await http.get(profile_endpoint, headers=headers)
                        if prof_resp.status_code >= 400:
                            raise HTTPException(400, detail="OAUTH_NOT_AVAILABLE_EMAIL")
                        profile = prof_resp.json()
                        account_id = str(profile.get("id") or "").strip()
                        raw_name = str(profile.get("name") or profile.get("login") or "")
                        emails_resp = await http.get(emails_endpoint, headers=headers)
                        if emails_resp.status_code >= 400:
                            raise HTTPException(400, detail="OAUTH_NOT_AVAILABLE_EMAIL")
                        emails = emails_resp.json()
                        primary = next(
                            (
                                item
                                for item in (emails if isinstance(emails, list) else [])
                                if isinstance(item, dict)
                                and item.get("primary") is True
                                and item.get("verified") is True
                            ),
                            None,
                        )
                        if not account_id or not primary:
                            raise HTTPException(400, detail="OAUTH_NOT_AVAILABLE_EMAIL")
                        email = str(primary.get("email") or "").strip()
                        verified = True
                if not email or not _is_text(email) or "\x00" in email or not verified:
                    raise HTTPException(400, detail="OAUTH_NOT_AVAILABLE_EMAIL")
                display_name = _clean_oauth_display_name(raw_name, email)
                return account_id, email, display_name, verified

            def _callback_redirect_uri(request: Request) -> str:
                # Built strictly from APP_PUBLIC_URL + FastAPI route path; never Host/Origin.
                base = resolve_public_url()
                if not base:
                    raise HTTPException(503, detail="OAuth is not configured")
                path = request.app.url_path_for(callback_route_name)
                return f"{base}{path}"

            @provider_router.get(
                "/authorize",
                name=f"oauth:{provider}.{backend.name}.authorize",
                response_model=oauth_router_mod.OAuth2AuthorizeResponse,
            )
            async def oauth_authorize(request: Request, response: fastapi.Response) -> Any:
                redirect_uri = _callback_redirect_uri(request)
                csrf_token = secrets.token_urlsafe(32)
                state = oauth_router_mod.generate_state_token(
                    {oauth_router_mod.CSRF_TOKEN_KEY: csrf_token, "provider": provider},
                    oauth_state_secret,
                )
                authorization_url = await oauth_client.get_authorization_url(
                    redirect_uri, state, oauth_scopes
                )
                response.headers["Cache-Control"] = "no-store"
                response.set_cookie(
                    csrf_cookie,
                    csrf_token,
                    max_age=3600,
                    path="/",
                    secure=True,
                    httponly=True,
                    samesite="lax",
                )
                return oauth_router_mod.OAuth2AuthorizeResponse(authorization_url=authorization_url)

            @provider_router.get("/callback", name=callback_route_name)
            async def oauth_callback(
                request: Request,
                code: str | None = None,
                state: str | None = None,
                error: str | None = None,
                accounts: Annotated[Any, Depends(manager)] = None,
                stored: Annotated[Any, Depends(sessions)] = None,
            ) -> Any:
                if error is not None or not code or not state:
                    raise HTTPException(400, detail=error or "OAUTH_INVALID_STATE")
                try:
                    state_data = oauth_jwt_mod.decode_jwt(
                        state, oauth_state_secret, [oauth_router_mod.STATE_TOKEN_AUDIENCE]
                    )
                except jwt_mod.ExpiredSignatureError:
                    raise HTTPException(400, detail="ACCESS_TOKEN_ALREADY_EXPIRED") from None
                except jwt_mod.DecodeError:
                    raise HTTPException(400, detail="ACCESS_TOKEN_DECODE_ERROR") from None
                cookie_csrf = request.cookies.get(csrf_cookie)
                state_csrf = state_data.get(oauth_router_mod.CSRF_TOKEN_KEY)
                if (
                    not cookie_csrf
                    or not state_csrf
                    or state_data.get("provider") != provider
                    or not secrets.compare_digest(cookie_csrf, state_csrf)
                ):
                    raise HTTPException(400, detail="OAUTH_INVALID_STATE")

                redirect_uri = _callback_redirect_uri(request)
                try:
                    token = await oauth_client.get_access_token(code, redirect_uri)
                except oauth_errors_mod.GetAccessTokenError:
                    raise HTTPException(400, detail="OAUTH_INVALID_CODE") from None
                access_token = token.get("access_token") if isinstance(token, Mapping) else None
                if not isinstance(access_token, str) or not access_token:
                    raise HTTPException(400, detail="OAUTH_INVALID_CODE")
                # Fetch identity and discard provider tokens immediately; zero tokens are stored.
                account_id, account_email, display_name, verified = await _fetch_identity(
                    access_token
                )
                del token, access_token

                user = await accounts.user_db.get_by_oauth_account(provider, account_id)
                if user is not None:
                    if user.is_active:
                        await accounts.user_db.update_oauth_email(
                            provider, account_id, account_email
                        )
                else:
                    # associate_by_email=False: never link or take over an existing account.
                    if await accounts.user_db.get_by_email(account_email) is not None:
                        _event("oauth_email_collision")
                        raise HTTPException(400, detail="OAUTH_USER_ALREADY_EXISTS")
                    if registration == "closed":
                        _event("registration_refused")
                        raise HTTPException(403, detail="Registration is closed")
                    await count_sign_up(request)
                    try:
                        user, created = await accounts.user_db.create_with_oauth_account(
                            email=account_email,
                            display_name=display_name,
                            is_verified=verified,
                            oauth_name=provider,
                            account_id=account_id,
                            first_only=registration == "first",
                        )
                    except users.exceptions.UserAlreadyExists:
                        _event("oauth_email_collision")
                        raise HTTPException(400, detail="OAUTH_USER_ALREADY_EXISTS") from None
                    if created:
                        await accounts.on_after_register(user, request)

                if not user.is_active:
                    raise HTTPException(400, detail="LOGIN_BAD_CREDENTIALS")
                if require_verified and not user.is_verified:
                    raise HTTPException(400, detail="LOGIN_USER_NOT_VERIFIED")

                login_response = await backend.login(stored, user)
                await accounts.on_after_login(user, request, login_response)
                landing_url = f"{resolve_public_url()}{oauth_landing_path}"
                redirect = fastapi.responses.RedirectResponse(url=landing_url, status_code=302)
                redirect.headers["Cache-Control"] = "no-store"
                for cookie_header in login_response.headers.getlist("set-cookie"):
                    redirect.headers.append("set-cookie", cookie_header)
                redirect.delete_cookie(
                    csrf_cookie, path="/", secure=True, httponly=True, samesite="lax"
                )
                return redirect

            router.include_router(provider_router)

        for _prov_name, _cid, _sec in oauth_providers_enabled:
            _mount_oauth_provider(_prov_name, _cid, _sec)

    # Refuse cross-site browser requests (no Bearer header) before authenticate() counts them;
    # non-browser clients (no Sec-Fetch-Site/Origin) and Bearer calls still pass.
    router.include_router(
        auth_router.get_auth_router(
            bearer_backend, manager, bearer_authenticator, requires_verification=require_verified
        ),
        prefix="/bearer",
        dependencies=[Depends(same_origin_or_bearer)],
    )

    dual_router = fastapi.APIRouter(dependencies=[Depends(same_origin_or_bearer)])
    # The library's routes for the signed-in account. Its routes for other accounts, `/{id}`,
    # are for a superuser, and an App of this module has none: they are not mounted.
    own = library.get_users_router(Read, Update)
    own.routes = [route for route in own.routes if route.path == "/me"]
    dual_router.include_router(own)

    Signed = Annotated[Any, Depends(signed_in)]
    Managed = Annotated[Any, Depends(manager)]
    Stored = Annotated[Any, Depends(sessions)]

    async def confirmed(request: Request, user: Any, password: str) -> Any:
        """The account, if ``password`` is its password: a session alone does not do what cannot
        be undone. Counted in its own signed-in buckets so outsider sign-in failures cannot lock
        out an active session while a stolen session rotating IPs still hits an account ceiling."""
        if not user.hashed_password or user.hashed_password.startswith("!"):
            raise HTTPException(400, detail=_PASSWORDLESS_DETAIL)
        confirm_attempt = await spend(login_limit, "confirm", str(user.id), client_address(request))
        confirm_account_attempt = (
            await spend(account_login_limit, "confirm_account", str(user.id))
            if account_login_limit is not None
            else None
        )
        if not (_is_text(user.email) and _is_text(password)):
            _event("confirm_failed", user.id)
            raise HTTPException(400, detail="Wrong password")
        form = forms.OAuth2PasswordRequestForm(username=user.email, password=password)
        found = await off_loop(lambda on_thread: on_thread.authenticate(form))
        if found is None or not found.is_active:
            _event("confirm_failed", user.id)
            raise HTTPException(400, detail="Wrong password")
        try:
            await limiter("confirm", login_limit).async_clear(f"confirm/{confirm_attempt}")
            if confirm_account_attempt is not None and account_login_limit is not None:
                await limiter("confirm_account", account_login_limit).async_clear(
                    f"confirm_account/{confirm_account_attempt}"
                )
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc) from None
        return found

    @dual_router.post("/me/password", status_code=204, response_model=None)
    async def change_password(
        change: NewPassword, request: Request, user: Signed, accounts: Managed, stored: Stored
    ) -> Any:
        known = await confirmed(request, user, change.old_password)
        try:
            await accounts.validate_password(change.new_password, user)
        except users.InvalidPasswordException as exc:
            detail = {"code": "UPDATE_USER_INVALID_PASSWORD", "reason": exc.reason}
            raise HTTPException(400, detail=detail) from None
        # Before the change: if Redis does not answer, nothing changes. A session that begins in
        # between holds the mark of the old password and is no session after the change.
        await stored.end_all(user.id)
        try:
            changed = await accounts.change_password(
                user, change.new_password, request, read=known.hashed_password
            )
        except Moved:  # another change came first
            raise HTTPException(400, detail="Wrong password") from None
        _event("password_changed", user.id)
        if has_bearer(request):
            return await bearer_backend.login(stored, changed)
        return await backend.login(stored, changed)  # this browser stays signed in

    @dual_router.post("/logout-all", status_code=204, response_model=None)
    async def sign_out_everywhere(request: Request, user: Signed, stored: Stored) -> Any:
        # Commit key revocations before Redis (so Redis failure cannot leave keys active and PG
        # failure cannot wipe sessions), end sessions with no DB lock held, then revoke once more
        # so any key committed before end_all finished is revoked before 204 returns.
        await revoke_all_api_keys(user.id)
        await stored.end_all(user.id)
        await revoke_all_api_keys(user.id)
        _event("signed_out_everywhere", user.id)
        if has_bearer(request):
            return fastapi.Response(status_code=204)
        return await backend.transport.get_logout_response()

    @dual_router.delete("/me", status_code=204, response_model=None)
    async def delete_me(
        proof: Password, request: Request, user: Signed, accounts: Managed, stored: Stored
    ) -> Any:
        await confirmed(request, user, proof.password)
        await accounts.delete(user, request)  # the library: on_before_delete, on_after_delete
        await stored.end_all(user.id)
        if has_bearer(request):
            return fastapi.Response(status_code=204)
        return await backend.transport.get_logout_response()

    router.include_router(dual_router)

    class ApiKeyCreate(ContractModel):
        name: _ApiKeyName
        scope: _ApiKeyScope = None
        expires_in_days: Annotated[StrictInt, Field(ge=1, le=365)] | None = None
        password: str = Field(repr=False)

    class ApiKeyRead(ContractModel):
        id: uuid.UUID
        name: str
        prefix: str
        scope: str | None = None
        expires_at: datetime | None = None
        created_at: datetime
        revoked_at: datetime | None = None

    class ApiKeyCreated(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

        id: uuid.UUID
        name: str
        prefix: str
        scope: str | None = None
        expires_at: datetime | None = None
        created_at: datetime
        key: str = Field(repr=False)

    def refuse_api_key(request: Request) -> None:
        if has_api_key_bearer(request):
            raise HTTPException(403, detail="API keys cannot manage API keys")

    api_key_router = fastapi.APIRouter(
        dependencies=[Depends(same_origin_or_bearer), Depends(refuse_api_key)]
    )

    @api_key_router.post("/api-keys", status_code=201, response_model=ApiKeyCreated)
    async def create_api_key(
        payload: ApiKeyCreate, request: Request, user: Signed, stored: Stored
    ) -> ApiKeyCreated:
        caller_token = request_session_token(request)
        known = await confirmed(request, user, payload.password)
        now = datetime.now(UTC)
        expires = (
            now + timedelta(days=payload.expires_in_days)
            if payload.expires_in_days is not None
            else None
        )
        raw_key = f"{_API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
        prefix = raw_key[: len(_API_KEY_PREFIX) + _API_KEY_DISPLAY_CHARS]
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        key_row = ApiKey(
            id=uuid.uuid4(),
            user_id=user.id,
            name=payload.name,
            prefix=prefix,
            key_hash=key_hash,
            scope=payload.scope,
            expires_at=expires,
            created_at=now,
            revoked_at=None,
        )
        try:
            async with database()() as session:
                # Lock the account row and re-check state to close the TOCTOU window
                # against concurrent password change, disable, delete, or logout-all.
                held = (
                    await session.execute(
                        sql.select(Account).where(Account.id == user.id).with_for_update()
                    )
                ).scalar_one_or_none()
                if (
                    held is None
                    or not held.is_active
                    or held.hashed_password != known.hashed_password
                ):
                    raise HTTPException(401, detail="Unauthorized")
                if not await stored.is_active_token(caller_token, held):
                    raise HTTPException(401, detail="Unauthorized")
                session.add(key_row)
                await session.commit()
                await session.refresh(key_row)
        except HTTPException:
            raise
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc, resolve_db_url()) from None
        _event("api_key_created", user.id)
        return ApiKeyCreated(
            id=key_row.id,
            name=key_row.name,
            prefix=key_row.prefix,
            scope=key_row.scope,
            expires_at=_as_utc(key_row.expires_at),
            created_at=_as_utc(key_row.created_at) or now,
            key=raw_key,
        )

    @api_key_router.get("/api-keys", response_model=list[ApiKeyRead])
    async def list_api_keys(user: Signed) -> list[ApiKeyRead]:
        stmt = (
            sql.select(ApiKey)
            .where(ApiKey.user_id == user.id)
            .order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
        )
        try:
            async with database()() as session:
                rows = (await session.execute(stmt)).scalars().all()
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc, resolve_db_url()) from None
        return [
            ApiKeyRead(
                id=row.id,
                name=row.name,
                prefix=row.prefix,
                scope=row.scope,
                expires_at=_as_utc(row.expires_at),
                created_at=_as_utc(row.created_at) or datetime.now(UTC),
                revoked_at=_as_utc(row.revoked_at),
            )
            for row in rows
        ]

    @api_key_router.delete("/api-keys/{key_id}", status_code=204, response_model=None)
    async def revoke_api_key(key_id: uuid.UUID, user: Signed) -> Any:
        try:
            async with database()() as session:
                row = (
                    await session.execute(
                        sql.select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id)
                    )
                ).scalar_one_or_none()
                if row is None:
                    raise HTTPException(404, detail="API key not found")
                if row.revoked_at is None:
                    row.revoked_at = datetime.now(UTC)
                    await session.commit()
                    _event("api_key_revoked", user.id)
        except HTTPException:
            raise
        except Exception as exc:
            if not _is_unavailable(exc):
                raise
            raise unavailable(exc, resolve_db_url()) from None
        return fastapi.Response(status_code=204)

    router.include_router(api_key_router)

    async def manage(action: str, email: str, *, name: str = "", password: str = "") -> uuid.UUID:
        """Operator actions: ``create``, ``password``, ``disable``, ``enable`` or ``verify``."""
        async with database()() as session:
            accounts = Manager(Table(session, Account))
            if action == "create":
                made = Create(email=email, password=password, display_name=name)
                created = await accounts.create(made)
                if require_verified and not created.is_verified:
                    created = await accounts.user_db.update(created, {"is_verified": True})
                return created.id
            user = await accounts.get_by_email(email)
            if action == "verify":
                if not user.is_verified:
                    await accounts.user_db.update(user, {"is_verified": True})
                _event("account_verify", user.id)
                return user.id
            stored = await sessions()
            if action == "disable":  # first, so that it holds also when Redis does not answer
                await accounts.user_db.update(user, {"is_active": False})
                await stored.end_all(user.id)
            else:  # the sessions first: if Redis does not answer, nothing changes
                await stored.end_all(user.id)
                if action == "password":
                    await accounts.change_password(user, password)
                else:
                    await accounts.user_db.update(user, {"is_active": True})
            _event(f"account_{action}", user.id)
            return user.id

    return router, current_user, current_api_key, library, manage, send_account_mail


def _new_password() -> str:
    """The password from the terminal, or the first line of a pipe: never an argument."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Again: ") != password:
        raise SystemExit("The two passwords differ")
    return password


def _main(argv: list[str] | None = None) -> None:
    """``python -m infra2_sdk.auth module:auth <action> --email ...``, run where the App runs."""
    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.auth")
    parser.add_argument("app", help="the Auth of the App, as module:name")
    parser.add_argument("action", choices=("create", "password", "disable", "enable", "verify"))
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", help="the display name of a new account")
    args = parser.parse_args(argv)
    if args.action == "create" and not args.name:
        parser.error("create needs --name")
    module, _, attribute = args.app.partition(":")
    auth = getattr(importlib.import_module(module), attribute or "auth")
    password = _new_password() if args.action in ("create", "password") else ""
    users = require_optional("fastapi_users", extra="auth")
    fastapi = require_optional("fastapi", extra="auth")
    work = auth._manage(args.action, args.email, name=args.name or "", password=password)
    try:
        user_id = asyncio.run(work)
    except users.exceptions.UserAlreadyExists:
        raise SystemExit("An account has this email already") from None
    except users.exceptions.UserNotExists:
        raise SystemExit("No account has this email") from None
    except users.InvalidPasswordException as exc:
        raise SystemExit(exc.reason) from None
    except fastapi.HTTPException as exc:
        raise SystemExit(str(exc.detail)) from None
    except ValueError as exc:  # an email or a name that no account can have
        raise SystemExit(str(exc).splitlines()[0]) from None
    print(f"{args.action}: {user_id}")


def __dir__() -> list[str]:
    return sorted(__all__)


if __name__ == "__main__":
    _main()
