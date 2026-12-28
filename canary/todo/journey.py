"""One user journey against a running Canary Todo, under one trace id. Standard library only.

    python journey.py <base_url> [--read-only] [--summary]

Steps: health; create a todo, list it, complete it; upload a text file, presign it, download it
and compare the bytes; delete the file and the todo; check that both are gone. A failed step
does not stop the later ones, so the cleanup runs. `--read-only` sends GETs only (health and
list). `--summary` adds the LLM summary, which calls a model and, behind a login wall, fails.

Each request carries a W3C `traceparent` with the trace id of the run, sampled, so that the
server spans of the run can be found in the monitoring. The health route makes no span.

Prints one JSON line, `{"trace_id", "started_at", "finished_at", "ok",
"steps": [{"name", "ok", "detail"}]}`. Exit 0 when each step passed, else 1.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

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


def run(base_url: str, *, read_only: bool = False, summary: bool = False) -> dict[str, Any]:
    """Run the journey and return its report."""
    base = base_url.rstrip("/")
    trace_id = secrets.token_hex(16)
    started_at = _now()
    title = f"journey {trace_id}"
    content = f"canary journey {trace_id}\n".encode()
    made: dict[str, Any] = {}
    steps: list[dict[str, Any]] = []

    def send(
        method: str,
        url: str,
        data: bytes | None = None,
        content_type: str = "",
        timeout: float = TIMEOUT_SECONDS,
    ) -> tuple[int, bytes]:
        headers = {
            "User-Agent": USER_AGENT,
            "traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01",
        }
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(request, timeout=timeout) as response:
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

    def create_todo() -> str:
        made["todo"] = call("POST", "/api/todos", status=201, json_body={"title": title})["id"]
        return f"id={made['todo']}"

    def list_todos() -> str:
        ids = todo_ids()
        if not read_only:
            _check(need("todo") in ids, "the new todo is not in the list")
        return f"{len(ids)} todo(s)"

    def update_todo() -> str:
        body = call("PATCH", f"/api/todos/{need('todo')}", json_body={"completed": True})
        _check(body["completed"] is True, "the todo is not completed")
        return "completed=true"

    def summarise() -> str:
        body = call(
            "POST",
            "/api/todos/summary",
            json_body={"limit": 5, "stream": False},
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

    def presign() -> str:
        made["URL"] = presigned_url()
        return "URL issued"

    def download() -> str:
        got, body = send("GET", need("URL"))
        _check(got == 200, f"HTTP {got}")
        _check(body == content, f"got {len(body)} bytes that differ from the upload")
        return f"{len(body)} bytes match"

    def delete_file() -> str:
        call("DELETE", f"/api/attachments?key={urllib.parse.quote(need('file'))}")
        return "deleted"

    def delete_todo() -> str:
        body = call("DELETE", f"/api/todos/{need('todo')}")
        _check(body["deleted_id"] == made["todo"], f"deleted_id={body['deleted_id']}")
        return "deleted"

    def file_gone() -> str:
        got, _ = send("GET", presigned_url())
        _check(got == 404, f"HTTP {got}, not 404")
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
    else:
        step("create", create_todo)
        step("list", list_todos)
        step("update", update_todo)
        if summary:
            step("summary", summarise)
        step("upload", upload)
        step("presign", presign)
        step("download", download)
        step("delete_file", delete_file)
        step("delete_todo", delete_todo)
        step("file_gone", file_gone)
        step("todo_gone", todo_gone)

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
    mode.add_argument("--summary", action="store_true", help="also run the LLM summary")
    args = parser.parse_args(argv)
    report = run(args.base_url, read_only=args.read_only, summary=args.summary)
    print(json.dumps(report, separators=(",", ":")))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
