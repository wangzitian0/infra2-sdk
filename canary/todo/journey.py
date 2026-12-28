"""One user journey against a running Canary Todo, under one trace id. Standard library only.

    python journey.py <base_url> [--read-only | --summary | --seed] [--no-presigned-fetch]

Steps, as one user renovating a flat would take them: health; open a session and keep a view;
create a task, list it, move its due date, complete it; ask for a reminder in ten seconds; upload
a quote, attach it to the task, presign it, download it through the App and compare the bytes;
delete the file; wait for the reminder; delete the task; check that both are gone; end the session.
A failed step does not stop the later ones, so the cleanup runs. `COMPONENT_STEPS` names the steps
of each component. `--read-only` sends GETs only (health and list). `--summary` adds the demo data
(`demo_data.py`) and the weekly report, which calls a model and, behind a login wall, fails.
`--seed` only makes the demo data. The signed URL is opened too, unless `--no-presigned-fetch`
says that this machine cannot reach the object store.

Behind an access gate that wants request headers, put them in `JOURNEY_HEADERS` as a JSON object
of strings. They go to the origin of <base_url> only.

Each request carries a W3C `traceparent` with the trace id of the run, sampled, so that the
server spans of the run can be found in the monitoring. The health route makes no span.

Prints one JSON line, `{"trace_id", "started_at", "finished_at", "ok",
"steps": [{"name", "ok", "detail"}]}`. Exit 0 when each step passed, else 1.
"""

from __future__ import annotations

import argparse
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
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from demo_data import PROJECT, TASKS, demo_tasks
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from demo_data import PROJECT, TASKS, demo_tasks

# The steps that exercise each stand-in of the testkit. The two observers, `otlp` and
# `openpanel`, watch every step; `stack_check.py` asks them.
COMPONENT_STEPS = {
    "postgres": ("create", "list", "move", "update", "delete_todo", "todo_gone"),
    "redis": ("session_start", "session_view", "session_end"),
    "s3": ("upload", "attach", "presign", "download", "delete_file", "file_gone"),
    "llm": ("summary",),
    "prefect": ("remind", "reminder"),
}
REMINDER_SECONDS = 10
REMINDER_TIMEOUT_SECONDS = 45.0
# The demo data is made again when it ends less than a week from today.
DEMO_LAST_DAY = max(due for _, due, _ in TASKS)
DEMO_FRESH_DAYS = 7
TIMEOUT_SECONDS = 30.0
SUMMARY_TIMEOUT_SECONDS = 90.0
USER_AGENT = "canary-todo-journey/1.0"


class _Failed(Exception):
    """A step did not get what it wants. The message is the detail of the step."""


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


def run(
    base_url: str,
    *,
    read_only: bool = False,
    summary: bool = False,
    seed_only: bool = False,
    fetch_presigned: bool = True,
) -> dict[str, Any]:
    """Run the journey and return its report."""
    base = base_url.rstrip("/")
    gate = _gate_headers()
    trace_id = secrets.token_hex(16)
    started_at = _now()
    title = f"journey {trace_id}"
    content = f"canary journey {trace_id}\n".encode()
    made: dict[str, Any] = {}
    steps: list[dict[str, Any]] = []
    jar = http.cookiejar.CookieJar()
    app_opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPCookieProcessor(jar))

    def send(
        method: str,
        url: str,
        data: bytes | None = None,
        content_type: str = "",
        timeout: float = TIMEOUT_SECONDS,
        extra: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        # The session cookie and the gate headers go to the App only, not to the object store of a
        # presigned URL. No redirect is followed, so none of them travels on.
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
        opener = app_opener if to_app else _OPENER
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def call(method: str, path: str, *, status: int = 200, json_body: Any = None, **kw: Any) -> Any:
        """One API request: the JSON body of an answer that has the wanted status."""
        if json_body is not None:
            kw |= {"data": json.dumps(json_body).encode(), "content_type": "application/json"}
        got, body = send(method, base + path, **kw)
        _check(got == status, f"HTTP {got}: {body[:200].decode('utf-8', 'replace')}")
        return json.loads(body)

    def need(name: str) -> Any:
        _check(name in made, f"not run: an earlier step made no {name}")
        return made[name]

    def todo_ids() -> list[int]:
        return [row["id"] for row in call("GET", "/api/todos")]

    def presigned_url() -> str:
        key = urllib.parse.quote(need("file"))
        return call("GET", f"/api/attachments/presign?key={key}")["url"]

    def health() -> str:
        body = call("GET", "/api/health")
        state = body.get("status")
        _check(state == "healthy", f"status={state!r} reasons={body.get('reasons')!r}")
        return "status=healthy"

    def session_start() -> str:
        body = call("GET", "/api/session")
        _check(body["new"] is True, "the App gave an old session to a new client")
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

    def seed() -> str:
        today = datetime.now(UTC).date()
        demo = [row for row in call("GET", "/api/todos") if row.get("project") == PROJECT]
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

    def summarise() -> str:
        body = call(
            "POST",
            "/api/todos/summary",
            json_body={"limit": 50, "stream": False, "project": PROJECT, "as_of": need("as_of")},
            timeout=SUMMARY_TIMEOUT_SECONDS,
        )
        _check(body["status"] == "pass", f"status={body['status']}: {body.get('detail')}")
        return body["summary"]["headline"]

    def upload() -> str:
        answer = call(
            "PUT",
            "/api/attachments/journey.txt",
            status=201,
            data=content,
            content_type="text/plain",
        )
        made["file"] = answer["key"]
        return f"key={made['file']}"

    def attach() -> str:
        body = call(
            "PATCH", f"/api/todos/{need('todo')}", json_body={"attachment_key": need("file")}
        )
        _check(body["attachment_key"] == made["file"], "the task does not name the file")
        return "attached"

    def fetch_and_compare(url: str) -> str:
        got, body = send("GET", url)
        _check(got == 200, f"HTTP {got}")
        _check(body == content, f"got {len(body)} bytes that differ from the upload")
        return f"{len(body)} bytes match"

    def download_url() -> str:
        return f"{base}/api/attachments/download?key={urllib.parse.quote(need('file'))}"

    def presign() -> str:
        url = presigned_url()
        if not fetch_presigned:
            return "URL issued, not fetched"
        return f"URL issued, {fetch_and_compare(url)}"

    def download() -> str:
        return fetch_and_compare(download_url())

    def delete_file() -> str:
        call("DELETE", f"/api/attachments?key={urllib.parse.quote(need('file'))}")
        return "deleted"

    def delete_todo() -> str:
        body = call("DELETE", f"/api/todos/{need('todo')}")
        _check(body["deleted_id"] == made["todo"], f"deleted_id={body['deleted_id']}")
        return "deleted"

    def file_gone() -> str:
        got, _ = send("GET", download_url())
        _check(got == 404, f"HTTP {got}, not 404")
        if fetch_presigned:  # ask the store too, not only the App
            got, _ = send("GET", presigned_url())
            _check(got == 404, f"the store answers HTTP {got}, not 404")
        return "HTTP 404"

    def todo_gone() -> str:
        _check(need("todo") not in todo_ids(), "the todo is still in the list")
        return "not in the list"

    def step(name: str, action: Callable[[], str]) -> None:
        try:
            detail, ok = action(), True
        except _Failed as exc:
            detail, ok = str(exc), False
        except Exception as exc:  # noqa: BLE001 - a failed step, and the journey goes on
            # A transport error can quote the URL: keep a presigned signature out of the report.
            detail, ok = re.sub(r"\?[^\s'\"]+", "?...", f"{type(exc).__name__}: {exc}"), False
        steps.append({"name": name, "ok": ok, "detail": detail})

    step("health", health)
    if read_only:
        step("list", list_todos)
    elif seed_only:
        step("seed", seed)
    else:
        step("session_start", session_start)
        step("session_view", session_view)
        step("create", create_todo)
        step("list", list_todos)
        step("move", move_todo)
        step("update", update_todo)
        step("remind", remind)
        if summary:
            step("seed", seed)
            step("summary", summarise)
        step("upload", upload)
        step("attach", attach)
        step("presign", presign)
        step("download", download)
        step("delete_file", delete_file)
        step("reminder", reminder)
        step("delete_todo", delete_todo)
        step("file_gone", file_gone)
        step("todo_gone", todo_gone)
        step("session_end", session_end)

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
