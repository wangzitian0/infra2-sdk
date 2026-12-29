"""Email and password accounts for a FastAPI App: FastAPI Users on the App's Postgres and Redis.

FastAPI Users does the passwords, the sessions, the routes and, with its SQLAlchemy adapter, the
``users`` table. This module gives it what an App has: the address of its Postgres, its Redis for
the sessions, and a check that a request which changes data comes from the App's own page.
`docs/auth.md` states the table and the routes.
"""

import asyncio
import contextvars
import functools
import logging
import secrets
import threading
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import AfterValidator, ConfigDict, Field

from infra2_sdk._core import ContractModel, redact_value, require_optional
from infra2_sdk.storage import Postgres, Redis

__all__ = ("Auth", "AuthUser")

_LOGGER = logging.getLogger("infra2_sdk.auth")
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


@functools.lru_cache(maxsize=1)
def _account_table() -> Any:
    """The library's model of an account, on the table ``users``, with the display name."""
    library = require_optional("fastapi_users.db", extra="auth")
    orm = require_optional("sqlalchemy.orm", extra="auth")
    sql = require_optional("sqlalchemy", extra="auth")

    class Base(orm.DeclarativeBase):
        pass

    class Account(library.SQLAlchemyBaseUserTableUUID, Base):
        __tablename__ = "users"
        display_name: orm.Mapped[str] = orm.mapped_column(sql.Text)

    return Account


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
    library_db = require_optional("fastapi_users.db", extra="auth")
    sql = require_optional("sqlalchemy", extra="auth")
    sql_errors = require_optional("sqlalchemy.exc", extra="auth")
    orm_errors = require_optional("sqlalchemy.orm.exc", extra="auth")
    aio = require_optional("sqlalchemy.ext.asyncio", extra="auth")
    pool = require_optional("sqlalchemy.pool", extra="auth")
    require_optional("psycopg", extra="auth")
    Account = _account_table()
    redis_errors = require_optional("redis.exceptions", extra="auth")
    Depends, HTTPException, Request = fastapi.Depends, fastapi.HTTPException, fastapi.Request

    def unavailable(exc: BaseException | str, address: str = "") -> Exception:
        _LOGGER.warning(
            "account store unavailable: %s", redact_value(str(exc), extra_secrets=(address,))
        )
        return HTTPException(503, detail="Account store unavailable")

    # FastAPI Users hashes on the event loop, where one login would stop every other request.
    hashing = ThreadPoolExecutor(max_workers=_HASH_THREADS, thread_name_prefix="auth-password")

    # A password is checked on a thread with an event loop of its own. A connection belongs to
    # the loop that opened it, so none is kept (NullPool). The first connection of an engine takes
    # an asyncio lock, which two loops cannot share (the second waits for ever), so each thread
    # has an engine of its own.
    engines: dict[tuple[str, int], Any] = {}

    def database() -> Any:
        url = database_url().strip()
        if not url:
            raise unavailable("no database address")
        key = (url, threading.get_ident())
        made = engines.get(key)
        if made is None:
            try:
                postgres = Postgres(url=url, connect_timeout=5.0, statement_timeout=5.0)
                dsn, connect_args = postgres._connect_target({})
                engine = aio.create_async_engine(
                    sql.make_url(dsn).set(drivername="postgresql+psycopg"),
                    poolclass=pool.NullPool,
                    connect_args=connect_args,
                )
            except (ValueError, sql_errors.ArgumentError) as exc:
                raise unavailable(exc, url) from None
            made = engines[key] = aio.async_sessionmaker(engine, expire_on_commit=False)
        return made

    async def off_loop(work: Callable[[Any], Coroutine[Any, Any, Any]]) -> Any:
        """Run ``work`` on a thread, with a manager and a database session of its own."""

        async def run() -> Any:
            async with database()() as session:
                return await work(Manager(Table(session, Account), worker=True))

        context = contextvars.copy_context()  # the trace of the request goes along
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(hashing, context.run, asyncio.run, run())

    class Table(library_db.SQLAlchemyUserDatabase):
        """The library's adapter. A database that does not answer is 503, not 500."""

        async def _guard(self, work: Coroutine[Any, Any, Any]) -> Any:
            try:
                return await work
            except sql_errors.IntegrityError:
                raise users.exceptions.UserAlreadyExists() from None
            except orm_errors.StaleDataError:  # deleted since it was read
                raise HTTPException(401, detail="Unauthorized") from None
            except (sql_errors.SQLAlchemyError, OSError) as exc:
                raise unavailable(exc, database_url().strip()) from None

        async def get(self, id: uuid.UUID) -> Any:
            return await self._guard(super().get(id))

        async def get_by_email(self, email: str) -> Any:
            if "\x00" in email:  # no address holds it, and Postgres refuses it as an error
                return None
            return await self._guard(super().get_by_email(email))

        async def create(self, create_dict: dict[str, Any]) -> Any:
            return await self._guard(super().create(create_dict))

        async def update(self, user: Any, update_dict: dict[str, Any]) -> Any:
            return await self._guard(super().update(user, update_dict))

        async def delete(self, user: Any) -> None:
            await self._guard(super().delete(user))

    class Manager(users.UUIDIDMixin, users.BaseUserManager):
        # No route sends a reset or a verification token; a process secret keeps them unusable.
        reset_password_token_secret = secrets.token_urlsafe(32)
        verification_token_secret = secrets.token_urlsafe(32)

        def __init__(self, user_db: Any, *, worker: bool = False) -> None:
            super().__init__(user_db)
            self.worker = worker  # True: already on a hashing thread

        async def authenticate(self, credentials: Any) -> Any:
            if self.worker:
                return await super().authenticate(credentials)
            return await off_loop(lambda on_thread: on_thread.authenticate(credentials))

        async def create(self, user_create: Any, safe: bool = False, request: Any = None) -> Any:
            if self.worker:
                return await super().create(user_create, safe, request)
            made = await off_loop(lambda on_thread: on_thread.create(user_create, safe, request))
            await self.on_after_register(made, request)
            return made

        async def on_after_register(self, user: Any, request: Any = None) -> None:
            if not self.worker:  # a hook belongs to the loop of the request
                await super().on_after_register(user, request)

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
                user = await super().read_token(token, user_manager)
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None
            # The route of the App may run long: give the connection back before it starts.
            await user_manager.user_db.session.close()
            return user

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
        async with database()() as session:
            yield Manager(Table(session, Account))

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

    # What `PATCH /me` takes: the name only, and a field that it does not name is refused (422).
    # A change of email or password needs the old password and has to end the other sessions.
    class Update(schemas.CreateUpdateDictModel):
        model_config = ConfigDict(extra="forbid")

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
        return AuthUser.model_validate(user, from_attributes=True)

    router = fastapi.APIRouter(tags=["Users"], dependencies=[Depends(same_origin)])
    router.include_router(library.get_register_router(Read, Create))
    router.include_router(library.get_auth_router(backend))

    # The library's routes for the signed-in account. Its routes for other accounts, `/{id}`,
    # are for a superuser, and an App of this module has none: they are not mounted.
    accounts = library.get_users_router(Read, Update)
    accounts.routes = [route for route in accounts.routes if route.path == "/me"]
    router.include_router(accounts)

    return router, current_user


def __dir__() -> list[str]:
    return sorted(__all__)
