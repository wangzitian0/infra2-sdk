"""Stand-ins for the services that an App talks to, for its tests (docs/testkit.md).

``python -m infra2_sdk.testkit up postgres s3 otlp`` starts them on 127.0.0.1, ``down`` removes
them, and ``compose-file`` prints the file that an App includes in its own compose file.

``serve`` is the receiver of OpenPanel, of the model, and of the collector's file. The compose
file runs this file in a plain Python image, so it imports the standard library only. The
receivers keep what the check of the App template sends apart (``GET /checks``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_STANDINS = ("postgres", "redis", "s3", "otlp", "openpanel", "llm", "prefect")
_SIGNALS = (("traces", "resourceSpans"), ("metrics", "resourceMetrics"), ("logs", "resourceLogs"))
_OPENPANEL_FILES = {
    "/healthcheck": ("application/json", b'{"ok":true}'),
    "/op1.js": ("application/javascript", b"/* testkit openpanel */"),
}
# The check of the App template (_testkit_check.py) gives this name to what it sends: the model,
# the event name and the start of the service name. An App test does not see those requests.
_CHECK = "testkit-check"


def _from_check(body: dict[str, Any]) -> bool:
    payload = body.get("payload")
    name = payload.get("name") if isinstance(payload, dict) else None
    return _CHECK in (body.get("model"), name)


class _Refused(Exception):
    """A request that the real service would not take."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status


def _object(raw: bytes) -> dict[str, Any]:
    try:
        body = json.loads(raw)
    except ValueError:
        raise _Refused(400, "the body is not JSON") from None
    if not isinstance(body, dict):
        raise _Refused(400, "the body is not a JSON object")
    return body


def _openpanel(
    client_id: str, path: str, headers: Any, raw: bytes
) -> tuple[dict[str, Any], str, bytes]:
    if path != "/track":
        raise _Refused(404, "events go to /track")
    if headers.get("openpanel-client-id") != client_id:
        raise _Refused(401, "wrong openpanel-client-id")
    body = _object(raw)
    kind, payload = body.get("type"), body.get("payload")
    if not isinstance(kind, str) or not isinstance(payload, dict):
        raise _Refused(400, "the body needs a type and a payload object")
    if kind == "track" and not payload.get("name"):
        raise _Refused(400, "a track event needs a name")
    return body, "application/json", b"{}"


def _llm(
    answer: str, api_key: str, path: str, headers: Any, raw: bytes
) -> tuple[dict[str, Any], str, bytes]:
    if not path.endswith("/chat/completions"):
        raise _Refused(404, "only chat/completions")
    scheme, _, key = (headers.get("Authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or key != api_key:
        raise _Refused(401, "wrong API key")
    body = _object(raw)
    messages = body.get("messages")
    if not body.get("model") or not isinstance(messages, list) or not messages:
        raise _Refused(400, "the body needs a model and messages")
    if not all(isinstance(message, dict) and message.get("role") for message in messages):
        raise _Refused(400, "each message needs a role")
    return body, *_completion(body, answer)


def _completion(request: dict[str, Any], answer: str) -> tuple[str, bytes]:
    """``answer`` as the model gives it: as text, or as the arguments of the first tool."""
    base = {"id": "testkit", "created": 1, "model": request["model"]}
    usage = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
    message: dict[str, Any] = {"role": "assistant", "content": answer}
    finish = "stop"
    if tools := request.get("tools"):
        try:
            function = {"name": tools[0]["function"]["name"], "arguments": answer}
        except (KeyError, IndexError, TypeError):
            raise _Refused(400, "a tool needs a function name") from None
        call = {"index": 0, "id": "call_1", "type": "function", "function": function}
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        finish = "tool_calls"
    if not request.get("stream"):
        choice = {"index": 0, "message": message, "finish_reason": finish}
        whole = {**base, "object": "chat.completion", "choices": [choice], "usage": usage}
        return "application/json", json.dumps(whole).encode()
    half = len(answer) // 2
    deltas = [message] if tools else [{**message, "content": answer[:half]}]
    deltas += [] if tools else [{"content": answer[half:]}]
    chunk = {**base, "object": "chat.completion.chunk"}
    chunks = [
        {**chunk, "choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in deltas
    ]
    last = {"index": 0, "delta": {}, "finish_reason": finish}
    chunks.append({**chunk, "choices": [last], "usage": usage})
    events = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return "text/event-stream", events.encode()


def _signals(file: Path) -> dict[str, list[str]]:
    """``{service.name: [signal, ...]}`` of the batches that the collector wrote to ``file``."""
    found: dict[str, set[str]] = {}
    for line in file.read_text(encoding="utf-8").splitlines() if file.is_file() else []:
        try:
            batch = json.loads(line)
        except ValueError:  # the collector still writes this line
            continue
        for signal, key in _SIGNALS:
            for entry in batch.get(key, []):
                attributes = entry.get("resource", {}).get("attributes", [])
                names = [a["value"] for a in attributes if a.get("key") == "service.name"]
                name = names[0].get("stringValue", "") if names else ""
                found.setdefault(name, set()).add(signal)
    return {name: sorted(signals) for name, signals in found.items()}


def _serve(kind: str, host: str, port: int, signals_file: Path) -> None:
    accepted: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    client_id = os.environ.get("TESTKIT_OPENPANEL_CLIENT_ID", "testkit-client")
    answer = os.environ.get("TESTKIT_LLM_ANSWER", "ok")
    api_key = os.environ.get("TESTKIT_LLM_API_KEY", "testkit-llm-key")
    post = {"openpanel": partial(_openpanel, client_id), "llm": partial(_llm, answer, api_key)}.get(
        kind
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _send(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, value: object) -> None:
            self._send(status, "application/json", json.dumps(value).encode())

        def do_GET(self) -> None:
            if kind == "otlp" and self.path in ("/signals", "/checks"):
                found = _signals(signals_file).items()
                mine = self.path == "/checks"
                self._json(200, {n: s for n, s in found if n.startswith(_CHECK) == mine})
            elif kind != "otlp" and self.path == "/received":
                self._json(200, {"accepted": accepted, "refused": refused})
            elif kind != "otlp" and self.path == "/checks":
                self._json(200, checks)
            elif kind == "openpanel" and self.path in _OPENPANEL_FILES:
                self._send(200, *_OPENPANEL_FILES[self.path])
            else:
                self._json(404, {"error": f"no GET {self.path}"})

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                if post is None:
                    raise _Refused(404, "OTLP goes to the collector")
                body, content_type, reply = post(self.path, self.headers, raw)
            except _Refused as error:
                refused.append({"path": self.path, "why": str(error)})
                print(f"testkit {kind}: refused POST {self.path}: {error}", file=sys.stderr)
                self._json(error.status, {"error": {"message": str(error)}})
                return
            (checks if _from_check(body) else accepted).append({"path": self.path, "body": body})
            self._send(200, content_type, reply)

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"testkit {kind} on port {server.server_address[1]}", flush=True)
    server.serve_forever()


def _compose_file() -> Path:
    return Path(__file__).resolve().parent / "data" / "testkit.yaml"


def _compose(*args: str) -> int:
    runtime = "docker" if shutil.which("docker") else "podman"
    # One project for each directory: `down` in one repository keeps the stand-ins of another.
    here = Path.cwd().resolve()
    directory = re.sub(r"[^a-z0-9_-]", "-", here.name.lower())
    name = f"infra2-testkit-{directory}-{hashlib.sha256(bytes(here)).hexdigest()[:8]}"
    # The project name also names the images that `up` builds, and an image name takes between
    # two letters or digits only `_`, `__` or `-`s. Any other run becomes one `-`; a name that
    # was valid stays, so `down` still finds what an earlier SDK started here.
    name = re.sub(
        r"[_-]{2,}", lambda run: run[0] if run[0] == "__" or "_" not in run[0] else "-", name
    )
    project = ["--project-name", name, "--file", str(_compose_file())]
    return subprocess.run([runtime, "compose", *project, *args], check=False).returncode


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m infra2_sdk.testkit", description="Stand-ins for the tests of an App."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="start the named stand-ins and wait until they are healthy")
    up.add_argument(
        "names", nargs="+", choices=_STANDINS, metavar="NAME", help=", ".join(_STANDINS)
    )
    commands.add_parser("down", help="remove the stand-ins and their data")
    commands.add_parser("compose-file", help="print the path of the compose file")
    serve = commands.add_parser("serve", help="run one receiver (the compose file does this)")
    serve.add_argument("kind", choices=("openpanel", "llm", "otlp"))
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, required=True, help="0 takes a free port")
    serve.add_argument("--signals-file", type=Path, default=Path("/data/signals.jsonl"))
    args = parser.parse_args(argv)

    if args.command == "serve":
        _serve(args.kind, args.host, args.port, args.signals_file)
    elif args.command == "compose-file":
        print(_compose_file())
    elif args.command == "down":
        # A service of a profile is removed only when its profile is named.
        # `up` builds the images of the receivers: `--rmi local` removes them again.
        return _compose("--profile", "prefect", "down", "--volumes", "--rmi", "local")
    else:
        # `otlp-signals` depends on the collector: its health is the health of both.
        services: list[str] = []
        for name in args.names:
            services += ["otlp", "otlp-signals"] if name == "otlp" else [name]
        # New containers: the receivers start empty and the collector truncates its file, so
        # no check passes on what an earlier run sent. PostgreSQL, Redis and S3 keep their data.
        return _compose("up", "--detach", "--wait", "--force-recreate", *services)
    return 0


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = ()


if __name__ == "__main__":
    sys.exit(_main())
