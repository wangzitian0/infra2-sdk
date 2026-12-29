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
import contextvars
import functools
import getpass
import hashlib
import importlib
import logging
import math
import secrets
import sys
import threading
import time
import uuid
import weakref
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
_REGISTRATION = ("open", "first", "closed")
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


class Auth:
    """The accounts of one App. Include ``router``; guard a route with ``current_user``.

    Each address is a function that is called when a request needs it, so an App can be built
    before its environment is read. An empty address answers 503.

    - ``router``: ``POST /register``, ``POST /login``, ``POST /logout``, ``POST /logout-all``,
      ``GET /me``, ``PATCH /me`` (``display_name`` only), ``POST /me/password`` and ``DELETE /me``.
    - ``current_user``: a dependency that gives the signed-in ``AuthUser``. It answers 401 without
      a session, and 403 to a request that changes data and names another origin.
    - ``cookie_name``: the session cookie. It is ``Secure`` and ``HttpOnly``.
    - ``library``: the ``FastAPIUsers`` object, for the routers of the library that ``router``
      does not include, such as the reset of a forgotten password.

    ``registration`` is who may sign up: anyone (``open``), only while there is no account
    (``first``), or nobody (``closed``). ``login_limit`` counts attempts for one email from one
    client address, ``register_limit`` for one client address, in the notation of the ``limits``
    package. ``client_address`` names the caller; the default is the peer of the connection, which
    behind a proxy is the proxy unless uvicorn is told to trust it. ``hooks`` is a class with
    methods of the library's ``UserManager``, such as ``on_before_delete``.
    """

    def __init__(
        self,
        *,
        database_url: Callable[[], str],
        redis_url: Callable[[], str],
        key_prefix: Callable[[], str],
        session_seconds: int = 7 * 24 * 3600,
        cookie_name: str = "session",
        registration: str = "open",
        login_limit: str = "10/5minutes",
        register_limit: str = "20/hour",
        client_address: Callable[[Any], str] | None = None,
        hooks: type | None = None,
    ) -> None:
        if registration not in _REGISTRATION:
            raise ValueError(f"registration is one of {', '.join(_REGISTRATION)}")
        self.cookie_name = cookie_name
        self.router, self.current_user, self.library, self._manage = _build(
            database_url=database_url,
            redis_url=redis_url,
            key_prefix=key_prefix,
            session_seconds=session_seconds,
            cookie_name=cookie_name,
            registration=registration,
            login_limit=login_limit,
            register_limit=register_limit,
            client_address=client_address or _peer,
            hooks=hooks,
        )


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


def _is_text(value: str) -> bool:
    """A lone surrogate comes through JSON, and no store or hash takes it."""
    return not any("\ud800" <= char <= "\udfff" for char in value)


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
    *,
    database_url: Callable[[], str],
    redis_url: Callable[[], str],
    key_prefix: Callable[[], str],
    session_seconds: int,
    cookie_name: str,
    registration: str,
    login_limit: str,
    register_limit: str,
    client_address: Callable[[Any], str],
    hooks: type | None,
) -> tuple[Any, Callable[..., Any], Any, Callable[..., Any]]:
    fastapi = require_optional("fastapi", extra="auth")
    forms = require_optional("fastapi.security", extra="auth")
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
    redis_errors = require_optional("redis.exceptions", extra="auth")
    limits = require_optional("limits", extra="auth")
    windows = require_optional("limits.aio.strategies", extra="auth")
    counters = require_optional("limits.aio.storage", extra="auth")
    Depends, HTTPException, Request = fastapi.Depends, fastapi.HTTPException, fastapi.Request
    Account = _account_table()
    login_rate, register_rate = limits.parse(login_limit), limits.parse(register_limit)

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

    limiters: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()

    def limiter() -> Any:
        client = redis_client()
        made = limiters.get(client)
        if made is None:
            counted = counters.RedisStorage(
                "async+redis://",
                implementation="redispy",
                connection_pool=client.connection_pool,
                key_prefix=f"{key_prefix()}limit",
            )
            made = limiters[client] = windows.MovingWindowRateLimiter(counted)
        return made

    async def spend(rate: Any, kind: str, *who: str) -> str:
        """Count one attempt, or answer 429. Returns the name that the attempt is counted on."""
        # A digest: a key holds no email, and a caller cannot make it long.
        name = hashlib.sha256("\0".join(who).encode("utf-8", "surrogatepass")).hexdigest()
        try:
            if await limiter().hit(rate, kind, name):
                return name
            window = await limiter().get_window_stats(rate, kind, name)
        except (redis_errors.RedisError, OSError) as exc:
            raise unavailable(exc) from None
        _event(f"{kind}_limited")
        wait = max(1, math.ceil(window.reset_time - time.time()))
        raise HTTPException(429, detail="Too many attempts", headers={"Retry-After": str(wait)})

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

        async def any_account(self) -> bool:
            """Is there an account? Until this transaction ends, no other one can ask."""

            async def ask() -> bool:
                if self.session.get_bind().dialect.name == "postgresql":
                    lock = sql.func.pg_advisory_xact_lock(_FIRST_ACCOUNT_LOCK)
                    await self.session.execute(sql.select(lock))
                return await self.session.scalar(sql.select(Account.id).limit(1)) is not None

            return await self._guard(ask())

    async def off_loop(
        work: Callable[[Any], Coroutine[Any, Any, Any]], *, first_only: bool = False
    ) -> Any:
        """Run ``work`` on a thread, with a manager and a database session of its own."""

        async def run() -> Any:
            async with database()() as session:
                table = Table(session, Account)
                return await work(Manager(table, worker=True, first_only=first_only))

        context = contextvars.copy_context()  # the trace of the request goes along
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(hashing, context.run, asyncio.run, run())

    class Events:
        """The hooks of the library, before those of the App. A hook belongs to the loop of the
        request, so the manager on a hashing thread calls none."""

        worker = False

        async def on_after_register(self, user: Any, request: Any = None) -> None:
            if not self.worker:
                _event("registered", user.id)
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
            await (await sessions()).end_all(user.id)  # whoever was signed in is not now
            _event("password_reset", user.id)
            await super().on_after_reset_password(user, request)

        async def on_after_delete(self, user: Any, request: Any = None) -> None:
            _event("account_deleted", user.id)
            await super().on_after_delete(user, request)

    class Accounts(users.UUIDIDMixin, users.BaseUserManager):
        # `router` sends no reset and no verification token; a process secret keeps them unusable.
        # An App that mounts those routers of the library sets its own secrets in `hooks`.
        reset_password_token_secret = secrets.token_urlsafe(32)
        verification_token_secret = secrets.token_urlsafe(32)

        def __init__(
            self,
            user_db: Any,
            *,
            request: Any = None,
            worker: bool = False,
            first_only: bool = False,
        ) -> None:
            super().__init__(user_db)
            self.request = request
            self.worker = worker  # True: already on a hashing thread
            self.first_only = first_only

        async def authenticate(self, credentials: Any) -> Any:
            if self.worker:
                return await super().authenticate(credentials)
            attempt = None
            if self.request is not None:
                email, caller = credentials.username.lower(), client_address(self.request)
                attempt = await spend(login_rate, "login", email, caller)
            user = await off_loop(lambda on_thread: on_thread.authenticate(credentials))
            if user is None:
                _event("sign_in_failed")
            elif attempt is not None:  # the right password: earlier mistakes count no more
                try:
                    await limiter().clear(login_rate, "login", attempt)
                except (redis_errors.RedisError, OSError) as exc:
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

        async def change_password(self, user: Any, password: str, request: Any = None) -> None:
            async def change(on_thread: Any) -> None:
                fresh = await on_thread.get(user.id)
                await on_thread.update(schemas.BaseUserUpdate(password=password), fresh, safe=True)

            await off_loop(change)
            await self.on_after_update(user, {"password": password}, request)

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
        """Sessions on Redis, with a list of them for each account, so that all can end. A store
        that does not answer is 503, not 500."""

        def __init__(self, client: Any, prefix: str) -> None:
            super().__init__(
                client, lifetime_seconds=session_seconds, key_prefix=f"{prefix}session:"
            )
            self.listed = f"{prefix}sessions:"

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
                token = await super().write_token(user)
                now, listing = time.time(), f"{self.listed}{user.id}"
                steps = self.redis.pipeline()
                steps.zadd(listing, {token: now + session_seconds})
                steps.zremrangebyscore(listing, "-inf", now)  # those that have run out
                steps.expire(listing, session_seconds)
                await steps.execute()
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None
            return token

        async def destroy_token(self, token: str, user: Any) -> None:
            try:
                await super().destroy_token(token, user)
                await self.redis.zrem(f"{self.listed}{user.id}", token)
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None

        async def end_all(self, user_id: uuid.UUID) -> None:
            listing = f"{self.listed}{user_id}"
            try:
                # The sessions before their names: a failure half way leaves them to end again.
                while batch := await self.redis.zrange(listing, 0, 99):
                    tokens = [t.decode() if isinstance(t, bytes) else t for t in batch]
                    await self.redis.delete(*(f"{self.key_prefix}{token}" for token in tokens))
                    await self.redis.zrem(listing, *tokens)
            except (redis_errors.RedisError, OSError) as exc:
                raise unavailable(exc) from None

    async def sessions() -> Any:
        return Sessions(redis_client(), key_prefix())

    async def manager(request: Request) -> Any:
        async with database()() as session:
            yield Manager(Table(session, Account), request=request)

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
    # A change of the password has a route of its own, which asks for the old one.
    class Update(schemas.CreateUpdateDictModel):
        model_config = ConfigDict(extra="forbid")

        display_name: _Name

    class NewPassword(ContractModel):
        old_password: str = Field(repr=False)
        new_password: str = Field(repr=False)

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

    async def count_sign_up(request: Request) -> None:
        await spend(register_rate, "register", client_address(request))

    if registration != "closed":
        router.include_router(
            library.get_register_router(Read, Create), dependencies=[Depends(count_sign_up)]
        )
    router.include_router(library.get_auth_router(backend))

    # The library's routes for the signed-in account. Its routes for other accounts, `/{id}`,
    # are for a superuser, and an App of this module has none: they are not mounted.
    own = library.get_users_router(Read, Update)
    own.routes = [route for route in own.routes if route.path == "/me"]
    router.include_router(own)

    Signed = Annotated[Any, Depends(signed_in)]
    Managed = Annotated[Any, Depends(manager)]
    Stored = Annotated[Any, Depends(sessions)]

    @router.post("/me/password", status_code=204, response_model=None)
    async def change_password(
        change: NewPassword, request: Request, user: Signed, accounts: Managed, stored: Stored
    ) -> Any:
        old = change.old_password if _is_text(change.old_password) else ""
        form = forms.OAuth2PasswordRequestForm(username=user.email, password=old)
        if await accounts.authenticate(form) is None:  # counted like a sign-in
            raise HTTPException(400, detail="Wrong password")
        try:
            await accounts.validate_password(change.new_password, user)
        except users.InvalidPasswordException as exc:
            detail = {"code": "UPDATE_USER_INVALID_PASSWORD", "reason": exc.reason}
            raise HTTPException(400, detail=detail) from None
        # Before the change: if Redis does not answer, nothing changes. After it, for a session
        # that began in between.
        await stored.end_all(user.id)
        await accounts.change_password(user, change.new_password, request)
        await stored.end_all(user.id)
        _event("password_changed", user.id)
        return await backend.login(stored, user)  # this browser stays signed in

    @router.post("/logout-all", status_code=204, response_model=None)
    async def sign_out_everywhere(user: Signed, stored: Stored) -> Any:
        await stored.end_all(user.id)
        _event("signed_out_everywhere", user.id)
        return await backend.transport.get_logout_response()

    @router.delete("/me", status_code=204, response_model=None)
    async def delete_me(request: Request, user: Signed, accounts: Managed, stored: Stored) -> Any:
        await accounts.delete(user, request)  # the library: on_before_delete, on_after_delete
        await stored.end_all(user.id)
        return await backend.transport.get_logout_response()

    async def manage(action: str, email: str, *, name: str = "", password: str = "") -> uuid.UUID:
        """What the operator does: ``create``, ``password``, ``disable`` or ``enable``."""
        async with database()() as session:
            accounts = Manager(Table(session, Account))
            if action == "create":
                made = Create(email=email, password=password, display_name=name)
                return (await accounts.create(made)).id
            user = await accounts.get_by_email(email)
            if action == "password":
                await accounts.change_password(user, password)
            else:
                await accounts.user_db.update(user, {"is_active": action == "enable"})
            if action != "enable":
                await (await sessions()).end_all(user.id)
            _event(f"account_{action}", user.id)
            return user.id

    return router, current_user, library, manage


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
    parser.add_argument("action", choices=("create", "password", "disable", "enable"))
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
