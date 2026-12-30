"""A local stand-in for an OpenAI-compatible provider with three modes.

The App runs unchanged: its ``LLM_BASE_URL`` points here, so its own HTTP client, request
shaping and response parsing are exercised.

Modes:
1. **Fixed answer** (``answer=...``): answers every valid request with the given text (or, when
   the request offers tools, as the arguments of the first tool call).
2. **Recordings directory** (``recordings=...``): replays recorded answers (and records missing
   ones when ``upstream_url`` is given). A request with no matching recording is an HTTP 400
   error, never a made-up answer.
3. **Scripted replies** (``says(...)``, ``on_request(...)``, ``clear_replies()``, ``hold(...)`` /
   ``release()``, ``received`` / ``requests``, ``reset()``): tests set prompt-substring replies
   (with optional ``once=True``), register a dynamic request handler, inject mid-stream SSE errors
   via ``LlmReplayServer.StreamBreak``, hold/release requests, and inspect received requests
   (including image/picture parts) via Python methods or HTTP ``/control/*`` routes.

This module imports only the Python standard library at top level so ``testkit`` can run
without the ``llm`` extra (``pydantic-ai``) installed.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import http.client
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_FORMAT = 1
_API_PREFIX = "/v1"
_STATS_PATH = "/stats"
_RECEIVED_PATH = "/received"
_CHECKS_PATH = "/checks"
_REQUESTS_PATH = "/requests"
_CONTROL_PREFIX = "/control/"
_CHECK = "testkit-check"
_KEY_LENGTH = 32
_IGNORED = "<ignored>"
_UPSTREAM_TIMEOUT_SECONDS = 300.0
_DEFAULT_HOLD_TIMEOUT_SECONDS = 60.0
_MIN_SECRET = 8
_STREAM_END = "[DONE]"
_READ_SIZE = 65536


class _Refused(Exception):
    """A request that the real provider would not take."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status


def _from_check(body: Any) -> bool:
    return isinstance(body, Mapping) and body.get("model") == _CHECK


def _extract_prompt_and_pictures(body: Any) -> tuple[str, list[dict[str, str]]]:
    """Extract prompt text and ``image_url`` parts from the last message in ``body``."""
    if not isinstance(body, Mapping):
        return "", []
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return "", []
    last = messages[-1]
    if not isinstance(last, Mapping):
        return "", []
    content = last.get("content")
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return "", []
    texts: list[str] = []
    pictures: list[dict[str, str]] = []
    for part in content:
        if not isinstance(part, Mapping):
            continue
        part_type = part.get("type")
        if part_type == "text" or (part_type is None and isinstance(part.get("text"), str)):
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
        elif part_type == "image_url":
            image_url = part.get("image_url")
            url = image_url.get("url") if isinstance(image_url, Mapping) else image_url
            if isinstance(url, str):
                media_type = ""
                data_base64 = ""
                if url.startswith("data:") and "," in url:
                    header, data_base64 = url.split(",", 1)
                    media_type = header.removeprefix("data:").split(";", 1)[0]
                pictures.append({"url": url, "media_type": media_type, "data_base64": data_base64})
    return "".join(texts), pictures


def _decode_picture_bytes(pictures: Sequence[Mapping[str, str]]) -> list[bytes]:
    """Decode base64 payloads from extracted ``image_url`` data URL entries."""
    decoded: list[bytes] = []
    for picture in pictures:
        data_base64 = picture.get("data_base64") or ""
        if not data_base64:
            continue
        with suppress(binascii.Error, ValueError):
            decoded.append(base64.b64decode(data_base64))
    return decoded


def _completion(
    request: Mapping[str, Any],
    answer: str | None = None,
    *,
    tool_calls: Sequence[Mapping[str, Any]] | None = None,
    wrap_tool: bool = True,
) -> tuple[str, bytes]:
    """Format ``answer`` or ``tool_calls`` as an OpenAI chat completion (JSON or SSE)."""
    model = request.get("model") or "testkit"
    base = {"id": "testkit", "created": 1, "model": model}
    usage = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
    if tool_calls is not None:
        formatted_calls = []
        for index, call in enumerate(tool_calls):
            if not isinstance(call, Mapping) or not call.get("name"):
                raise _Refused(400, "each tool call needs a name")
            args = call.get("arguments", {})
            formatted_calls.append(
                {
                    "index": index,
                    "id": str(call.get("id") or f"call_{index + 1}"),
                    "type": "function",
                    "function": {
                        "name": str(call["name"]),
                        "arguments": args if isinstance(args, str) else json.dumps(args),
                    },
                }
            )
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": formatted_calls,
        }
        finish = "tool_calls"
    else:
        text = "" if answer is None else answer
        message = {"role": "assistant", "content": text}
        finish = "stop"
        if wrap_tool and (tools := request.get("tools")):
            try:
                function = {"name": tools[0]["function"]["name"], "arguments": text}
            except (KeyError, IndexError, TypeError) as exc:
                raise _Refused(400, "a tool needs a function name") from exc
            call = {"index": 0, "id": "call_1", "type": "function", "function": function}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            finish = "tool_calls"
    if not request.get("stream"):
        choice = {"index": 0, "message": message, "finish_reason": finish}
        whole = {**base, "object": "chat.completion", "choices": [choice], "usage": usage}
        return "application/json", json.dumps(whole).encode("utf-8")
    if finish == "tool_calls":
        deltas: list[dict[str, Any]] = [message]
    else:
        text = str(message["content"])
        half = len(text) // 2
        deltas = [{**message, "content": text[:half]}, {"content": text[half:]}]
    chunk = {**base, "object": "chat.completion.chunk"}
    chunks = [
        {**chunk, "choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in deltas
    ]
    last = {"index": 0, "delta": {}, "finish_reason": finish}
    chunks.append({**chunk, "choices": [last], "usage": usage})
    events = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return "text/event-stream", events.encode("utf-8")


def _stream_break_completion(
    request: Mapping[str, Any], *, text: str, error_message: str
) -> tuple[str, bytes]:
    """Emit an optional partial SSE text delta followed by an error event without ``[DONE]``."""
    model = request.get("model") or "testkit"
    events: list[str] = []
    if text:
        chunk = {
            "id": "testkit",
            "created": 1,
            "model": model,
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }
            ],
        }
        events.append(f"data: {json.dumps(chunk)}\n\n")
    events.append(f"data: {json.dumps({'error': {'message': error_message}})}\n\n")
    return "text/event-stream", "".join(events).encode("utf-8")


def _validate_chat_request(
    path: str, headers: Any, raw: bytes, api_key: str | None
) -> dict[str, Any]:
    if not _without_query(path).endswith("/chat/completions"):
        raise _Refused(404, "only chat/completions")
    if api_key is not None:
        scheme, _, key = (headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or key != api_key:
            raise _Refused(401, "wrong API key")
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise _Refused(400, "the body is not JSON") from None
    if not isinstance(body, dict):
        raise _Refused(400, "the body is not a JSON object")
    messages = body.get("messages")
    if not body.get("model") or not isinstance(messages, list) or not messages:
        raise _Refused(400, "the body needs a model and messages")
    if not all(isinstance(message, dict) and message.get("role") for message in messages):
        raise _Refused(400, "each message needs a role")
    return body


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
    """Serve fake OpenAI-compatible model answers on ``base_url``.

    Supports three modes:
    - **Fixed answer** (``answer=...``): answers every valid request with the given text (or as
      the arguments of the first tool call when ``tools`` are present).
    - **Recordings directory** (``recordings=...``): serves recorded answers (and records missing
      ones when ``upstream_url`` is given). While recording, an event stream reaches the client
      part by part, and the recording is written when the answer is whole. A request with no
      matching recording answers 400, never a made-up answer.
    - **Scripted replies** (``says(...)``, ``on_request(...)``, ``clear_replies()``,
      ``hold(...)`` / ``release()``, ``received`` / ``requests``, ``reset()``): tests match
      substrings of the prompt (optionally ``once=True``), register a dynamic request handler,
      inject mid-stream SSE errors with ``LlmReplayServer.StreamBreak``, hold/release in-flight
      requests, and inspect received requests including image/picture parts. The same controls
      are available over HTTP under ``/control/*``.

    A recording is one JSON file in ``recordings``, named by a digest of the request path and
    body. ``ignore_fields`` (top-level keys of the body) and ``ignore_patterns`` (regular
    expressions, masked in every string) are the App's policy for values that change from run
    to run. Everything else must be equal, so a changed prompt is a miss until it is recorded
    again.

    Each request that gets no answer of the model (a miss, a recording that cannot be read, a
    failed upstream) counts in ``missed``. An App can catch that error and degrade, so a test
    that uses the server asserts ``missed == 0`` (or reads ``GET /stats``).
    """

    @dataclass(frozen=True)
    class StreamBreak:
        """Mid-stream SSE error directive: emit ``text`` then an error event with no ``[DONE]``."""

        text: str = ""
        error: str = "the stand-in broke off"

    @dataclass(frozen=True)
    class Reply:
        """Explicit scripted response for ``on_request`` handlers (tool calls or HTTP error)."""

        text: Any = None
        tool_calls: Sequence[Mapping[str, Any]] | None = None
        status: int = 200
        error: str | None = None

    def __init__(
        self,
        recordings: str | os.PathLike[str] | None = None,
        *,
        upstream_url: str | None = None,
        upstream_api_key: str | None = None,
        rewrite: bool = False,
        ignore_fields: Sequence[str] = (),
        ignore_patterns: Sequence[str] = (),
        answer: str | None = None,
        api_key: str | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        tier_name = (env.get("ENVIRONMENT") or "").strip()
        if tier_name:
            from infra2_sdk._core import DEPLOYED_TIERS, RuntimeEnvKey, resolve_tier

            tier_name = (env.get(RuntimeEnvKey.ENVIRONMENT) or "").strip()
            if tier_name and resolve_tier(tier_name) in DEPLOYED_TIERS:
                raise ValueError(
                    f"a model substitute does not run in a deployed tier ({tier_name})"
                )
        if isinstance(ignore_fields, str) or isinstance(ignore_patterns, str):
            raise TypeError("ignore_fields and ignore_patterns take a sequence, not one string")
        if upstream_url is not None:
            from infra2_sdk._core import validate_http_url

            validate_http_url(upstream_url, label="upstream_url", allow_fragment=False)
            if recordings is None:
                raise ValueError("upstream_url requires a recordings directory")
        elif rewrite:
            raise ValueError("rewrite records again: give upstream_url")
        if recordings is not None:
            self._dir: Path | None = Path(recordings)
            if upstream_url is None and not self._dir.is_dir():
                raise ValueError(f"no recordings directory: {self._dir}")
        else:
            self._dir = None
        self._upstream = upstream_url.rstrip("/") if upstream_url else None
        self._key = (upstream_api_key or "").strip()
        self._rewrite = rewrite
        self._ignore_fields = frozenset(ignore_fields)
        self._patterns = tuple(re.compile(pattern) for pattern in ignore_patterns)
        self._answer = answer
        self._api_key = api_key
        self._validate_requests = self._dir is None or api_key is not None
        self._lock = threading.Lock()
        self._used: set[str] = set()
        self._rewritten: set[str] = set()
        self._served = 0
        self._recorded = 0
        self._missed = 0
        self._replies: list[
            tuple[
                str,
                str | None,
                list[dict[str, Any]] | None,
                LlmReplayServer.StreamBreak | None,
                bool,
            ]
        ] = []
        self._request_handler: Callable[[str, list[bytes], dict[str, Any]], Any] | None = None
        self._accepted: list[dict[str, Any]] = []
        self._refused: list[dict[str, str]] = []
        self._checks: list[dict[str, Any]] = []
        self._hold_remaining = 0
        self._held_count = 0
        self._hold_event = threading.Event()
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
    def port(self) -> int:
        """The TCP port this server listens on."""
        return int(self._server.server_address[1])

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

    @property
    def held(self) -> int:
        """The number of requests currently waiting inside a hold gate."""
        with self._lock:
            return self._held_count

    @property
    def received(self) -> dict[str, list[dict[str, Any]]]:
        """Snapshot of ``{"accepted": [...], "refused": [...]}`` (excluding check requests)."""
        with self._lock:
            return {
                "accepted": list(self._accepted),
                "refused": list(self._refused),
            }

    @property
    def requests(self) -> list[dict[str, Any]]:
        """Snapshot of accepted requests, each including ``prompt`` and ``pictures``."""
        with self._lock:
            return list(self._accepted)

    @property
    def checks(self) -> list[dict[str, Any]]:
        """Snapshot of isolated ``testkit-check`` requests."""
        with self._lock:
            return list(self._checks)

    def says(
        self,
        text_in_the_prompt: str,
        reply: Any = None,
        *,
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        once: bool = False,
    ) -> None:
        """Script a reply for prompts containing ``text_in_the_prompt``.

        When ``reply`` is a string or JSON value, it is always returned as assistant text content
        (even when the request offers ``tools``). Pass ``LlmReplayServer.StreamBreak(...)`` as
        ``reply`` to inject a mid-stream SSE error without ``[DONE]``. Pass ``once=True`` to
        consume the rule on its first matching request.
        """
        if not isinstance(text_in_the_prompt, str):
            raise TypeError("text_in_the_prompt must be a string")
        if not isinstance(once, bool):
            raise TypeError("once must be a bool")
        if reply is None and tool_calls is None:
            raise ValueError("give reply or tool_calls")
        if isinstance(reply, LlmReplayServer.StreamBreak):
            if tool_calls is not None:
                raise ValueError("pass either StreamBreak or tool_calls, not both")
            with self._lock:
                self._replies.append((text_in_the_prompt, None, None, reply, once))
            return
        normalized_tools: list[dict[str, Any]] | None = None
        if tool_calls is not None:
            normalized_tools = [dict(call) for call in tool_calls]
            for call in normalized_tools:
                if not call.get("name"):
                    raise ValueError("each tool call needs a name")
        text_reply: str | None = None
        if tool_calls is None:
            text_reply = reply if isinstance(reply, str) else json.dumps(reply)
        with self._lock:
            self._replies.append((text_in_the_prompt, text_reply, normalized_tools, None, once))

    def on_request(
        self,
        handler: Callable[[str, list[bytes], dict[str, Any]], Any] | None,
    ) -> None:
        """Register a dynamic handler called with ``(prompt, pictures, body)``.

        ``pictures`` holds decoded bytes of each ``image_url`` data URL in the last message.
        Return ``None`` to fall through to scripted ``says()`` rules, recordings, or ``answer``.
        Return a string or JSON value for an assistant text reply, ``LlmReplayServer.Reply(...)``
        for tool calls or an HTTP error response, or ``LlmReplayServer.StreamBreak(...)`` for a
        mid-stream SSE error without ``[DONE]``. Pass ``None`` to clear the handler.
        """
        if handler is not None and not callable(handler):
            raise TypeError("handler must be callable or None")
        with self._lock:
            self._request_handler = handler

    def clear_replies(self) -> None:
        """Clear scripted ``says()`` rules and the ``on_request`` handler, keeping request logs."""
        with self._lock:
            self._replies.clear()
            self._request_handler = None

    def hold(self, count: int = 1) -> None:
        """Hold the next ``count`` non-check requests until ``release()`` is called."""
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be an integer of 1 or more")
        with self._lock:
            self._hold_remaining += count

    def release(self) -> int:
        """Release all held requests and clear any remaining hold count."""
        with self._lock:
            released = self._held_count
            self._hold_remaining = 0
            old_event = self._hold_event
            self._hold_event = threading.Event()
        old_event.set()
        return released

    def reset(self) -> None:
        """Clear scripted replies, request handler, recorded request logs, holds, and counters."""
        with self._lock:
            self._replies.clear()
            self._request_handler = None
            self._accepted.clear()
            self._refused.clear()
            self._checks.clear()
            self._used.clear()
            self._rewritten.clear()
            self._served = 0
            self._recorded = 0
            self._missed = 0
            self._hold_remaining = 0
            old_event = self._hold_event
            self._hold_event = threading.Event()
        old_event.set()

    def unused(self) -> list[str]:
        """The recording files that no request used: stale, or not covered by the run."""
        if self._dir is None:
            return []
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
        self.release()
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
        assert self._dir is not None
        digest = hashlib.sha256(
            _canonical({"path": path, "body": self._match_form(body)}).encode("utf-8")
        ).hexdigest()
        return self._dir / f"{digest[:_KEY_LENGTH]}.json"

    def _nearest(self, path: str, body: Any) -> str:
        assert self._dir is not None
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

    def _record_refused(self, path: str, why: str) -> None:
        with self._lock:
            self._refused.append({"path": path, "why": why})

    def _record_accepted(self, path: str, body: Any) -> tuple[str, list[dict[str, str]], bool]:
        is_check = _from_check(body)
        prompt, pictures = _extract_prompt_and_pictures(body)
        with self._lock:
            if is_check:
                self._checks.append({"path": path, "body": body})
            else:
                self._accepted.append(
                    {"path": path, "body": body, "prompt": prompt, "pictures": pictures}
                )
        return prompt, pictures, is_check

    def _maybe_hold(self) -> bool:
        """If a hold is queued, block until ``release()`` or timeout. Returns False on timeout."""
        with self._lock:
            if self._hold_remaining <= 0:
                return True
            self._hold_remaining -= 1
            self._held_count += 1
            event = self._hold_event
        try:
            return event.wait(timeout=_DEFAULT_HOLD_TIMEOUT_SECONDS)
        finally:
            with self._lock:
                self._held_count -= 1

    def _match_script(
        self, prompt: str
    ) -> tuple[str | None, list[dict[str, Any]] | None, LlmReplayServer.StreamBreak | None] | None:
        with self._lock:
            for index, (needle, text_reply, tool_calls, stream_break, once) in enumerate(
                self._replies
            ):
                if needle in prompt:
                    if once:
                        self._replies.pop(index)
                    return text_reply, tool_calls, stream_break
        return None

    def _format_handler_result(
        self, body: Mapping[str, Any], result: Any
    ) -> tuple[int, str, bytes]:
        if isinstance(result, LlmReplayServer.StreamBreak):
            content_type, answer = _stream_break_completion(
                body, text=result.text, error_message=result.error
            )
            return 200, content_type, answer
        if isinstance(result, LlmReplayServer.Reply):
            if result.error is not None or not (200 <= result.status < 300):
                if 200 <= result.status < 300:
                    raise ValueError("Reply with error requires a non-2xx HTTP status")
                message = (
                    result.error if result.error is not None else f"scripted HTTP {result.status}"
                )
                return _error(result.status, "replay_error", message)
            if result.tool_calls is not None:
                content_type, answer = _completion(body, None, tool_calls=result.tool_calls)
                return 200, content_type, answer
            if result.text is not None:
                text_reply = (
                    result.text if isinstance(result.text, str) else json.dumps(result.text)
                )
                content_type, answer = _completion(body, text_reply, wrap_tool=False)
                return 200, content_type, answer
            raise ValueError("Reply needs text, tool_calls, or error/non-2xx status")
        text_reply = result if isinstance(result, str) else json.dumps(result)
        content_type, answer = _completion(body, text_reply, wrap_tool=False)
        return 200, content_type, answer

    def _answer_request(
        self, full_path: str, path: str, headers: Any, raw: bytes, relay: _Relay
    ) -> tuple[int, str, bytes]:
        """The answer to a request. A started ``relay`` has sent it, as far as there is one."""
        try:
            status, content_type, body = self._respond(full_path, path, headers, raw, relay)
        except _Refused as error:
            self._record_refused(full_path, str(error))
            print(f"llm server: refused POST {full_path}: {error}", file=sys.stderr, flush=True)
            status, content_type, body = _error(error.status, "replay_refused", str(error))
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

    def _respond(
        self, full_path: str, path: str, headers: Any, raw: bytes, relay: _Relay
    ) -> tuple[int, str, bytes]:
        if self._validate_requests:
            body: Any = _validate_chat_request(full_path, headers, raw, self._api_key)
        else:
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                return _error(400, "replay_bad_request", "the request body is not JSON")
        prompt, pictures, is_check = self._record_accepted(full_path, body)
        if is_check:
            content_type, answer = _completion(body, "ok" if self._answer is None else self._answer)
            return 200, content_type, answer
        if not self._maybe_hold():
            return _error(504, "replay_hold_timeout", "request hold timed out before release")
        with self._lock:
            handler = self._request_handler
        if handler is not None:
            try:
                result = handler(prompt, _decode_picture_bytes(pictures), copy.deepcopy(body))
                if result is not None:
                    return self._format_handler_result(body, result)
            except Exception as error:  # noqa: BLE001
                message = f"{type(error).__name__}: {error}"
                print(f"llm replay handler failed: {message}", file=sys.stderr, flush=True)
                return _error(500, "replay_handler_error", message)
        scripted = self._match_script(prompt)
        if scripted is not None:
            text_reply, tool_calls, stream_break = scripted
            if stream_break is not None:
                content_type, answer = _stream_break_completion(
                    body, text=stream_break.text, error_message=stream_break.error
                )
                return 200, content_type, answer
            content_type, answer = _completion(
                body, text_reply, tool_calls=tool_calls, wrap_tool=False
            )
            return 200, content_type, answer
        if self._dir is not None:
            return self._respond_recording(path, raw, body, relay)
        if self._answer is not None:
            content_type, answer = _completion(body, self._answer)
            return 200, content_type, answer
        message = (
            f"no scripted reply matched POST {_without_query(path)}. "
            "Set a reply with says(), pass answer=..., or provide a recordings directory."
        )
        return _error(400, "replay_miss", message)

    def _respond_recording(
        self, path: str, raw: bytes, body: Any, relay: _Relay
    ) -> tuple[int, str, bytes]:
        assert self._dir is not None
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
        assert self._dir is not None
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

    def _handle_control(self, action: str, raw: bytes) -> tuple[int, str, bytes]:
        try:
            body: Any = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            return _error(400, "replay_bad_request", "the body is not JSON")
        if not isinstance(body, dict):
            return _error(400, "replay_bad_request", "the body must be a JSON object")
        try:
            if action == "says":
                if "match" not in body:
                    return _error(400, "replay_bad_request", "says needs a 'match' string")
                if "reply" not in body and "tool_calls" not in body:
                    return _error(400, "replay_bad_request", "says needs 'reply' or 'tool_calls'")
                self.says(
                    body["match"],
                    body.get("reply"),
                    tool_calls=body.get("tool_calls"),
                    once=body.get("once", False),
                )
                with self._lock:
                    count = len(self._replies)
                return _json_ok({"rules": count})
            if action == "clear_replies":
                self.clear_replies()
                return _json_ok({"ok": True})
            if action == "hold":
                count = body.get("count", 1)
                self.hold(count)
                with self._lock:
                    return _json_ok(
                        {"held": self._held_count, "hold_remaining": self._hold_remaining}
                    )
            if action == "release":
                released = self.release()
                with self._lock:
                    return _json_ok(
                        {
                            "released": released,
                            "held": self._held_count,
                            "hold_remaining": self._hold_remaining,
                        }
                    )
            if action == "reset":
                self.reset()
                return _json_ok({"ok": True})
        except (TypeError, ValueError) as exc:
            return _error(400, "replay_bad_request", str(exc))
        return _error(404, "replay_not_found", f"unknown control endpoint /control/{action}")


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


def _json_ok(payload: object) -> tuple[int, str, bytes]:
    return 200, "application/json", json.dumps(payload).encode("utf-8")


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
            try:
                self.wfile.write(payload)
            except OSError:
                return

        def do_GET(self) -> None:
            if self.path == _STATS_PATH:
                stats = {
                    "served": owner.served,
                    "recorded": owner.recorded,
                    "missed": owner.missed,
                    "unused": owner.unused(),
                }
                self._send(*_json_ok(stats))
            elif self.path == _RECEIVED_PATH:
                self._send(*_json_ok(owner.received))
            elif self.path == _CHECKS_PATH:
                self._send(*_json_ok(owner.checks))
            elif self.path == _REQUESTS_PATH:
                with owner._lock:
                    hold_remaining = owner._hold_remaining
                self._send(
                    *_json_ok(
                        {
                            "requests": owner.requests,
                            "held": owner.held,
                            "hold_remaining": hold_remaining,
                        }
                    )
                )
            else:
                self._send(
                    *_error(
                        404,
                        "replay_not_found",
                        "only GET /stats, /received, /requests, or /checks",
                    )
                )

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length")
            if length is None or not length.isdigit():
                owner._count_missed()
                self.close_connection = True
                self._send(*_error(411, "replay_bad_request", "Content-Length is required"))
                return
            raw = self.rfile.read(int(length))
            if self.path.startswith(_CONTROL_PREFIX):
                action = self.path.removeprefix(_CONTROL_PREFIX)
                self._send(*owner._handle_control(action, raw))
                return
            path = self.path.removeprefix(_API_PREFIX)
            # A path with no "/" would join the upstream URL as a part of its host name.
            if not path.startswith("/"):
                owner._count_missed()
                self._send(*_error(404, "replay_not_found", "the path does not start with /"))
                return
            relay = _Relay(self)
            answer = owner._answer_request(self.path, path, self.headers, raw, relay)
            if not relay.started:
                self._send(*answer)

    return _Handler
