# `infra2_sdk.auth`

An App lets people register and sign in with an email and a password. [FastAPI Users](https://fastapi-users.github.io/fastapi-users/)
does the passwords (argon2), the sessions, the routes and, with its SQLAlchemy adapter, the table;
this module connects it to the App's Postgres and Redis. Install the extra `auth`. It needs
SQLAlchemy 2.0 (`<2.1`): the adapter does not take 2.1.

Database sessions come from `infra2_sdk.storage.Postgres`: pass `postgres=` (a `Postgres`
instance or a callable returning `Postgres | None`) so `auth` shares the App's single pooled
SQLAlchemy `AsyncEngine` and inherits the App's pool and timeout limits. Request handlers share
that pooled engine (defaults: `statement_timeout=30s`, `lock_timeout=15s`,
`idle_in_transaction_session_timeout=60s`, `pool_size=15`), and password-hashing worker threads
use its per-thread `NullPool` `AsyncEngine`. `database_url=` remains supported for backwards
compatibility; if both are passed, `postgres=` takes precedence.

This module adds what the library does not have: a change of the password that asks for the old
one, the end of every session of an account, the deletion of one's own account, limits on
attempts, a sign-up policy, a check of the page's origin, password hashing off the event loop,
503 for a store that does not answer, a log line for each event and a command for the operator.

**Not here:** the login wall of the platform (the access gate in front of the App), sign-in with
another provider (OAuth), mail to a user (so no address is verified, and the operator sets a
forgotten password), roles, a second factor, and any other field of a user, such as an
avatar (the App adds its own column).

## Public names

| Name | Takes | Gives |
|---|---|---|
| `Auth` | the arguments below | `.router`: the account routes; `.current_user`: a FastAPI dependency; `.current_api_key`: a FastAPI dependency for personal API keys (requires `api_keys=True`); `.cookie_name`; `.library`: the `FastAPIUsers` object, for the other routers of the library |
| `AuthUser` | — | one account: `id`, `email`, `hashed_password`, `is_active`, `is_superuser`, `is_verified`, `display_name` |

| Argument of `Auth` | Default | Means |
|---|---|---|
| `postgres` | `None` | preferred: a `Postgres` adapter or a function returning `Postgres | None`, so `auth` shares the App's single engine and pool/timeout limits |
| `database_url` | `None` | legacy fallback: a function returning the database URL (used only when `postgres` is omitted; builds a `Postgres` with default limits) |
| `redis_url`, `key_prefix` | — | each a function that returns the value when a request needs it |
| `session_seconds` | 7 days | how long a session lasts |
| `cookie_name` | `session` | the session cookie |
| `registration` | `open` | who may sign up: `open` anyone; `first` only while there is no account; `closed` nobody, and there is no `/register` |
| `login_limit` | `10/5minutes` | attempts for one email from one client address; one rate |
| `account_login_limit` | `30/5minutes` | attempts for one email across all client addresses; one rate, or `None` to turn the per-account cap off |
| `register_limit` | `20/hour` | sign-ups from one client address; one rate |
| `client_address` | the peer of the connection | a function of the request that names the caller |
| `hooks` | none | a class with methods of the library's `UserManager` |
| `api_keys` | `False` | when `True`, mounts personal API key routes and enables `.current_api_key` using the App's `api_keys` table |

```python
from fastapi import Depends, FastAPI
from infra2_sdk.auth import Auth, AuthUser
from infra2_sdk.storage import Postgres

db = Postgres.from_env()
auth = Auth(
    postgres=lambda: db,
    redis_url=lambda: settings().redis_url,
    key_prefix=lambda: "app:auth:",
)
app = FastAPI()
app.include_router(auth.router, prefix="/api/users")


@app.post("/api/notes")
def add_note(user: AuthUser = Depends(auth.current_user)) -> None:
    ...  # user.id owns the note; show others user.display_name, never user.email
```

A route without `current_user` stays public. Checking that a user owns what they change is the
App's job: put `owner_id = user.id` in the `WHERE` of each change.

## Routes

| Method and path (under the prefix) | Body | Answer |
|---|---|---|
| `POST /register` | JSON `email`, `password`, `display_name` | 201 with the account; 400 for a used email or a weak password; 422 for a wrong field; 403 when `registration` is `first` and there is an account |
| `POST /login` | form `username` (the email), `password` | 204 and the session cookie; 400 for either being wrong |
| `POST /logout` | — | 204; the session of this cookie is gone |
| `POST /bearer/login` | form `username` (the email), `password` | 200 JSON `{"access_token", "token_type": "bearer"}` on the same Redis sessions; 400 for either being wrong |
| `POST /bearer/logout` | `Authorization: Bearer <token>` | 204; the session of this token is gone (never accepts cookies) |
| `POST /logout-all` | — | 204; every session (cookie and bearer) and API key of the account is gone |
| `GET /me` | — | the account |
| `PATCH /me` | JSON `display_name`, nothing else | the account; 422 for any other field |
| `POST /me/password` | JSON `old_password`, `new_password` | 204 and a new session cookie (or 200 with a new bearer token when called with `Bearer`); every other session and API key is gone; 400 for a wrong old password or a weak new one |
| `DELETE /me` | JSON `password` | 204; the account, its sessions and its API keys are gone; 400 for a wrong password; 409 while a row of the App names the account |
| `POST /api-keys` | JSON `name`, `password`, optional `scope`, `expires_at` | 201 with key metadata and plaintext `key` **once** (when `api_keys=True`); session-only (API key gets 403) |
| `GET /api-keys` | — | 200 list of the user's keys without `key` or `key_hash` (when `api_keys=True`); session-only (API key gets 403) |
| `DELETE /api-keys/{key_id}` | — | 204 revokes the key (404 if not owned; when `api_keys=True`); session-only (API key gets 403) |

`/register`, `/login`, `/bearer/login`, `/me/password`, `/api-keys` and `DELETE /me` answer 429
with `Retry-After` after too many attempts.

A password is 8 to 128 characters and not the email. A `display_name` is 1 to 40 printable
characters. No route makes a superuser, verifies an address or changes an email, and a new
password or the deletion of the account needs the old password: a stolen session alone does
neither.

## The table

The App's migration makes it; the module runs no DDL. More columns are the App's own, and each
needs a default or allows NULL.

```sql
CREATE TABLE users (
    id              uuid PRIMARY KEY,
    email           text NOT NULL,
    hashed_password text NOT NULL,
    is_active       boolean NOT NULL DEFAULT true,
    is_superuser    boolean NOT NULL DEFAULT false,
    is_verified     boolean NOT NULL DEFAULT false,
    display_name    text NOT NULL
);
CREATE UNIQUE INDEX ix_users_email_lower ON users (lower(email));
```

A table of the App that names an account declares `REFERENCES users (id) ON DELETE CASCADE`, or
the App removes its rows in `on_before_delete`. Otherwise `DELETE /me` answers 409 and the account
stays, after `on_before_delete` has run.

When `api_keys=True`, the App's migration also creates `api_keys`:

```sql
CREATE TABLE api_keys (
    id         uuid PRIMARY KEY,
    user_id    uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    name       text NOT NULL,
    prefix     text NOT NULL,
    key_hash   text NOT NULL UNIQUE,
    scope      text,
    expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX ix_api_keys_user_id ON api_keys (user_id);
```

## Personal API keys

When `api_keys=True`, users can mint personal API keys prefixed with `i2k_` (random 256-bit
token, stored only as a SHA-256 hex digest in `api_keys.key_hash` with a short non-secret
`prefix` for display). The plaintext key is returned once by `POST /api-keys` and never stored or
logged.

- **Strict separation from sessions:** `current_user` always refuses `Authorization: Bearer i2k_...`
  with 401 (never hits Redis and never falls back to a session cookie). Routes that accept keys
  depend on `auth.current_api_key`, which returns an object with `user` (`AuthUser`), `scope`
  (opaque string or `None`, not enforced by the SDK), `key_id`, and `name`. It rejects missing,
  cookie-only, non-`i2k_` bearer, revoked, expired, and disabled-user keys with 401, and skips
  `same_origin` checks.
- **Session-only management:** `POST /api-keys`, `GET /api-keys`, and `DELETE /api-keys/{key_id}`
  require a cookie or bearer session. Calling any of them with `Authorization: Bearer i2k_...`
  returns 403. Creating a key requires the current `password` (counted in the signed-in user's
  `confirm` bucket using `login_limit`, independent of `account_login_limit`). Out-of-range
  `expires_at` values (outside `1970-01-01T00:00:00Z` through `9999-12-31T23:59:59.999999Z` in UTC)
  are rejected with 422 before any row is stored.
- **Automatic revocation:** every act that ends all sessions revokes every active key of the
  account: `POST /me/password`, password reset, `POST /logout-all`, operator `disable` and
  `password`, and `DELETE /me` (`ON DELETE CASCADE`). Keys of a disabled user are also refused
  with 401 independently. If `api_keys=True` is deployed before the `api_keys` migration has run,
  `POST /logout-all`, password changes/resets, and operator `disable` log a warning and still end
  sessions or disable the account (using a savepoint).

```python
from fastapi import Depends, FastAPI
from infra2_sdk.auth import Auth
from infra2_sdk.storage import Postgres

db = Postgres.from_env()
auth = Auth(
    postgres=lambda: db,
    redis_url=lambda: settings().redis_url,
    key_prefix=lambda: "app:auth:",
    api_keys=True,
)
app = FastAPI()
app.include_router(auth.router, prefix="/api/users")


@app.get("/api/export")
def export_data(principal=Depends(auth.current_api_key)) -> dict[str, str | None]:
    # Enforce scope in the App; the SDK treats it as opaque metadata.
    return {"owner": str(principal.user.id), "key": principal.name, "scope": principal.scope}
```

## Limits on attempts

A sliding window in Redis (the [`limits`](https://limits.readthedocs.io/) package), one for all
replicas. An attempt is counted before the password is read, so guesses sent at once count too.
The right password of an account that is not disabled clears the count of that email and caller,
as well as the per-account count.
The password that a change, a deletion, or API key creation asks for is counted in a separate
per-user confirmation bucket (`confirm`, using `login_limit`), so wrong sign-ins from other
addresses cannot lock an already signed-in user out of `POST /me/password`, `DELETE /me`, or
`POST /api-keys`. The email is lowered as the database does for its lookup, so each spelling that
finds an account shares its count. A key holds a digest of the email and the address, not the
values. `account_login_limit` adds a second, higher per-account cap independent of caller address
(checked after `login_limit`, so one noisy caller cannot spend the account-wide budget past
`login_limit` while rotating client addresses still hit `account_login_limit`).

**Residual delay and turning off the per-account cap.** With the default
`account_login_limit="30/5minutes"`, an outsider sending 30 wrong passwords across 3 or more client
addresses can still delay **new sign-ins** to that email (`/login` and `/bearer/login`) for the
rest of the window; already signed-in actions (`POST /me/password`, `DELETE /me`, `POST /api-keys`)
stay unaffected. To disable the per-account cap and rely only on `login_limit` (per email and
caller address), pass `account_login_limit=None` to `Auth(...)`.

**Behind a proxy, name the caller.** The peer of the connection is then the proxy, so all callers
share one address: someone else can use up the attempts for an email, and the sign-up limit counts
everyone together. Either tell uvicorn to trust the proxy (set `FORWARDED_ALLOW_IPS` to the
addresses of the proxy), or pass a `client_address` that reads a header which the proxy sets and a
caller cannot.

**Do not trust a client-supplied `X-Forwarded-For`.** Next.js keeps an incoming
`X-Forwarded-For` header (`x-forwarded-for ??=` in `request-origin.ts`). If you pass requests
through a Next.js `/api/*` proxy, either:

- **Replace at the edge proxy:** terminate client traffic at a reverse proxy that unconditionally
  overwrites (never appends to) `X-Forwarded-For`, and restrict `FORWARDED_ALLOW_IPS` or
  `client_address` to that proxy's address; or
- **Strip in Next.js and do not trust it in the API:** delete `X-Forwarded-For` (along with
  `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Real-IP`, and `Forwarded`) before forwarding, as
  `starter/web/src/app/api/[...path]/proxy.ts` does, and leave the API trusting only the peer
  address or a header overwritten by a trusted edge proxy.

Never append a client's `X-Forwarded-For` or forward it untouched: a caller could send a new value
on each request to bypass `login_limit` and `register_limit`.

These limits do not stop one caller that tries a few passwords on many emails. A limit for each
address at the proxy does.

## Sessions and safety

- A session is a random token in Redis, `<key_prefix>session:<token>` with the user's id and a
  mark of the password it was opened with, for `session_seconds`. The cookie backend sets a
  `Secure`, `HttpOnly`, `SameSite=Lax` cookie, so a browser needs HTTPS (or `localhost`). The
  bearer backend issues tokens on the same Redis session store under `/bearer/login` and
  `/bearer/logout`.
- When a request carries an `Authorization: Bearer ...` header (case-insensitive scheme), it is
  authenticated exclusively against the bearer backend: an invalid, empty, duplicate, or revoked
  bearer token answers 401 and **never** falls back to a session cookie.
- A new password ends every earlier session (cookie and bearer), however it was set, also one that
  was being opened at that moment. So does a newer hash of the same password, which the library
  writes at a sign-in after an upgrade strengthens its hashing. `<key_prefix>sessions:<user id>`
  lists the sessions of an account, for the end of all of them without a new password.
- A password is written only over the one that was read: of two changes at once, one is refused.
- A cookie-backed request that changes data (any method other than `GET`, `HEAD`, `OPTIONS`) on
  the account routes or a route with `current_user` is checked like Go's `http.CrossOriginProtection`:
  when `Sec-Fetch-Site` is present (case-insensitive, trimmed), `same-origin` and `none` pass and
  any other value (such as `cross-site`, `same-site`, or an unknown value) gets 403. Only when
  `Sec-Fetch-Site` is absent does the check fall back to comparing `Origin` against `Host` (a
  foreign `Origin` gets 403; an omitted `Origin` passes). Requests authenticated via
  `Authorization: Bearer` are exempt from this origin check because they do not rely on ambient
  cookies; `/register`, `/login`, and `/logout` always enforce it, and `/bearer/login` and
  `/bearer/logout` enforce it when no `Authorization: Bearer` header is present (so cross-site
  browser posts to `/bearer/login` get 403 before any attempt is counted, while non-browser
  clients omitting `Sec-Fetch-Site` and `Origin` still sign in). A reverse proxy in front of the
  App must keep `Sec-Fetch-Site`, `Cookie` and
  `Authorization`, and must keep `Origin` and `Host` for clients that omit `Sec-Fetch-Site`.
  `X-Forwarded-Host` is **not** trusted.
- A deleted or inactive account is refused at once, whatever its sessions.
- Signing in again keeps the earlier sessions, so a person can use several browsers.
- A password hash is slow on purpose. Registration, sign-in and a change of the password hash on
  two threads of their own, so the App answers other requests in the meantime.
- `POST /register` says when an email has an account, as sign-up without mail must.
- Without a database or Redis address, or when a store is unreachable, loses its connection, or
  times out (via `storage.unavailable_store`): 503, `Account store unavailable`, with one
  redacted warning line. Schema errors, constraint violations, statement timeouts, deadlocks, and
  Redis auth or command errors are not 503.
- The logger `infra2_sdk.auth` writes `auth event=<name> user=<id or ->` with no email and no
  address: `registered`, `registration_refused`, `signed_in`, `sign_in_failed`, `login_limited`,
  `login_account_limited`, `confirm_failed`, `confirm_limited`, `register_limited`,
  `password_changed`, `password_reset`,
  `signed_out_everywhere`, `account_deleted`, and the operator's `account_create`,
  `account_password`, `account_disable`, `account_enable`.

## Hooks and the other routers of the library

`hooks` is a plain class with methods of the library's
[`UserManager`](https://fastapi-users.github.io/fastapi-users/latest/configuration/user-manager/),
such as `on_after_register`, `on_after_login`, `on_before_delete` and `on_after_delete`. `self` is
the manager of one request, so a value can pass from one hook to the next. `validate_password` is
the exception: it also runs on a hashing thread, on another manager with an event loop of its own,
so it keeps nothing in `self` for other hooks and uses no connection of the request.

```python
class Hooks:
    async def on_before_delete(self, user, request=None):
        self.picture = await read_picture_key(user.id)

    async def on_after_delete(self, user, request=None):
        await remove_picture(self.picture)


auth = Auth(..., hooks=Hooks)
```

A `validate_password` of the App replaces the rules above unless it calls `super()`.
`on_after_update` is also called after a change of the password, and, as in the library, the new
password is in its `update_dict`: do not log that dict.

`auth.library` gives the routers that `router` does not include. For the reset of a forgotten
password: set `reset_password_token_secret` in `hooks`, send the mail in
`on_after_forgot_password`, and include `auth.library.get_reset_password_router()`; a reset then
ends every session. A router that the App includes this way has no limit and no origin check of
this module.

## The operator

Run it where the App runs, with its environment. `app:AUTH` is the module and the name of the
App's `Auth`.

```bash
python -m infra2_sdk.auth app:AUTH create --email someone@example.com --name Someone
```

The actions are `create`, `password`, `disable` and `enable`. The password comes from the
terminal or the first line of a pipe, never from an argument. `password`, `disable` and `enable`
end every session of the account. When Redis does not answer, `password` and `enable` change
nothing and `disable` still disables. The `registration` policy does not bind the operator.

FastAPI Users is in maintenance mode: it gets security and dependency updates, no new features.
