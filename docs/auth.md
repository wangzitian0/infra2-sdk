# `infra2_sdk.auth`

An App lets people register and sign in with an email and a password. [FastAPI Users](https://fastapi-users.github.io/fastapi-users/)
does the passwords (argon2), the sessions, the routes and, with its SQLAlchemy adapter, the table;
this module connects it to the App's Postgres and Redis. Install the extra `auth`. It needs
SQLAlchemy 2.0: the adapter does not take 2.1.

This module adds what the library does not have: a change of the password that asks for the old
one, the end of every session of an account, the deletion of one's own account, limits on
attempts, a sign-up policy, a check of the page's origin, password hashing off the event loop,
503 for a store that does not answer, a log line for each event and a command for the operator.

**Not here:** the login wall of the platform (the access gate in front of the App), sign-in with
another provider (OAuth), mail to a user (so no address is verified, and the operator sets a
forgotten password), roles, a second factor, API tokens, and any other field of a user, such as an
avatar (the App adds its own column).

## Public names

| Name | Takes | Gives |
|---|---|---|
| `Auth` | the arguments below | `.router`: the account routes; `.current_user`: a FastAPI dependency; `.cookie_name`; `.library`: the `FastAPIUsers` object, for the other routers of the library |
| `AuthUser` | — | one account: `id`, `email`, `hashed_password`, `is_active`, `is_superuser`, `is_verified`, `display_name` |

| Argument of `Auth` | Default | Means |
|---|---|---|
| `database_url`, `redis_url`, `key_prefix` | — | each a function that returns the value when a request needs it |
| `session_seconds` | 7 days | how long a session lasts |
| `cookie_name` | `session` | the session cookie |
| `registration` | `open` | who may sign up: `open` anyone; `first` only while there is no account; `closed` nobody, and there is no `/register` |
| `login_limit` | `10/5minutes` | attempts for one email from one client address |
| `register_limit` | `20/hour` | sign-ups from one client address |
| `client_address` | the peer of the connection | a function of the request that names the caller |
| `hooks` | none | a class with methods of the library's `UserManager` |

```python
from fastapi import Depends, FastAPI
from infra2_sdk.auth import Auth, AuthUser

auth = Auth(
    database_url=lambda: settings().database_url,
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
| `POST /logout-all` | — | 204; every session of the account is gone |
| `GET /me` | — | the account |
| `PATCH /me` | JSON `display_name`, nothing else | the account; 422 for any other field |
| `POST /me/password` | JSON `old_password`, `new_password` | 204 and a new session cookie; every other session is gone; 400 for a wrong old password or a weak new one |
| `DELETE /me` | — | 204; the account and its sessions are gone |

`/register`, `/login` and `/me/password` answer 429 with `Retry-After` after too many attempts.

A password is 8 to 128 characters and not the email. A `display_name` is 1 to 40 printable
characters. No route makes a superuser, verifies an address or changes an email: a stolen session
cannot take the account over, since a new password needs the old one.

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

## Limits on attempts

A sliding window in Redis (the [`limits`](https://limits.readthedocs.io/) package), one for all
replicas. An attempt is counted before the password is read, so guesses sent at once count too.
The right password clears the count of that email and caller. The old password of a change counts
as a sign-in. A key holds a digest of the email and the address, not the values.

**Behind a proxy, name the caller.** The peer of the connection is then the proxy, so all callers
share one address: someone else can use up the attempts for an email, and the sign-up limit counts
everyone together. Either tell uvicorn to trust the proxy (set `FORWARDED_ALLOW_IPS` to the
addresses of the proxy), or pass a `client_address` that reads a header which the proxy sets and a
caller cannot.

These limits do not stop one caller that tries a few passwords on many emails. A limit for each
address at the proxy does.

## Sessions and safety

- A session is a random token in Redis, `<key_prefix>session:<token>` with the user's id, for
  `session_seconds`. `<key_prefix>sessions:<user id>` lists them, so that all can end. The cookie
  is `Secure`, `HttpOnly` and `SameSite=Lax`, so a browser needs HTTPS (or `localhost`).
- A request that changes data and has an `Origin` of another host gets 403: the account routes, and
  each route with `current_user`. A proxy in front of the App must keep the `Host` header.
- A deleted or inactive account is refused at once, whatever its sessions.
- Signing in again keeps the earlier sessions, so a person can use several browsers.
- A password hash is slow on purpose. Registration, sign-in and a change of the password hash on
  two threads of their own, so the App answers other requests in the meantime.
- `POST /register` says when an email has an account, as sign-up without mail must.
- Without a database or Redis address, or when a store does not answer: 503, `Account store
  unavailable`.
- The logger `infra2_sdk.auth` writes `auth event=<name> user=<id or ->` with no email and no
  address: `registered`, `registration_refused`, `signed_in`, `sign_in_failed`, `login_limited`,
  `register_limited`, `password_changed`, `password_reset`, `signed_out_everywhere`,
  `account_deleted`, and the operator's `account_create`, `account_password`, `account_disable`,
  `account_enable`.

## Hooks and the other routers of the library

`hooks` is a plain class with methods of the library's
[`UserManager`](https://fastapi-users.github.io/fastapi-users/latest/configuration/user-manager/),
such as `on_after_register`, `on_after_login`, `on_before_delete` and `on_after_delete`. `self` is
the manager of one request, so a value can pass from one hook to the next:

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
terminal or the first line of a pipe, never from an argument. `password` and `disable` end every
session of the account. The `registration` policy does not bind the operator.

FastAPI Users is in maintenance mode: it gets security and dependency updates, no new features.
