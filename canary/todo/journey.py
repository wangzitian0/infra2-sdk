"""One user journey against a running Canary Todo, under one trace id. Standard library only.

    python journey.py <base_url> [--read-only | --summary | --seed] [--no-presigned-fetch]

Steps, as one user renovating a flat would take them: health; register and sign in; open a session
and keep a view; create a task, take a new name and see it on the task; see the task under "mine";
a second account cannot change or delete it, and nobody signed out can; move its due date, complete
it; ask for a reminder in ten seconds; upload an avatar, download it through the App, open its
signed URL, delete it; wait for the reminder; delete the task; check that both are gone; end the
session; sign out; delete the accounts. A failed step does not stop the later ones, so the cleanup
runs. `COMPONENT_STEPS` names the steps of each component. `--read-only` sends GETs only (health
and list) and signs in to nothing. `--summary` adds the demo data (`demo_data.py`) and the weekly
report, which calls a model and, behind a login wall, fails. `--seed` only makes the demo data,
for the account of `JOURNEY_EMAIL` and `JOURNEY_PASSWORD`, which it keeps. The signed URL is
opened too, unless `--no-presigned-fetch` says that this machine cannot reach the object store.

The accounts of a run are new ones, `journey-...@example.com`, with random passwords, and the run
deletes them: it leaves no task, file or account behind. `JOURNEY_ADDRESS` gives another form of
the address, with `{name}` before the `@`: a real mail provider refuses `example.com`, so a
deployed slot names a test inbox of its provider, such as `delivered+{name}@resend.dev`.

Google sign-in depends on what the App has. With a stand-in provider the step `oauth_login` takes
the whole round trip. With the real Google it only asks the App for an authorize URL: a script
cannot sign in on that page. A step, or a part of it, that a run cannot check is never silent: its
detail says `NOT CHECKED` and its `not_checked` says why.

Behind an access gate that wants request headers, put them in `JOURNEY_HEADERS` as a JSON object
of strings. They go to the origin of <base_url> only.

Each request carries a W3C `traceparent` with the trace id of the run, sampled, so that the
server spans of the run can be found in the monitoring. The health route makes no span.

Prints one JSON line, `{"trace_id", "started_at", "finished_at", "ok",
"steps": [{"name", "ok", "detail", "not_checked"?}]}`. Exit 0 when no step failed, else 1.
`check.py` runs this and then reads back what the run left.
"""

from __future__ import annotations

import argparse
import base64
import http.cookiejar
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from demo_data import PROJECT, TASKS, demo_tasks
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from demo_data import PROJECT, TASKS, demo_tasks

# The smallest PNG: one pixel.
PICTURE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAC"
    "hwGA60e6kgAAAABJRU5ErkJggg=="
)
REMINDER_SECONDS = 10
REMINDER_TIMEOUT_SECONDS = 45.0
# The demo data is made again when it ends less than a week from today.
DEMO_LAST_DAY = max(due for _, due, _ in TASKS)
DEMO_FRESH_DAYS = 7
TIMEOUT_SECONDS = 30.0
SUMMARY_TIMEOUT_SECONDS = 90.0
USER_AGENT = "canary-todo-journey/1.0"
ADDRESS_FORM = "{name}@example.com"
# The authorize page of the real Google. Another host is a stand-in: the round trip is taken.
GOOGLE_HOST = "accounts.google.com"


class _Failed(Exception):
    """A step did not get what it wants. The message is the detail of the step."""


class _NotChecked(Exception):
    """This run cannot check a step, or a part of it. The message says why; ``done`` says what of
    the step it did check."""

    def __init__(self, why: str, done: str = "") -> None:
        super().__init__(why)
        self.done = done


class _CannotTell(Exception):
    """A step that ran its request but cannot read the external result (no reader/real IdP)."""

    def __init__(self, why: str, done: str = "") -> None:
        super().__init__(why)
        self.done = done


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None  # a login wall answers with its status, not with its login page


_OPENER = urllib.request.build_opener(_NoRedirect())


def _check(passed: bool, detail: str) -> None:
    if not passed:
        raise _Failed(detail)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# A header name of HTTP. A value is printable ASCII: http.client prints one that it refuses.
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")


def _origin(url: str) -> tuple[str, str]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.netloc


def _gate_headers() -> dict[str, str]:
    """`JOURNEY_HEADERS`. An error names the variable and never its value: it holds a secret."""
    raw = os.environ.get("JOURNEY_HEADERS", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = None
    if not isinstance(value, dict) or not all(
        _HEADER_NAME.fullmatch(name)
        and name.lower() != "cookie"  # the journey holds its own session cookie
        and isinstance(v, str)
        and v.isascii()
        and v.isprintable()
        for name, v in value.items()
    ):
        raise ValueError("JOURNEY_HEADERS is not a JSON object of printable headers, no Cookie")
    return value


def _address_form() -> str:
    """`JOURNEY_ADDRESS`, or `ADDRESS_FORM`. ``{name}`` keeps the accounts of a run apart."""
    form = os.environ.get("JOURNEY_ADDRESS", "").strip() or ADDRESS_FORM
    local, _, domain = form.partition("@")
    if local.count("{name}") != 1 or not domain or "@" in domain or "{name}" in domain:
        raise ValueError("JOURNEY_ADDRESS is an address with {name} once before the @")
    return form


def _app_opener() -> urllib.request.OpenerDirector:
    """A client with its own cookies. The session cookie of the App is `Secure`, and a run inside
    the container meets the App on plain HTTP, so the jar sends it there too. This client is for
    the origin of the App only."""
    policy = http.cookiejar.DefaultCookiePolicy(secure_protocols=("https", "wss", "http"))
    jar = http.cookiejar.CookieJar(policy)
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPCookieProcessor(jar))
    opener.jar = jar  # type: ignore[attr-defined]
    return opener


def run(
    base_url: str,
    *,
    read_only: bool = False,
    summary: bool = False,
    seed_only: bool = False,
    fetch_presigned: bool = True,
    skip_steps: Collection[str] = (),
) -> dict[str, Any]:
    """Run the journey and return its report."""
    skipped_steps = set(skip_steps)
    base = base_url.rstrip("/")
    gate = _gate_headers()
    kept = (os.environ.get("JOURNEY_EMAIL", ""), os.environ.get("JOURNEY_PASSWORD", ""))
    if seed_only and not all(kept):
        raise ValueError("--seed needs JOURNEY_EMAIL and JOURNEY_PASSWORD: it keeps the account")
    trace_id = secrets.token_hex(16)
    started_at = _now()
    title = f"journey {trace_id}"
    made: dict[str, Any] = {}
    password_of: dict[str, str] = {}  # the password of an account that changed its own
    steps: list[dict[str, Any]] = []
    app_opener, other_opener, stranger = _app_opener(), _app_opener(), _app_opener()
    form = _address_form()

    def address(name: str) -> str:
        return form.replace("{name}", name)

    # The accounts of this run. `--seed` uses the one that it keeps.
    email, password = kept if seed_only else (address(f"journey-{trace_id}"), "")
    password = password or secrets.token_urlsafe(18)
    other_email = address(f"journey-other-{trace_id}")
    name = f"Journey {trace_id[:6]}"

    def send_full(
        method: str,
        url: str,
        data: bytes | None = None,
        content_type: str = "",
        timeout: float = TIMEOUT_SECONDS,
        extra: Mapping[str, str] | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> tuple[int, Any, bytes]:
        # The session cookie and the gate headers go to the App only, not to the object store of a
        # presigned URL or an OAuth provider. No redirect is followed, so none of them travels on.
        to_app = _origin(url) == _origin(base)
        headers = {
            "User-Agent": USER_AGENT,
            "traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01",
            **(extra or {}),
            **(gate if to_app else {}),
        }
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = (opener or app_opener) if to_app else _OPENER
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    def send(
        method: str,
        url: str,
        data: bytes | None = None,
        content_type: str = "",
        timeout: float = TIMEOUT_SECONDS,
        extra: Mapping[str, str] | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> tuple[int, bytes]:
        status, _headers, body = send_full(
            method,
            url,
            data=data,
            content_type=content_type,
            timeout=timeout,
            extra=extra,
            opener=opener,
        )
        return status, body

    def call(method: str, path: str, *, status: int = 200, json_body: Any = None, **kw: Any) -> Any:
        """One API request: the JSON body of an answer that has the wanted status."""
        if json_body is not None:
            kw |= {"data": json.dumps(json_body).encode(), "content_type": "application/json"}
        got, body = send(method, base + path, **kw)
        _check(got == status, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        return json.loads(body) if body else None

    def account(email: str, opener: urllib.request.OpenerDirector | None = None) -> None:
        secret = password_of.get(email, password)
        form = urllib.parse.urlencode({"username": email, "password": secret}).encode()
        call(
            "POST",
            "/api/users/login",
            status=204,
            data=form,
            content_type="application/x-www-form-urlencoded",
            opener=opener,
        )

    def register(
        email: str, shown: str, opener: urllib.request.OpenerDirector | None = None
    ) -> Any:
        body = {"email": email, "password": password, "display_name": shown}
        return call("POST", "/api/users/register", status=201, json_body=body, opener=opener)

    def need(name: str) -> Any:
        _check(name in made, f"not run: an earlier step made no {name}")
        return made[name]

    def todo_ids() -> list[int]:
        return [row["id"] for row in call("GET", "/api/todos")]

    def avatar_url() -> str:
        return f"{base}{need('avatar')}"

    def presigned_url() -> str:
        return call("GET", f"/api/users/{need('user')}/avatar/link")["url"]

    def register_account() -> str:
        made["user"] = register(email, name)["id"]
        return "registered"

    def login() -> str:
        need("user")
        account(email)
        _check(call("GET", "/api/users/me")["id"] == made["user"], "another user is signed in")
        return "signed in"

    def _read_mail_token(recipient: str, path_marker: str, *, after_count: int = 0) -> str:
        mail_url = os.environ.get("TESTKIT_MAIL_URL", "").strip().rstrip("/")
        if not mail_url:
            raise _CannotTell(
                "TESTKIT_MAIL_URL is not set: cannot read mail token from mailbox",
                done="requested account mail",
            )
        pattern = re.compile(rf"{re.escape(path_marker)}\?token=([A-Za-z0-9._~%+-]+)")
        deadline = time.monotonic() + 15.0
        target = recipient.lower()
        while True:
            try:
                req = urllib.request.Request(
                    f"{mail_url}/received", headers={"User-Agent": USER_AGENT}
                )
                with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                messages = payload.get("messages") or []
                for message in reversed(messages[after_count:]):
                    to_list = [str(addr).lower() for addr in (message.get("to") or [])]
                    if to_list and target not in to_list:
                        continue
                    text = str(message.get("body") or "")
                    match = pattern.search(text)
                    if match:
                        return urllib.parse.unquote(match.group(1))
            except Exception as exc:  # noqa: BLE001
                if time.monotonic() >= deadline:
                    raise _CannotTell(
                        f"could not read mail stand-in ({type(exc).__name__})",
                        done="requested account mail",
                    ) from None
            if time.monotonic() >= deadline:
                raise _Failed(f"no {path_marker} mail received for {recipient}")
            time.sleep(0.25)

    def _mail_count() -> int:
        mail_url = os.environ.get("TESTKIT_MAIL_URL", "").strip().rstrip("/")
        if not mail_url:
            return 0
        try:
            req = urllib.request.Request(f"{mail_url}/received", headers={"User-Agent": USER_AGENT})
            with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
                return len(json.loads(resp.read().decode("utf-8")).get("messages") or [])
        except Exception:  # noqa: BLE001
            return 0

    def verify_email() -> str:
        need("user")
        before = _mail_count()
        got, body = send(
            "POST",
            f"{base}/api/users/request-verify-token",
            data=json.dumps({"email": email}).encode(),
            content_type="application/json",
        )
        if got == 404:
            if os.environ.get("TESTKIT_MAIL_URL", "").strip():
                raise _Failed(
                    "HTTP 404: account mail routes not mounted "
                    "(needs APP_PUBLIC_URL, AUTH_TOKEN_SECRET, NOTIFY_URLS mail=)"
                )
            raise _CannotTell("account mail routes are not mounted (HTTP 404)")
        _check(got == 202, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        token = _read_mail_token(email, "/verify-email", after_count=before)
        verified = call("POST", "/api/users/verify", status=200, json_body={"token": token})
        _check(verified.get("is_verified") is True, f"unexpected /verify reply: {verified}")
        return "email verified"

    def reset_password() -> str:
        need("user")
        before = _mail_count()
        got, body = send(
            "POST",
            f"{base}/api/users/forgot-password",
            data=json.dumps({"email": email}).encode(),
            content_type="application/json",
        )
        if got == 404:
            if os.environ.get("TESTKIT_MAIL_URL", "").strip():
                raise _Failed(
                    "HTTP 404: account mail routes not mounted "
                    "(needs APP_PUBLIC_URL, AUTH_TOKEN_SECRET, NOTIFY_URLS mail=)"
                )
            raise _CannotTell("account mail routes are not mounted (HTTP 404)")
        _check(got == 202, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        token = _read_mail_token(email, "/reset-password", after_count=before)
        reset_pw = secrets.token_urlsafe(18)
        call(
            "POST",
            "/api/users/reset-password",
            status=200,
            json_body={"token": token, "password": reset_pw},
        )
        password_of[email] = reset_pw
        account(email)
        return "password reset and signed in"

    def health() -> str:
        body = call("GET", "/api/health")
        state = body.get("status")
        _check(state == "healthy", f"status={state!r} reasons={body.get('reasons')!r}")
        return "status=healthy"

    def session_start() -> str:
        body = call("GET", "/api/session")
        _check(body["new"] is True, "the App gave an old session to a new client")
        jar = app_opener.jar  # type: ignore[attr-defined]
        made["session"] = next((c.value for c in jar if c.name == "todo_session"), "")
        _check(bool(made["session"]), "no session cookie")
        return f"view={body['view']}"

    def session_view() -> str:
        need("session")
        call("PUT", "/api/session", json_body={"view": "next_week"})
        body = call("GET", "/api/session")
        _check(body["view"] == "next_week" and body["new"] is False, f"read back {body}")
        return "view=next_week"

    def session_end() -> str:
        cookie = {"Cookie": f"todo_session={need('session')}"}
        call("DELETE", "/api/session")
        got, _ = send(
            "PUT",
            base + "/api/session",
            data=b'{"view": "all"}',
            content_type="application/json",
            extra=cookie,
            opener=stranger,
        )
        _check(got == 404, f"HTTP {got}: the ended session still answers")
        return "ended"

    def due(days: int) -> str:
        day = datetime.now(UTC) + timedelta(days=days)
        return day.strftime("%Y-%m-%dT12:00:00Z")

    def create_todo() -> str:
        made["todo"] = call(
            "POST",
            "/api/todos",
            status=201,
            json_body={"title": title, "project": "journey", "due_at": due(1)},
        )["id"]
        return f"id={made['todo']}"

    def move_todo() -> str:
        wanted = due(3)
        body = call("PATCH", f"/api/todos/{need('todo')}", json_body={"due_at": wanted})
        _check(body["due_at"] == wanted, f"due_at={body['due_at']}, not {wanted}")
        return f"due_at={wanted}"

    def list_todos() -> str:
        ids = todo_ids()
        if not read_only:
            _check(need("todo") in ids, "the new todo is not in the list")
        return f"{len(ids)} todo(s)"

    def update_todo() -> str:
        body = call("PATCH", f"/api/todos/{need('todo')}", json_body={"completed": True})
        _check(body["completed"] is True, "the todo is not completed")
        _check(bool(body["completed_at"]), "the completed todo has no completed_at")
        return "completed=true"

    def remind() -> str:
        body = call(
            "POST",
            f"/api/todos/{need('todo')}/remind",
            status=202,
            json_body={"seconds": REMINDER_SECONDS},
        )
        made["reminder"] = body["remind_at"]
        return f"remind_at={body['remind_at']}"

    def reminder() -> str:
        need("reminder")
        deadline = time.monotonic() + REMINDER_TIMEOUT_SECONDS
        while True:
            rows = {row["id"]: row for row in call("GET", "/api/todos")}
            if delivered := rows[made["todo"]]["reminded_at"]:
                return f"delivered at {delivered}"
            _check(
                time.monotonic() < deadline,
                f"no reminder after {REMINDER_TIMEOUT_SECONDS:.0f}s: is reminders.py running?",
            )
            time.sleep(1.0)

    def rename() -> str:
        nonlocal name
        name = f"{name} (renamed)"
        call("PATCH", "/api/users/me", json_body={"display_name": name})
        rows = {row["id"]: row for row in call("GET", "/api/todos")}
        shown = rows[need("todo")]["author_name"]
        _check(shown == name, f"the list shows {shown!r} as the author, not {name!r}")
        return "the list shows the new name"

    def mine() -> str:
        rows = call("GET", "/api/todos/mine")
        _check(need("todo") in [row["id"] for row in rows], "the new todo is not mine")
        others = [row["id"] for row in rows if row["author_id"] != made["user"]]
        _check(not others, f"mine holds the todos of others: {others}")
        return f"{len(rows)} todo(s), all mine"

    def not_mine() -> str:
        path = f"/api/todos/{need('todo')}"
        register(other_email, "Journey other", opener=other_opener)
        made["other"] = True
        account(other_email, opener=other_opener)
        for method in ("PATCH", "DELETE"):
            got, _ = send(method, base + path, opener=other_opener)
            _check(got == 403, f"HTTP {got}: another user could {method} this todo")
            got, _ = send(method, base + path, opener=stranger)
            _check(got == 401, f"HTTP {got}: a stranger could {method} this todo")
        _check(made["todo"] in todo_ids(), "the todo is gone")
        return "another user gets 403, a stranger 401"

    def seed() -> str:
        today = datetime.now(UTC).date()
        demo = [row for row in call("GET", "/api/todos/mine") if row.get("project") == PROJECT]
        days = [date.fromisoformat(row["due_at"][:10]) for row in demo if row.get("due_at")]
        if days and max(days) >= today + timedelta(days=DEMO_FRESH_DAYS):
            # The report as of the day the demo was made gives the same prompt on every run.
            made["as_of"] = (max(days) - timedelta(days=DEMO_LAST_DAY)).isoformat()
            return f"{len(demo)} demo task(s), as of {made['as_of']}"
        for row in demo:
            call("DELETE", f"/api/todos/{row['id']}")
        for body in demo_tasks(today):
            call("POST", "/api/todos", status=201, json_body=body)
        made["as_of"] = today.isoformat()
        return f"{len(TASKS)} demo task(s) made"

    def keep_account() -> str:
        got, body = send(
            "POST",
            f"{base}/api/users/register",
            data=json.dumps(
                {"email": email, "password": password, "display_name": "Demo"}
            ).encode(),
            content_type="application/json",
        )
        _check(got in (201, 400), f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        account(email)
        return "signed in to the kept account"

    def summarise() -> str:
        body = call(
            "POST",
            "/api/todos/summary",
            json_body={"limit": 50, "stream": False, "project": PROJECT, "as_of": need("as_of")},
            timeout=SUMMARY_TIMEOUT_SECONDS,
        )
        _check(body["status"] == "pass", f"status={body['status']}: {body.get('detail')}")
        return body["summary"]["headline"]

    def avatar_upload() -> str:
        answer = call("PUT", "/api/users/me/avatar", data=PICTURE, content_type="image/png")
        made["avatar"] = answer["avatar"]
        return "uploaded"

    def fetch_and_compare(url: str) -> str:
        got, body = send("GET", url)
        _check(got == 200, f"HTTP {got}")
        _check(body == PICTURE, f"got {len(body)} bytes that differ from the upload")
        return f"{len(body)} bytes match"

    def avatar_download() -> str:
        return fetch_and_compare(avatar_url())

    def avatar_link() -> str:
        need("avatar")
        made["link"] = presigned_url()
        if not fetch_presigned:
            return "URL issued, not fetched"
        return f"URL issued, {fetch_and_compare(made['link'])}"

    def avatar_delete() -> str:
        need("avatar")
        call("DELETE", "/api/users/me/avatar")
        return "deleted"

    def avatar_gone() -> str:
        got, _ = send("GET", avatar_url())
        _check(got == 404, f"HTTP {got}, not 404")
        if fetch_presigned:  # ask the store too, not only the App
            got, _ = send("GET", need("link"))
            _check(got == 404, f"the store answers HTTP {got}, not 404")
        return "HTTP 404"

    def delete_todo() -> str:
        body = call("DELETE", f"/api/todos/{need('todo')}")
        _check(body["deleted_id"] == made["todo"], f"deleted_id={body['deleted_id']}")
        return "deleted"

    def todo_gone() -> str:
        _check(need("todo") not in todo_ids(), "the todo is still in the list")
        return "not in the list"

    def session_token(opener: urllib.request.OpenerDirector) -> str:
        jar = opener.jar  # type: ignore[attr-defined]
        token = next((c.value for c in jar if c.name == "todo_login"), "")
        _check(bool(token), "no sign-in cookie")
        return token

    def answers(token: str) -> int:
        """What the App says to a client that sends this session cookie and no other."""
        cookie = {"Cookie": f"todo_login={token}"}
        return send("GET", base + "/api/users/me", extra=cookie, opener=stranger)[0]

    def change_password() -> str:
        need("user")
        old = session_token(app_opener)
        new = secrets.token_urlsafe(18)
        body = {"old_password": password_of.get(email, password), "new_password": new}
        call("POST", "/api/users/me/password", status=204, json_body=body)
        password_of[email] = new
        got = answers(old)
        _check(got == 401, f"HTTP {got}: the session from before the change still works")
        got = answers(session_token(app_opener))
        _check(got == 200, f"HTTP {got}: the session of the change does not work")
        return "the earlier session ended"

    def sign_out_everywhere() -> str:
        need("user")
        elsewhere = _app_opener()
        account(email, opener=elsewhere)
        tokens = [session_token(app_opener), session_token(elsewhere)]
        call("POST", "/api/users/logout-all", status=204, opener=elsewhere)
        for token in tokens:
            got = answers(token)
            _check(got == 401, f"HTTP {got}: a session still works")
        account(email)  # the next steps are signed in
        return "both sessions ended"

    def sign_in_limit() -> str:
        # An email with no account: the App counts the attempts, and no account is locked.
        wrong = {"username": address(f"journey-limit-{trace_id}"), "password": "not the one"}
        data = urllib.parse.urlencode(wrong).encode()
        kind = "application/x-www-form-urlencoded"
        for attempt in range(1, 31):
            got, body = send(
                "POST", f"{base}/api/users/login", data=data, content_type=kind, opener=stranger
            )
            if got == 429:
                return f"attempt {attempt} is refused"
            _check(got == 400, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        raise _Failed("30 wrong passwords in a row were all read")

    def bearer_auth() -> str:
        need("user")
        secret = password_of.get(email, password)
        form = urllib.parse.urlencode({"username": email, "password": secret}).encode()
        other_origin = {"Origin": "https://other.example"}
        got, _ = send(
            "POST",
            f"{base}/api/users/bearer/login",
            data=form,
            content_type="application/x-www-form-urlencoded",
            extra=other_origin,
            opener=stranger,
        )
        _check(got == 403, f"HTTP {got}: cross-origin /bearer/login was not refused")
        got, body = send(
            "POST",
            f"{base}/api/users/bearer/login",
            data=form,
            content_type="application/x-www-form-urlencoded",
            opener=stranger,
        )
        _check(got == 200, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        payload = json.loads(body)
        token = payload.get("access_token", "")
        _check(bool(token) and payload.get("token_type") == "bearer", "no bearer token")
        bearer = {"Authorization": f"Bearer {token}", **other_origin}
        got, body = send("GET", f"{base}/api/users/me", extra=bearer, opener=stranger)
        _check(got == 200, f"HTTP {got}: bearer /me failed")
        _check(json.loads(body)["id"] == made["user"], "bearer token signed in another user")
        got, _ = send(
            "PATCH",
            f"{base}/api/users/me",
            data=json.dumps({"display_name": name}).encode(),
            content_type="application/json",
            extra=bearer,
            opener=stranger,
        )
        _check(got == 200, f"HTTP {got}: bearer cross-origin PATCH /me failed")
        got, _ = send("POST", f"{base}/api/users/bearer/logout", extra=bearer, opener=stranger)
        _check(got == 204, f"HTTP {got}: bearer logout failed")
        got, _ = send("GET", f"{base}/api/users/me", extra=bearer, opener=stranger)
        _check(got == 401, f"HTTP {got}: revoked bearer token still works")
        return "signed in, cross-origin write allowed, revoked"

    def api_key_auth() -> str:
        need("user")
        todo_id = need("todo")
        secret = password_of.get(email, password)
        created = call(
            "POST",
            "/api/users/api-keys",
            status=201,
            json_body={"name": "journey", "scope": "todos:read", "password": secret},
        )
        key_id = created.get("id", "")
        raw_key = created.get("key", "")
        _check(bool(key_id) and raw_key.startswith("i2k_"), "no i2k_ API key returned")

        listed = call("GET", "/api/users/api-keys")
        entry = next((row for row in listed if row["id"] == key_id), None)
        _check(entry is not None, "created API key missing from list")
        _check("key" not in entry and "key_hash" not in entry, "list leaked secret key fields")

        key_header = {"Authorization": f"Bearer {raw_key}"}
        got, body = send(
            "GET", f"{base}/api/key/todos/{todo_id}", extra=key_header, opener=stranger
        )
        _check(got == 200, f"HTTP {got}: API key failed to read todo")
        _check(json.loads(body)["id"] == todo_id, "API key read wrong todo")

        # API keys must be refused by current_user routes (401) and key management routes (403).
        got, _ = send("GET", f"{base}/api/todos/mine", extra=key_header, opener=stranger)
        _check(got == 401, f"HTTP {got}: API key accepted by current_user route")
        got, _ = send(
            "POST",
            f"{base}/api/users/api-keys",
            data=json.dumps({"name": "nested", "password": secret}).encode(),
            content_type="application/json",
            extra=key_header,
            opener=stranger,
        )
        _check(got == 403, f"HTTP {got}: API key allowed to create API key")
        got, _ = send(
            "DELETE",
            f"{base}/api/users/api-keys/{key_id}",
            extra=key_header,
            opener=stranger,
        )
        _check(got == 403, f"HTTP {got}: API key allowed to revoke API key")

        call("DELETE", f"/api/users/api-keys/{key_id}", status=204)
        got, _ = send("GET", f"{base}/api/key/todos/{todo_id}", extra=key_header, opener=stranger)
        _check(got == 401, f"HTTP {got}: revoked API key still works")
        return "created, read todo, separated from session, revoked"

    def oauth_login() -> str:
        oauth_opener = _app_opener()
        path = "/api/users/oauth/google/authorize"
        got, body = send("GET", base + path, opener=oauth_opener)
        if got == 404:  # the App mounts the route only with all of the settings
            if (
                os.environ.get("TESTKIT_OAUTH_URL", "").strip()
                or os.environ.get("OAUTH_ENDPOINT", "").strip()
                or os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
            ):
                raise _Failed(
                    "HTTP 404: Google sign-in is not configured: it needs GOOGLE_OAUTH_CLIENT_ID, "
                    "GOOGLE_OAUTH_CLIENT_SECRET, APP_PUBLIC_URL and AUTH_TOKEN_SECRET"
                )
            raise _CannotTell("Google sign-in is not configured (HTTP 404)")
        _check(got == 200, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        authorization_url = json.loads(body).get("authorization_url", "")
        _check(bool(authorization_url), "no authorization_url returned")
        if urllib.parse.urlsplit(authorization_url).hostname == GOOGLE_HOST:
            raise _CannotTell(
                f"the round trip: a script cannot sign in on the page of {GOOGLE_HOST}",
                done="the App returns an authorize URL",
            )
        got, headers, body = send_full("GET", authorization_url, opener=_OPENER)
        _check(
            got == 302,
            f"provider authorize HTTP {got}: {body[:200].decode('utf-8', 'replace')}",
        )
        callback_url = headers.get("Location", "")
        _check(bool(callback_url), "provider authorize missing Location header")
        cb_status, _cb_headers, cb_body = send_full("GET", callback_url, opener=oauth_opener)
        _check(
            cb_status == 302,
            f"oauth callback HTTP {cb_status}: {cb_body[:200].decode('utf-8', 'replace')}",
        )
        me = call("GET", "/api/users/me", opener=oauth_opener)
        _check(bool(me.get("email")) and me.get("is_verified") is True, f"unexpected /me: {me}")
        token = session_token(oauth_opener)
        call("POST", "/api/users/logout", status=204, opener=oauth_opener)
        _check(answers(token) == 401, "signed-out OAuth session cookie still works")
        return f"signed in as {me['email']} and signed out"

    def logout() -> str:
        token = session_token(app_opener)
        call("POST", "/api/users/logout", status=204)
        got = answers(token)
        _check(got == 401, f"HTTP {got}: the signed-out cookie still works")
        return "signed out"

    def delete_account(address: str, opener: urllib.request.OpenerDirector) -> None:
        # Sign in only where no session is left: each sign-in is one more session in the store.
        if send("GET", base + "/api/users/me", opener=opener)[0] != 200:
            account(address, opener=opener)
        proof = {"password": password_of.get(address, password)}
        call("DELETE", "/api/users/me", status=204, json_body=proof, opener=opener)
        got, _ = send("GET", base + "/api/users/me", opener=opener)
        _check(got == 401, f"HTTP {got}: the deleted account still answers")

    def account_delete() -> str:
        wanted = [
            (address, opener)
            for key, address, opener in (
                ("user", email, app_opener),
                ("other", other_email, other_opener),
            )
            if key in made
        ]
        _check(bool(wanted), "not run: no account was made")
        failed = []
        for address, opener in wanted:  # one that fails does not keep the other
            try:
                delete_account(address, opener)
            except Exception as exc:  # noqa: BLE001 - reported below, and the next one is tried
                failed.append(str(exc))
        _check(not failed, "; ".join(failed))
        return f"{len(wanted)} account(s) deleted"

    def step(name: str, action: Callable[[], str]) -> None:
        if name in skipped_steps:
            return
        unchecked = {}
        try:
            detail, ok = action(), True
        except _NotChecked as exc:
            checked = f"{exc.done}; " if exc.done else ""
            detail, ok = f"{checked}NOT CHECKED: {exc}", True
            unchecked = {"not_checked": str(exc)}
        except _CannotTell as exc:
            checked = f"{exc.done}; " if exc.done else ""
            detail, ok = f"{checked}CANNOT TELL: {exc}", True
            unchecked = {"cannot_tell": str(exc)}
        except _Failed as exc:
            detail, ok = str(exc), False
        except Exception as exc:  # noqa: BLE001 - a failed step, and the journey goes on
            # A transport error can quote the URL: keep a presigned signature out of the report.
            detail, ok = re.sub(r"\?[^\s'\"]+", "?...", f"{type(exc).__name__}: {exc}"), False
        steps.append({"name": name, "ok": ok, "detail": detail, **unchecked})

    step("health", health)
    if read_only:
        step("list", list_todos)
    elif seed_only:
        step("login", keep_account)
        step("seed", seed)
    else:
        step("register", register_account)
        step("login", login)
        step("verify_email", verify_email)
        step("reset_password", reset_password)
        step("session_start", session_start)
        step("session_view", session_view)
        step("create", create_todo)
        step("list", list_todos)
        step("rename", rename)
        step("mine", mine)
        step("not_mine", not_mine)
        step("move", move_todo)
        step("update", update_todo)
        step("remind", remind)
        if summary:
            step("seed", seed)
            step("summary", summarise)
        step("avatar_upload", avatar_upload)
        step("avatar_download", avatar_download)
        step("avatar_link", avatar_link)
        step("avatar_delete", avatar_delete)
        step("reminder", reminder)
        step("api_key_auth", api_key_auth)
        step("delete_todo", delete_todo)
        step("avatar_gone", avatar_gone)
        step("todo_gone", todo_gone)
        step("session_end", session_end)
        step("change_password", change_password)
        step("sign_out_everywhere", sign_out_everywhere)
        step("sign_in_limit", sign_in_limit)
        step("bearer_auth", bearer_auth)
        step("oauth_login", oauth_login)
        step("logout", logout)
        step("account_delete", account_delete)

    return {
        "trace_id": trace_id,
        "started_at": started_at,
        "finished_at": _now(),
        "ok": all(entry["ok"] for entry in steps),
        "steps": steps,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true", help="send GETs only: health and list")
    mode.add_argument("--summary", action="store_true", help="also run the weekly report")
    mode.add_argument("--seed", action="store_true", help="only make the demo data")
    parser.add_argument(
        "--no-presigned-fetch",
        action="store_true",
        help="the object store is not reachable from here: issue the signed URL, do not open it",
    )
    args = parser.parse_args(argv)
    report = run(
        args.base_url,
        read_only=args.read_only,
        summary=args.summary,
        seed_only=args.seed,
        fetch_presigned=not args.no_presigned_fetch,
    )
    print(json.dumps(report, separators=(",", ":")))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
