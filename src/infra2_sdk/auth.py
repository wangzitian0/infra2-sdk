"""Email and password accounts for a FastAPI App: FastAPI Users on the App's Postgres and Redis.

FastAPI Users does the passwords, the sessions and the routes. This module gives it what an App
has: the ``users`` table on its Postgres, its Redis for the sessions, and a check that a request
which changes data comes from the App's own page. `docs/auth.md` states the table and the routes.
"""

import asyncio
import contextvars
import logging
import secrets
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field

from infra2_sdk._core import ContractModel, redact_value, require_optional
from infra2_sdk.storage import Postgres, Redis

__all__ = ("Auth", "AuthUser")

_LOGGER = logging.getLogger("infra2_sdk.auth")
_COLUMNS = (
    "id",
    "email",
    "hashed_password",
    "is_active",
    "is_superuser",
    "is_verified",
    "display_name",
)
_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM users"
_READS = frozenset({"GET", "HEAD", "OPTIONS"})
_PASSWORD_MIN, _PASSWORD_MAX = 8, 128
_NAME_MAX = 40
# A password hash is slow on purpose and takes 64 MiB: this many run at once.
_HASH_THREADS = 2


class AuthUser(ContractModel):
    """One account. ``email`` is private: show other users ``display_name``."""

    id: uuid.UUID
    email: str
    hashed_password: str = Field(repr=False)
    is_active: bool
    is_superuser: bool
    is_verified: bool
    display_name: str


class Auth:
    """The accounts of one App. Include ``router``; guard a route with ``current_user``.

    Each address is a function that is called when a request needs it, so an App can be built
    before its environment is read. An empty address answers 503.

    - ``router``: ``POST /register``, ``POST /login``, ``POST /logout``, ``GET /me``, and
      ``PATCH /me``, which changes ``display_name`` only.
    - ``current_user``: a dependency that gives the signed-in ``AuthUser``. It answers 401 without
      a session, and 403 to a request that changes data and names another origin.
    - ``cookie_name``: the session cookie. It is ``Secure`` and ``HttpOnly``.
    """

    def __init__(
        self,
        *,
        database_url: Callable[[], str],
        redis_url: Callable[[], str],
        key_prefix: Callable[[], str],
        session_seconds: int = 7 * 24 * 3600,
        cookie_name: str = "session",
    ) -> None:
        self.cookie_name = cookie_name
        self.router, self.current_user = _build(
            database_url, redis_url, key_prefix, session_seconds, cookie_name
        )


def _clean_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= _NAME_MAX or not name.isprintable():
        raise ValueError(f"display_name is 1 to {_NAME_MAX} printable characters")
    return name


_Name = Annotated[str, AfterValidator(_clean_name)]


def _build(
    database_url: Callable[[], str],
    redis_url: Callable[[], str],
    key_prefix: Callable[[], str],
    session_seconds: int,
    cookie_name: str,
) -> tuple[Any, Callable[..., Any]]:
    fastapi = require_optional("fastapi", extra="auth")
    users = require_optional("fastapi_users", extra="auth")
    schemas = require_optional("fastapi_users.schemas", extra="auth")
    transports = require_optional("fastapi_users.authentication", extra="auth")
    database = require_optional("fastapi_users.db.base", extra="auth")
    psycopg = require_optional("psycopg", extra="auth")
    redis_errors = require_optional("redis.exceptions", extra="auth")
    Depends, HTTPException, Request = fastapi.Depends, fastapi.HTTPException, fastapi.Request

    def unavailable(exc: BaseException | str, address: str = "") -> Exception:
        _LOGGER.warning(
            "account store unavailable: %s", redact_value(str(exc), extra_secrets=(address,))
        )
        return HTTPException(503, detail="Account store unavailable")

    # FastAPI Users hashes on the event loop, where one login would stop every other request.
    hashing = ThreadPoolExecutor(max_workers=_HASH_THREADS, thread_name_prefix="auth-password")

    async def off_loop(call: Coroutine[Any, Any, Any]) -> Any:
        context = contextvars.copy_context()  # the trace of the request goes along
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(hashing, context.run, asyncio.run, call)

    class Store(database.BaseUserDatabase):
        """The ``users`` table. The App's migration makes it (`docs/auth.md`)."""

        def _query(self, url: str, sql: str, params: tuple[Any, ...]) -> AuthUser | None:
            postgres = Postgres(url=url, connect_timeout=5.0, statement_timeout=5.0)
            with postgres.connection() as conn:
                row = conn.execute(sql, params).fetchone()
            return AuthUser(**dict(zip(_COLUMNS, row, strict=True))) if row else None

        async def _one(self, sql: str, params: tuple[Any, ...]) -> AuthUser | None:
            url = database_url().strip()
            if not url:
                raise unavailable("no database address")
            try:
                return await asyncio.to_thread(self._query, url, sql, params)
            except psycopg.errors.UniqueViolation:
                raise users.exceptions.UserAlreadyExists() from None
            except (psycopg.Error, OSError, ValueError) as exc:
                raise unavailable(exc, url) from None

        async def get(self, id: uuid.UUID) -> AuthUser | None:
            return await self._one(f"{_SELECT} WHERE id = %s", (id,))

        async def get_by_email(self, email: str) -> AuthUser | None:
            if "\x00" in email:  # no address holds it, and Postgres refuses it as an error
                return None
            return await self._one(f"{_SELECT} WHERE lower(email) = lower(%s)", (email,))

        async def create(self, create_dict: dict[str, Any]) -> AuthUser:
            values = {"id": uuid.uuid4(), "is_active": True, "is_superuser": False}
            values |= {"is_verified": False} | create_dict
            # Column names come from `_COLUMNS` only; each value is a parameter.
            names = [name for name in _COLUMNS if name in values]
            row = await self._one(
                f"INSERT INTO users ({', '.join(names)}) VALUES "
                f"({', '.join(['%s'] * len(names))}) RETURNING {', '.join(_COLUMNS)}",
                tuple(values[name] for name in names),
            )
            if row is None:
                raise unavailable("INSERT into users returned no row")
            return row

        async def update(self, user: AuthUser, update_dict: dict[str, Any]) -> AuthUser:
            changes = {
                name: value
                for name, value in update_dict.items()
                if name in _COLUMNS and name != "id" and value is not None
            }
            if not changes:
                return user
            row = await self._one(
                f"UPDATE users SET {', '.join(f'{name} = %s' for name in changes)} "
                f"WHERE id = %s RETURNING {', '.join(_COLUMNS)}",
                (*changes.values(), user.id),
            )
            if row is None:
                raise users.exceptions.UserNotExists()
            return row

    class Manager(users.UUIDIDMixin, users.BaseUserManager):
        # No route sends a reset or a verification token; a process secret keeps them unusable.
        reset_password_token_secret = secrets.token_urlsafe(32)
        verification_token_secret = secrets.token_urlsafe(32)

        async def authenticate(self, credentials: Any) -> Any:
            return await off_loop(super().authenticate(credentials))

        async def create(self, *args: Any, **kwargs: Any) -> Any:
            return await off_loop(super().create(*args, **kwargs))

        def parse_id(self, value: Any) -> uuid.UUID:
            return super().parse_id(value.decode() if isinstance(value, bytes) else value)

        async def validate_password(self, password: str, user: Any) -> None:
            if not _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX:
                raise users.InvalidPasswordException(
                    reason=f"Password is {_PASSWORD_MIN} to {_PASSWORD_MAX} characters"
                )
            if any("\ud800" <= char <= "\udfff" for char in password):
                raise users.InvalidPasswordException(reason="Password is not valid text")
            if password.lower() == str(user.email).lower():
                raise users.InvalidPasswordException(reason="Password is not your email")

    class Sessions(transports.RedisStrategy):
        """Sessions on Redis. A store that does not answer is 503, not 500."""

        async def read_token(self, token: str | None, user_manager: Any) -> Any:
            try:
                return await super().read_token(token, user_manager)
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None

        async def write_token(self, user: Any) -> str:
            try:
                return await super().write_token(user)
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None

        async def destroy_token(self, token: str, user: Any) -> None:
            try:
                await super().destroy_token(token, user)
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None

    # One adapter for each address: it keeps one client for each event loop.
    adapters: dict[str, Redis] = {}

    async def sessions() -> Any:
        url = redis_url().strip()
        if not url:
            raise unavailable("no Redis address")
        try:
            adapter = adapters.get(url)
            if adapter is None:
                adapter = adapters[url] = Redis(url=url, connect_timeout=2.0, socket_timeout=2.0)
        except ValueError as exc:
            raise unavailable(exc, url) from None
        return Sessions(
            adapter.async_client(),
            lifetime_seconds=session_seconds,
            key_prefix=f"{key_prefix()}session:",
        )

    async def manager() -> Any:
        yield Manager(Store())

    backend = transports.AuthenticationBackend(
        name="session",
        transport=transports.CookieTransport(
            cookie_name=cookie_name, cookie_max_age=session_seconds
        ),
        get_strategy=sessions,
    )
    library = users.FastAPIUsers(manager, [backend])

    class Read(schemas.BaseUser[uuid.UUID]):
        display_name: str

    class Create(schemas.BaseUserCreate):
        display_name: _Name

    # The name only. A change of email or password would need the old password and would have
    # to end the other sessions; an App without that lets nobody take over an account.
    class Update(ContractModel):  # a field that it does not name is refused (422)
        display_name: _Name

    def same_origin(request: Request) -> None:
        """A browser names the origin of a request that changes data: it is this App's own."""
        origin = request.headers.get("origin")
        if request.method in _READS or origin is None:
            return
        if urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower():
            raise HTTPException(403, detail="Cross-origin request")

    signed_in = library.current_user(active=True)

    def current_user(request: Request, user: Annotated[Any, Depends(signed_in)]) -> Any:
        same_origin(request)
        return user

    router = fastapi.APIRouter(tags=["Users"], dependencies=[Depends(same_origin)])
    router.include_router(library.get_register_router(Read, Create))
    router.include_router(library.get_auth_router(backend))

    @router.get("/me", response_model=Read)
    async def read_me(user: Annotated[Any, Depends(current_user)]) -> Any:
        return Read.model_validate(user)

    @router.patch("/me", response_model=Read)
    async def update_me(
        changes: Update,
        user: Annotated[Any, Depends(current_user)],
        accounts: Annotated[Any, Depends(manager)],
    ) -> Any:
        try:
            updated = await accounts.user_db.update(user, {"display_name": changes.display_name})
        except users.exceptions.UserNotExists:  # deleted since the session was read
            raise fastapi.HTTPException(status_code=401, detail="Unauthorized") from None
        return Read.model_validate(updated)

    return router, current_user


def __dir__() -> list[str]:
    return sorted(__all__)
