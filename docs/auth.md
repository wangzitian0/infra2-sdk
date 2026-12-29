# `infra2_sdk.auth`

An App lets people register and sign in with an email and a password. [FastAPI Users](https://fastapi-users.github.io/fastapi-users/)
does the passwords (argon2), the sessions and the routes; this module connects it to the App's
Postgres and Redis. Install the extra `auth`.

**Not here:** the login wall of the platform (the access gate in front of the App), sign-in with
another provider (OAuth), mail to a user (no address is verified), a change or reset of a password
or email, roles, and any other field of a user, such as an avatar (the App adds its own column).

## Public names

| Name | Takes | Gives |
|---|---|---|
| `Auth` | `database_url`, `redis_url`, `key_prefix`: each a function that returns the value when a request needs it; `session_seconds` (7 days); `cookie_name` (`session`) | `.router`: the account routes; `.current_user`: a FastAPI dependency; `.cookie_name` |
| `AuthUser` | — | one account: `id`, `email`, `hashed_password`, `is_active`, `is_superuser`, `is_verified`, `display_name` |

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
| `POST /register` | JSON `email`, `password`, `display_name` | 201 with the account; 400 for a used email or a weak password; 422 for a wrong field |
| `POST /login` | form `username` (the email), `password` | 204 and the session cookie; 400 for either being wrong |
| `POST /logout` | — | 204; the session is gone from Redis |
| `GET /me` | — | the account |
| `PATCH /me` | JSON `display_name`, nothing else | the account; 422 for any other field |

A password is 8 to 128 characters and not the email. A `display_name` is 1 to 40 printable
characters. No route makes a superuser, verifies an address, or changes an email or a password: a
stolen session cannot take the account over. A later change route would ask for the old password
and end the other sessions.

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

## Sessions and safety

- A session is a random token in Redis, `<key_prefix>session:<token>` with the user's id, for
  `session_seconds`. The cookie is `Secure`, `HttpOnly` and `SameSite=Lax`, so a browser needs
  HTTPS (or `localhost`).
- A request that changes data and has an `Origin` of another host gets 403: the account routes, and
  each route with `current_user`. A proxy in front of the App must keep the `Host` header.
- A deleted or inactive account is refused at once, whatever its sessions.
- Signing in again keeps the earlier sessions, so a person can use several browsers. `POST /logout`
  ends the session of its cookie.
- A password hash is slow on purpose. Registration and sign-in hash on two threads of their own,
  so the App answers other requests in the meantime; a flood of sign-ins queues behind them.
- `POST /register` says when an email has an account, as sign-up without mail must.
- Without a database or Redis address, or when a store does not answer: 503, `Account store
  unavailable`.
- The module has **no rate limit**. An App that is open to the internet adds one before
  `/login` and `/register`, or has its proxy do it.

FastAPI Users is in maintenance mode: it gets security and dependency updates, no new features.
