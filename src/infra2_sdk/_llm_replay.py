"""A local stand-in for an OpenAI-compatible provider that replays recorded answers.

The App runs unchanged: its ``LLM_BASE_URL`` points here, so its own HTTP client, request
shaping and response parsing are exercised. A request with no recording is an error, never a
made-up answer.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from infra2_sdk._core import (
    DEPLOYED_TIERS,
    RuntimeEnvKey,
    resolve_tier,
    validate_http_url,
)

_FORMAT = 1
_API_PREFIX = "/v1"
_STATS_PATH = "/stats"
_KEY_LENGTH = 32
_IGNORED = "<ignored>"
_UPSTREAM_TIMEOUT_SECONDS = 300.0
_MIN_SECRET = 8
_STREAM_END = "[DONE]"
_READ_SIZE = 65536


def _mask(value: Any, patterns: Sequence[re.Pattern[str]]) -> Any:
    if isinstance(value, str):
        for pattern in patterns:
            value = pattern.sub(_IGNORED, value)
        return value
    if isinstance(value, Mapping):
        return {key: _mask(item, patterns) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask(item, patterns) for item in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _first_difference(recorded: Any, sent: Any, path: str = "$") -> str | None:
    """The JSON path of the first value that differs, or ``None`` for equal documents."""
    if isinstance(recorded, Mapping) and isinstance(sent, Mapping):
        for key in sorted(set(recorded) | set(sent)):
            if key not in recorded or key not in sent:
                return f"{path}.{key}"
            found = _first_difference(recorded[key], sent[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(recorded, list) and isinstance(sent, list):
        for index, (left, right) in enumerate(zip(recorded, sent, strict=False)):
            found = _first_difference(left, right, f"{path}[{index}]")
            if found:
                return found
        return None if len(recorded) == len(sent) else f"{path}[{min(len(recorded), len(sent))}]"
    # `True == 1` and `20 == 20.0` in Python; they are different requests.
    return None if _canonical(recorded) == _canonical(sent) else path


class _Relay:
    """An answer that its client gets part by part, while the upstream gives it.

    The connection closes unless ``end`` is reached. An HTTP/1.1 client then lacks the last
    chunk, so it sees that the answer is cut. The body of an HTTP/1.0 client ends with the
    connection, so a cut one looks complete to HTTP, and only the missing end mark shows it.
    A client that leaves stops only the sending: the upstream is still read and recorded.
    """

    def __init__(self, handler: BaseHTTPRequestHandler) -> None:
        self._handler = handler
        self._chunked = False
        self._keep_alive = False
        self._gone = False
        self.started = False

    def start(self, status: int, content_type: str) -> None:
        handler = self._handler
        self.started = True
        self._chunked = handler.request_version >= "HTTP/1.1"
        self._keep_alive = self._chunked and not handler.close_connection
        handler.close_connection = True
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", content_type)
            if self._chunked:
                handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
        except OSError:
            self._gone = True

    def write(self, part: bytes) -> None:
        # An empty chunk would end the body.
        if part:
            self._put(b"%x\r\n%s\r\n" % (len(part), part) if self._chunked else part)

    def end(self) -> None:
        if self._chunked:
            self._put(b"0\r\n\r\n")
        if not self._gone:
            self._handler.close_connection = not self._keep_alive

    def _put(self, data: bytes) -> None:
        if self._gone:
            return
        try:
            self._handler.wfile.write(data)
        except OSError:
            self._gone = True


class LlmReplayServer:
    """Serve recorded model answers on ``base_url``; with ``upstream_url``, record them first.

    While it records, an event stream reaches the client part by part, as the upstream sends
    it, and the recording is written when the answer is whole.

    A recording is one JSON file in ``recordings``, named by a digest of the request path and
    body. ``ignore_fields`` (top-level keys of the body) and ``ignore_patterns`` (regular
    expressions, masked in every string) are the App's policy for values that change from run
    to run. Everything else must be equal, so a changed prompt is a miss until it is recorded
    again.

    A miss answers 400. Each request that gets no answer of the model (a miss, a recording
    that cannot be read, a failed upstream) counts in ``missed``. An App can catch that error
    and degrade, so a test that uses the server asserts ``missed == 0`` (or reads
    ``GET /stats``).
    """

    def __init__(
        self,
        recordings: str | os.PathLike[str],
        *,
        upstream_url: str | None = None,
        upstream_api_key: str | None = None,
        rewrite: bool = False,
        ignore_fields: Sequence[str] = (),
        ignore_patterns: Sequence[str] = (),
        host: str = "127.0.0.1",
        port: int = 0,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        tier_name = (env.get(RuntimeEnvKey.ENVIRONMENT) or "").strip()
        if tier_name and resolve_tier(tier_name) in DEPLOYED_TIERS:
            raise ValueError(f"a model substitute does not run in a deployed tier ({tier_name})")
        if isinstance(ignore_fields, str) or isinstance(ignore_patterns, str):
            raise TypeError("ignore_fields and ignore_patterns take a sequence, not one string")
        if upstream_url is not None:
            validate_http_url(upstream_url, label="upstream_url", allow_fragment=False)
        elif rewrite:
            raise ValueError("rewrite records again: give upstream_url")
        self._dir = Path(recordings)
        if upstream_url is None and not self._dir.is_dir():
            raise ValueError(f"no recordings directory: {self._dir}")
        self._upstream = upstream_url.rstrip("/") if upstream_url else None
        self._key = (upstream_api_key or "").strip()
        self._rewrite = rewrite
        self._ignore_fields = frozenset(ignore_fields)
        self._patterns = tuple(re.compile(pattern) for pattern in ignore_patterns)
        self._lock = threading.Lock()
        self._used: set[str] = set()
        self._rewritten: set[str] = set()
        self._served = 0
        self._recorded = 0
        self._missed = 0
        self._serving = False
        self._thread: threading.Thread | None = None
        self._server = ThreadingHTTPServer((host, port), _handler(self))
        self._server.daemon_threads = True
        self._server.block_on_close = False

    @property
    def base_url(self) -> str:
        """The value for ``LLM_BASE_URL`` of the App."""
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}{_API_PREFIX}"

    @property
    def served(self) -> int:
        """The answers that came from a recording."""
        return self._served

    @property
    def recorded(self) -> int:
        """The answers that the upstream gave and that are recorded now."""
        return self._recorded

    @property
    def missed(self) -> int:
        """The requests that got no answer of the model."""
        return self._missed

    def unused(self) -> list[str]:
        """The recording files that no request used: stale, or not covered by the run."""
        with self._lock:
            used = set(self._used)
        return sorted(p.name for p in self._dir.glob("*.json") if p.name not in used)

    def start(self) -> LlmReplayServer:
        """Serve in a background thread."""
        if self._thread is None:
            self._serving = True
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
        return self

    def serve_forever(self) -> None:
        """Serve in this thread until ``close`` or an interrupt."""
        self._serving = True
        self._server.serve_forever()

    def close(self) -> None:
        """Stop serving, also a ``serve_forever`` of another thread, and free the port."""
        if self._serving:
            self._serving = False
            self._server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._server.server_close()

    def __enter__(self) -> LlmReplayServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _match_form(self, body: Any) -> Any:
        if isinstance(body, Mapping):
            body = {k: v for k, v in body.items() if k not in self._ignore_fields}
        return _mask(body, self._patterns)

    def _file_of(self, path: str, body: Any) -> Path:
        """The recording of a request. ``path`` keeps its query: it is matched, never stored."""
        digest = hashlib.sha256(
            _canonical({"path": path, "body": self._match_form(body)}).encode("utf-8")
        ).hexdigest()
        return self._dir / f"{digest[:_KEY_LENGTH]}.json"

    def _nearest(self, path: str, body: Any) -> str:
        sent = self._match_form(body)
        best: tuple[int, str, str] | None = None
        for file in sorted(self._dir.glob("*.json")):
            try:
                entry = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if entry.get("path") != path:
                continue
            where = _first_difference(self._match_form(entry.get("request")), sent)
            if where is None:
                return f"the recording {file.name} differs only in the query or an ignore rule"
            depth = where.count(".") + where.count("[")
            if best is None or depth > best[0]:
                best = (depth, where, file.name)
        if best is None:
            return f"no recording exists for {path}"
        return f"the closest recording {best[2]} differs first at {best[1]}"

    def _answer(self, path: str, raw: bytes, relay: _Relay) -> tuple[int, str, bytes]:
        """The answer to a request. A started ``relay`` has sent it, as far as there is one."""
        try:
            status, content_type, body = self._respond(path, raw, relay)
        except (
            http.client.HTTPException,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as error:
            # A recording with merge markers or a missing key: say it, and count it.
            message = f"{type(error).__name__}: {error}"
            print(f"llm replay failed: {message}", file=sys.stderr, flush=True)
            status, content_type, body = _error(500, "replay_bad_recording", message)
        if not 200 <= status < 300:
            self._count_missed()
        return status, content_type, body

    def _count_missed(self) -> None:
        with self._lock:
            self._missed += 1

    def _respond(self, path: str, raw: bytes, relay: _Relay) -> tuple[int, str, bytes]:
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            return _error(400, "replay_bad_request", "the request body is not JSON")
        file = self._file_of(path, body)
        with self._lock:
            again = self._rewrite and file.name not in self._rewritten
        if file.is_file() and not again:
            entry = json.loads(file.read_text(encoding="utf-8"))
            if entry.get("format") != _FORMAT:
                return _error(500, "replay_bad_recording", f"{file.name}: unknown format")
            response = entry["response"]
            answer = response["body"].encode("utf-8")
            if not isinstance(response["status"], int):
                raise TypeError(f"{file.name}: the status is not a number")
            content_type = str(response["content_type"])
            with self._lock:
                self._served += 1
                self._used.add(file.name)
            return response["status"], content_type, answer
        if self._upstream is None:
            shown = _without_query(path)
            why = self._nearest(shown, body)
            message = (
                f"no recording {file.name} for POST {shown}: {why}. Record it with "
                f"`LLM_API_KEY=... python -m infra2_sdk.llm replay --recordings {self._dir} "
                "--upstream <provider base URL>`."
            )
            print(f"llm replay miss: {message}", file=sys.stderr, flush=True)
            return _error(400, "replay_miss", message)
        return self._record(path, raw, body, file, relay)

    def _record(
        self, path: str, raw: bytes, body: Any, file: Path, relay: _Relay
    ) -> tuple[int, str, bytes]:
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        request = urllib.request.Request(
            f"{self._upstream}{path}", data=raw, headers=headers, method="POST"
        )
        held = b""
        try:
            with urllib.request.urlopen(request, timeout=_UPSTREAM_TIMEOUT_SECONDS) as response:
                status = response.status
                content_type = response.headers.get("Content-Type", "application/json")
                stream = content_type.startswith("text/event-stream")
                if stream:
                    relay.start(status, content_type)
                    answer, held = _relay_stream(response, relay)
                else:
                    answer = response.read()
        except urllib.error.HTTPError as error:
            # Passed through, never recorded: a recording is an answer, not a failure.
            return (
                error.code,
                error.headers.get("Content-Type", "application/json"),
                error.read(),
            )
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            why = "answer ended early" if relay.started else "did not answer"
            return _upstream_failed(f"the upstream {why}: {error}")
        text = answer.decode("utf-8", errors="replace")
        # A connection that closes early leaves a part of an answer with status 200.
        if not (_stream_ended(text) if stream else _is_json(text)):
            return _upstream_failed("the upstream answer ended early")
        stored = json.dumps(
            {
                "format": _FORMAT,
                "path": _without_query(path),
                "request": body,
                "response": {"status": status, "content_type": content_type, "body": text},
            },
            indent=1,
            sort_keys=True,
            ensure_ascii=False,
        )
        if len(self._key) >= _MIN_SECRET:
            stored = stored.replace(self._key, "[REDACTED]")
        self._dir.mkdir(parents=True, exist_ok=True)
        temporary = file.with_name(f".{file.name}.{threading.get_ident()}")
        temporary.write_text(stored + "\n", encoding="utf-8")
        os.replace(temporary, file)
        with self._lock:
            self._recorded += 1
            self._used.add(file.name)
            self._rewritten.add(file.name)
        if relay.started:
            # Only now: a client that has the end mark finds the recording and the count.
            relay.write(held)
            relay.end()
        return status, content_type, answer


def _relay_stream(response: http.client.HTTPResponse, relay: _Relay) -> tuple[bytes, bytes]:
    """Read an event stream to its end and relay each part when it arrives.

    Returns the whole body, and the parts from the end mark on, which are not sent yet.
    """
    parts: list[bytes] = []
    held: list[bytes] = []
    line = b""
    while part := response.read1(_READ_SIZE):
        parts.append(part)
        line += part
        if held or _stream_ended(line.decode("utf-8", errors="replace")):
            held.append(part)
        else:
            relay.write(part)
        # Keep the line that is not ended yet: the end mark can come in two parts.
        line = line[max(line.rfind(b"\n"), line.rfind(b"\r")) + 1 :]
    # ``read`` raises for a body that is shorter than its Content-Length, ``read1`` does not.
    if response.length:
        raise http.client.IncompleteRead(b"".join(parts), response.length)
    return b"".join(parts), b"".join(held)


def _without_query(path: str) -> str:
    return path.split("?", 1)[0]


def _stream_ended(text: str) -> bool:
    """Whether a ``data:`` line holds the end mark: the same words inside an answer do not."""
    return any(
        line.startswith("data:") and line[5:].strip() == _STREAM_END for line in text.splitlines()
    )


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _upstream_failed(message: str) -> tuple[int, str, bytes]:
    # A client that already has a part of a stream sees only a cut connection.
    print(f"llm replay failed: {message}", file=sys.stderr, flush=True)
    return _error(502, "replay_upstream", message)


def _error(status: int, kind: str, message: str) -> tuple[int, str, bytes]:
    payload = {"error": {"type": kind, "message": message}}
    return status, "application/json", json.dumps(payload).encode("utf-8")


def _handler(owner: LlmReplayServer) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:
            return

        def _send(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            if self.path != _STATS_PATH:
                self._send(*_error(404, "replay_not_found", "only GET /stats"))
                return
            stats = {
                "served": owner.served,
                "recorded": owner.recorded,
                "missed": owner.missed,
                "unused": owner.unused(),
            }
            self._send(200, "application/json", json.dumps(stats).encode("utf-8"))

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length")
            if length is None or not length.isdigit():
                owner._count_missed()
                self.close_connection = True
                self._send(*_error(411, "replay_bad_request", "Content-Length is required"))
                return
            raw = self.rfile.read(int(length))
            path = self.path.removeprefix(_API_PREFIX)
            # A path with no "/" would join the upstream URL as a part of its host name.
            if not path.startswith("/"):
                owner._count_missed()
                self._send(*_error(404, "replay_not_found", "the path does not start with /"))
                return
            relay = _Relay(self)
            answer = owner._answer(path, raw, relay)
            if not relay.started:
                self._send(*answer)

    return _Handler
