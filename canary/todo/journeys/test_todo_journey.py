"""A user journey against the running image: the job `app-images` of CI (docs/app-images.md).

Not part of `pytest` by default (`testpaths`): it needs the stack of `compose.yaml`.
"""

from __future__ import annotations

import json
import urllib.request

APP = "http://127.0.0.1:8000"


def _call(method: str, path: str, payload: object = None) -> object:
    request = urllib.request.Request(
        f"{APP}{path}",
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def test_a_todo_is_created_summarised_by_the_stubbed_model_and_deleted() -> None:
    created = _call("POST", "/api/todos", {"title": "journey"})
    try:
        assert any(row["id"] == created["id"] for row in _call("GET", "/api/todos"))
        summary = _call("POST", "/api/todos/summary", {"limit": 5, "stream": False})
        assert summary["summary"]["headline"] == "Stub summary ok", summary
    finally:
        assert _call("DELETE", f"/api/todos/{created['id']}")["deleted_id"] == created["id"]
