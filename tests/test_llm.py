"""Black-box tests for `infra2_sdk.llm`: settings, wire format, errors, telemetry, streams."""

from __future__ import annotations

import asyncio
import copy
import http.client
import json
import os
import pickle
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import UsageLimits, models
from pydantic_ai.capabilities import ModelFallback
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    ModelQuotaExceededError,
    ModelRequestRejectedError,
    ModelUnavailableError,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from infra2_sdk.llm import (
    DecodingSpec,
    LlmSettings,
    LlmStandIn,
    create_llm_agent,
    stream_text,
)
from infra2_sdk.telemetry import bind_log_context

models.ALLOW_MODEL_REQUESTS = False

# Built at run time: a traceback prints source lines, and these lines must not hold them.
BODY_SECRET = "-".join(("body", "secret", "1"))
COOKIE_SECRET = "-".join(("cookie", "secret", "2"))


class _ChatServer:
    """A local chat endpoint. ``plan`` holds the status, or the status and the error code,
    of the next answers; ``"sse-error"`` streams two deltas and then an error event."""

    def __init__(self) -> None:
        self.plan: list[Any] = []
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.connections: set[Any] = set()
        chat = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                chat.connections.add(self.client_address)
                chat.requests.append(({k.lower(): v for k, v in self.headers.items()}, body))
                answer = chat.plan.pop(0) if chat.plan else 200
                if answer == "sse-error":
                    self._stream(body)
                    return
                status, code = answer if isinstance(answer, tuple) else (answer, "code-1")
                message = {"role": "assistant", "content": "wire-ok"}
                payload: dict[str, Any] = {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": f"{body['model']}-served",
                    "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                }
                if status != 200:
                    payload = {"error": {"message": f"upstream {BODY_SECRET}", "code": code}}
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Set-Cookie", f"sid={COOKIE_SECRET}")
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, body: dict[str, Any]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for text in ("one", "two"):
                    delta = {"role": "assistant", "content": text}
                    chunk = {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body["model"],
                        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                    }
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                event = {"error": {"message": f"upstream {BODY_SECRET}", "code": "code-1"}}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.close_connection = True

            def log_message(self, *_a: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/v4"

    def settings(self, provider: str = "openai-compatible") -> LlmSettings:
        return LlmSettings(
            provider=provider, api_key="sk-local", base_url=self.base_url, small_model="model-s"
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def chat() -> Iterator[_ChatServer]:
    server = _ChatServer()
    try:
        with models.override_allow_model_requests(True):
            yield server
    finally:
        server.close()


@pytest.fixture
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The retry of pydantic_ai sleeps with ``asyncio.sleep``."""

    async def _no_sleep(_delay: float, *_a: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)


def _secrets_in(error: BaseException) -> list[str]:
    text = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    return [secret for secret in (BODY_SECRET, COOKIE_SECRET) if secret in text]


def test_llm_settings_dumps_hide_the_api_key_unless_the_context_reveals_it() -> None:
    settings = LlmSettings(provider="openai", api_key="llm-secret-5", small_model="m")
    assert settings.model_dump()["api_key"] == "[REDACTED]"
    assert json.loads(settings.model_dump_json())["api_key"] == "[REDACTED]"
    assert settings.model_dump(context={"reveal_secrets": True})["api_key"] == "llm-secret-5"
    assert "llm-secret-5" not in repr(settings)
    assert settings.api_key == "llm-secret-5"


def test_the_dump_hides_the_api_key_under_an_alias_too() -> None:
    from pydantic import ConfigDict, Field

    class _Aliased(LlmSettings):
        model_config = ConfigDict(serialize_by_alias=True)
        api_key: str = Field(repr=False, alias="Token")

    settings = _Aliased(provider="openai", Token="llm-secret-5", small_model="m")
    assert settings.model_dump()["Token"] == "[REDACTED]"
    assert settings.model_dump(by_alias=False)["api_key"] == "[REDACTED]"
    assert "llm-secret-5" not in settings.model_dump_json()
    assert settings.model_dump(context={"reveal_secrets": True})["Token"] == "llm-secret-5"


def test_llm_settings_from_env_and_decoding_spec_validation() -> None:
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        LlmSettings.from_env({})
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        LlmSettings.from_env({"LLM_PROVIDER": "zai"})
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        LlmSettings.from_env({"LLM_API_KEY": "sk-only"})
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        LlmSettings.from_env({"LLM_SMALL_MODEL": "glm-5.3-flash"})
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        LlmSettings.from_env({"LLM_PROVIDER": "openai-compatible", "LLM_API_KEY": "k"})
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        LlmSettings.from_env({"LLM_PROVIDER": "OPENAI-COMPATIBLE", "LLM_API_KEY": "k"})
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        LlmSettings.from_env({"LLM_PROVIDER": "zai", "LLM_API_KEY": "k"}, api_key="   ")
    with pytest.raises(ValueError, match="LLM provider"):
        LlmSettings(provider="   ", api_key="k")
    with pytest.raises(ValueError, match="unsupported LLM provider"):
        LlmSettings(provider="unknown-prov", api_key="k")
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        LlmSettings(provider="openai-compatible", api_key="k")
    with pytest.raises(ValueError, match="base_url"):
        LlmSettings(provider="zai", api_key="k", base_url="not-a-url")

    settings = LlmSettings.from_env(
        {
            "LLM_PROVIDER": "zai",
            "LLM_API_KEY": "sk-llm-secret-111",
            "LLM_SMALL_MODEL": "glm-5.3-flash",
            "LLM_LARGE_MODEL": "glm-5",
            "LLM_MULTIMODAL_MODEL": "glm-4v",
        }
    )
    assert "sk-llm-secret-111" not in repr(settings)
    assert settings.base_url is None
    assert settings.role_model("small") == "glm-5.3-flash"
    assert settings.role_model("large") == "glm-5"
    assert settings.role_model("multimodal") == "glm-4v"
    with pytest.raises(ValueError, match="unknown model role"):
        settings.role_model("invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="LLM_SMALL_MODEL"):
        LlmSettings(provider="zai", api_key="k").role_model("small")

    with pytest.raises(ValueError, match="boolean"):
        DecodingSpec(max_tokens=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DecodingSpec(timeout=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        DecodingSpec(timeout=float("inf"))


async def test_wire_format_providers_and_connections(chat: _ChatServer) -> None:
    zai = create_llm_agent(
        "unit.zai",
        model="glm-4.7",
        settings=chat.settings("zai"),
        decoding=DecodingSpec(decoding_version="v2", thinking=False, max_tokens=256, timeout=15),
    )
    assert (await zai.run("first")).output == "wire-ok"
    assert (await zai.run("second", model_settings={"max_tokens": 512})).output == "wire-ok"
    # Z.AI gets `max_tokens` only, also for the setting of one run.
    for (headers, body), limit in zip(chat.requests, (256, 512), strict=True):
        assert (body["max_tokens"], "max_completion_tokens" in body) == (limit, False)
        assert body["thinking"]["type"] == "disabled"
        assert not {"traceparent", "x-request-id"} & set(headers)
    assert zai.model.settings["timeout"] == 15

    # The requests of one agent share one connection. `async with` closes the client.
    chat.connections.clear()
    agent = create_llm_agent("unit.compat", settings=chat.settings())
    for _ in range(3):
        await agent.run("ping")
    assert len(chat.connections) == 1
    # The SDK sets no timeout of its own: that of pydantic_ai applies.
    assert "timeout" not in (agent.model.settings or {})
    assert isinstance(agent.model.provider, OpenAICompatibleProvider)
    async with agent:
        await agent.run("ping")
    assert agent.model.client.is_closed() is True
    assert (await agent.run("after the close")).output == "wire-ok"

    router = create_llm_agent(
        "unit.router",
        model="vendor/model-x",
        settings=LlmSettings(provider="openrouter", api_key="sk-or"),
    )
    assert router.model.model_name == "vendor/model-x"
    # With no LLM_BASE_URL, each provider of pydantic_ai uses its own URL.
    assert router.model.provider.base_url.rstrip("/") == "https://openrouter.ai/api/v1"
    vendor = create_llm_agent(
        "unit.vendor", model="glm-4.7", settings=LlmSettings(provider="zai", api_key="sk-zai")
    )
    assert vendor.model.provider.base_url.rstrip("/") == "https://api.z.ai/api/paas/v4"

    with pytest.raises(ValueError, match="timeout"):
        create_llm_agent("unit.bad", model=TestModel(), model_settings={"timeout": True})
    with pytest.raises(ValueError, match="call_site"):
        create_llm_agent("Bad Site", model=TestModel())
    for bad_attempts in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="max_attempts"):
            create_llm_agent("unit.bad", model=TestModel(), max_attempts=bad_attempts)  # type: ignore[arg-type]


async def test_a_request_is_sent_once_unless_the_app_asks_for_more(
    chat: _ChatServer, no_wait: None
) -> None:
    chat.plan = [503]
    with pytest.raises(ModelUnavailableError):
        await create_llm_agent("unit.once", settings=chat.settings()).run("hi")
    assert len(chat.requests) == 1


async def test_provider_error_keeps_its_class_and_loses_the_provider_text(
    chat: _ChatServer, no_wait: None
) -> None:
    agent = create_llm_agent("unit.errors", settings=chat.settings(), max_attempts=3)

    # (answers, error class, status, requests sent)
    for plan, error_class, status, sent in (
        ([503, 503, 503], ModelUnavailableError, 503, 3),
        ([400], ModelRequestRejectedError, 400, 1),
    ):
        chat.plan, chat.requests = list(plan), []
        with pytest.raises(error_class) as info:
            await agent.run("hi")
        error = info.value
        assert isinstance(error, ModelHTTPError) and error.status_code == status
        assert len(chat.requests) == sent
        assert str(error) == f"{type(error).__name__} (http={status}, provider_code=code-1)"
        assert error.model_name == "model-s" and error.provider_error_code == "code-1"
        assert error.headers is not None and error.headers["set-cookie"] == "[REDACTED]"
        assert error.__cause__ is None and error.__context__ is None
        for item in (error, copy.copy(error), pickle.loads(pickle.dumps(error))):
            assert type(item) is type(error) and _secrets_in(item) == []

    # The history of a run that recovered has no text of the failed attempt.
    chat.plan = [503]
    recovered = await agent.run("hi")
    assert recovered.output == "wire-ok"
    assert BODY_SECRET.encode() not in recovered.all_messages_json()

    # pydantic_ai knows the codes of Z.AI: 1113 is a used-up quota, 1302 is a rate limit.
    zai = create_llm_agent("unit.codes", settings=chat.settings("zai"), max_attempts=3)
    chat.plan, chat.requests = [(429, "1113")], []
    with pytest.raises(ModelQuotaExceededError):
        await zai.run("hi")
    assert len(chat.requests) == 1
    chat.plan, chat.requests = [(429, "1302")], []
    assert (await zai.run("hi")).output == "wire-ok"
    assert len(chat.requests) == 2

    # The fallback capability selects the error by its class.
    backup = FunctionModel(lambda _m, _i: ModelResponse(parts=[TextPart("from-backup")]))
    chat.plan = [503]
    with_backup = create_llm_agent(
        "unit.fallback",
        settings=chat.settings(),
        max_attempts=1,
        capabilities=[ModelFallback(backup)],
    )
    assert (await with_backup.run("hi")).output == "from-backup"


async def test_free_text_in_an_error_attribute_does_not_stay() -> None:
    """A code or a note that holds text is not a code: it does not stay on the error."""

    def _fail(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        error = ModelHTTPError(
            status_code=500,
            model_name="model-s",
            body={"detail": BODY_SECRET},
            headers={"Authorization": f"Bearer {BODY_SECRET}", "x-request-id": "req-1"},
            provider_error_code=f"code {BODY_SECRET}",
            hint=BODY_SECRET,
            retry_after=2.5,
        )
        error.suggested_model_id = BODY_SECRET
        error.add_note(BODY_SECRET)
        raise error

    with pytest.raises(ModelHTTPError) as info:
        await create_llm_agent("unit.attrs", model=FunctionModel(_fail), max_attempts=1).run("hi")
    error = info.value
    assert _secrets_in(error) == [] and not hasattr(error, "__notes__")
    assert str(error) == "ModelHTTPError (http=500, provider_code=redacted)"
    assert (error.body, error.hint, error.retry_after) == (None, None, 2.5)
    assert error.suggested_model_id is None
    # pydantic_ai builds the text of a copy again, from the safe attributes.
    copied = pickle.loads(pickle.dumps(error))
    assert _secrets_in(copied) == [] and "Did you mean" not in str(copied)
    assert error.headers == {"authorization": "[REDACTED]", "x-request-id": "req-1"}


async def test_an_exception_that_is_not_of_the_provider_passes_unchanged() -> None:
    cause = RuntimeError("the cause")
    bug = ValueError("application detail")
    bug.__cause__ = cause

    def _bug(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise bug

    failing = create_llm_agent("unit.bug", model=FunctionModel(_bug))
    with pytest.raises(ValueError, match="^application detail$") as info:
        await failing.run("hi")
    assert info.value is bug and bug.__cause__ is cause

    with pytest.raises(UsageLimitExceeded):
        await create_llm_agent("unit.limit", model=TestModel()).run(
            "hi", usage_limits=UsageLimits(request_limit=0)
        )

    # The same in a stream: an error of a tool is the error of the application.
    async def _call_tool(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        yield {0: DeltaToolCall(name="lookup", json_args="{}", tool_call_id="call-1")}

    streaming = create_llm_agent("unit.tool", model=FunctionModel(stream_function=_call_tool))

    @streaming.tool_plain
    def lookup() -> str:
        raise KeyError("row 7")

    with pytest.raises(KeyError, match="row 7"):
        _ = [delta async for delta in stream_text(streaming, "hi")]


async def test_spans_metrics_and_model_override(
    chat: _ChatServer, no_wait: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    span_exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(span_exporter))
    metric_reader = InMemoryMetricReader()
    mp = MeterProvider(metric_readers=[metric_reader])
    otel_trace._TRACER_PROVIDER_SET_ONCE._done = False
    otel_trace._TRACER_PROVIDER = None
    otel_trace.set_tracer_provider(tp)
    otel_metrics._internal._METER_PROVIDER_SET_ONCE._done = False
    otel_metrics._internal._METER_PROVIDER = None
    otel_metrics.set_meter_provider(mp)
    fake_structlog = ModuleType("structlog.contextvars")
    fake_structlog.get_contextvars = lambda: {"infra.llm.batch_id": "batch-7"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "structlog.contextvars", fake_structlog)

    prompt = "-".join(("prompt", "secret", "3"))
    try:
        agent = create_llm_agent(
            "unit.summary",
            settings=chat.settings(),
            decoding=DecodingSpec(decoding_version="unit.v1"),
            max_attempts=2,
        )
        chat.plan = [503]
        with bind_log_context(**{"infra.llm.prompt_sha256": "abc123"}):
            await agent.run(prompt)
            # A model of one run and of `override` has the same call-site telemetry.
            await agent.run(prompt, model=TestModel(model_name="run-model"))
            with agent.override(model=TestModel(model_name="context-model")):
                await agent.run(prompt)

        spans = span_exporter.get_finished_spans()
        rendered = str(
            [
                (s.name, dict(s.attributes or {}), s.status.description)
                + tuple(str(dict(event.attributes or {})) for event in s.events)
                for s in spans
            ]
        )
        assert prompt not in rendered
        runs = [s for s in spans if s.name == "invoke_agent unit.summary"]
        requests = [s for s in spans if s.name.startswith("chat ")]
        assert (len(runs), len(requests)) == (3, 3)
        for span in (*runs, *requests):
            attrs = dict(span.attributes or {})
            assert attrs["infra.llm.call_site"] == "unit.summary"
            assert attrs["infra.llm.decoding_version"] == "unit.v1"
            assert attrs["infra.llm.prompt_sha256"] == "abc123"
            assert attrs["infra.llm.batch_id"] == "batch-7"

        points = [
            (
                point.attributes["gen_ai.request.model"],
                point.attributes["gen_ai.response.model"],
                point.attributes.get("error.type"),
            )
            for resource in metric_reader.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == "gen_ai.client.operation.duration"
            for point in metric.data.data_points
            if point.attributes["infra.llm.call_site"] == "unit.summary"
        ]
        # One point for each attempt: the failed one has the class of its error.
        assert sorted(points, key=str) == [
            ("context-model", "context-model", None),
            ("model-s", "model-s", "ModelUnavailableError"),
            ("model-s", "model-s-served", None),
            ("run-model", "run-model", None),
        ]
    finally:
        tp.shutdown()
        mp.shutdown()


async def test_stream_text_gives_each_delta_usage_and_safe_errors(chat: _ChatServer) -> None:
    async def _letters(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        for letter in "abc":
            yield letter

    letters = create_llm_agent("unit.stream", model=FunctionModel(stream_function=_letters))
    usage: dict[str, int] = {}
    assert [d async for d in stream_text(letters, "hi", usage_out=usage)] == ["a", "b", "c"]
    assert usage["input_tokens"] > 0 and usage["output_tokens"] > 0

    with pytest.raises(UsageLimitExceeded):
        limits = UsageLimits(request_limit=0)
        _ = [d async for d in stream_text(letters, "hi", usage_limits=limits)]

    # Another task can read one delta and close the stream.
    stream = stream_text(letters, "hi")
    assert await asyncio.create_task(anext(stream)) == "a"
    await asyncio.create_task(stream.aclose())

    # A provider error in the open stream: the deltas arrive, then the safe error.
    agent = create_llm_agent("unit.stream_error", settings=chat.settings(), max_attempts=3)
    chat.plan, seen = ["sse-error"], []
    with pytest.raises(ModelAPIError) as info:
        async for delta in stream_text(agent, "hi"):
            seen.append(delta)
    assert seen == ["one", "two"] and len(chat.requests) == 1
    assert str(info.value) == f"{type(info.value).__name__} (http=none, provider_code=code-1)"
    assert _secrets_in(info.value) == []


async def test_stream_text_continues_across_tool_calls() -> None:
    calls = 0

    async def _with_tool(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            yield "Let me "
            yield "look. "
            yield {0: DeltaToolCall(name="balance", json_args="{}", tool_call_id="call-1")}
        else:
            yield "The balance "
            yield "is 42."

    agent = create_llm_agent("unit.stream_tools", model=FunctionModel(stream_function=_with_tool))

    @agent.tool_plain
    def balance() -> str:
        return "42"

    usage: dict[str, int] = {}
    chunks = [delta async for delta in stream_text(agent, "balance?", usage_out=usage)]
    assert "".join(chunks) == "Let me look. The balance is 42."
    assert calls == 2
    assert usage["input_tokens"] > 0 and usage["output_tokens"] > 0

    calls = 0
    sep_chunks = [delta async for delta in stream_text(agent, "balance?", part_separator="\n\n")]
    assert "".join(sep_chunks) == "Let me look. \n\nThe balance is 42."
    assert calls == 2

    # Counter-example: no tool call yields exact deltas with no duplicates.
    async def _plain(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        for chunk in ("Hello", ", ", "world", "!"):
            yield chunk

    plain = create_llm_agent("unit.stream_plain", model=FunctionModel(stream_function=_plain))
    assert [delta async for delta in stream_text(plain, "hi")] == ["Hello", ", ", "world", "!"]


async def test_stream_text_rejects_structured_output_type() -> None:
    from pydantic import BaseModel
    from pydantic_ai import NativeOutput, PromptedOutput, ToolOutput
    from pydantic_ai.exceptions import UserError

    class Summary(BaseModel):
        headline: str

    for output_type in (
        Summary,
        list[str],
        str | Summary,
        NativeOutput(Summary),
        ToolOutput(Summary),
        PromptedOutput(Summary),
    ):
        agent = create_llm_agent(
            "unit.stream_struct",
            model=TestModel(custom_output_args={"headline": "ok"}),
            output_type=output_type,
        )
        with pytest.raises(UserError, match="text responses"):
            _ = [delta async for delta in stream_text(agent, "summarize")]

    # Per-run output_type override must also be refused.
    plain = create_llm_agent("unit.stream_struct_run", model=TestModel())
    with pytest.raises(UserError, match="text responses"):
        _ = [delta async for delta in stream_text(plain, "summarize", output_type=Summary)]


async def test_stream_text_raises_when_output_validator_rejects_text() -> None:
    from pydantic_ai import ModelRetry, TextOutput
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    calls = 0

    async def _bad_then_good(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            yield "bad "
            yield "draft"
        else:
            yield "good "
            yield "final"

    agent = create_llm_agent(
        "unit.stream_validator_reject", model=FunctionModel(stream_function=_bad_then_good)
    )

    @agent.output_validator
    def _reject_bad(output: str) -> str:
        if "bad" in output:
            raise ModelRetry("try again")
        return output

    seen: list[str] = []
    with pytest.raises(UnexpectedModelBehavior, match="retries are not supported"):
        async for delta in stream_text(agent, "write"):
            seen.append(delta)
    assert seen == ["bad ", "draft"]
    assert calls == 1

    # TextOutput processor raising ModelRetry behaves the same way.
    calls = 0

    def _reject_proc(output: str) -> str:
        if "bad" in output:
            raise ModelRetry("try again")
        return output

    proc_agent = create_llm_agent(
        "unit.stream_text_output_reject",
        model=FunctionModel(stream_function=_bad_then_good),
        output_type=TextOutput(_reject_proc),
    )
    seen = []
    with pytest.raises(UnexpectedModelBehavior, match="retries are not supported"):
        async for delta in stream_text(proc_agent, "write"):
            seen.append(delta)
    assert seen == ["bad ", "draft"]
    assert calls == 1

    # Accepting validator and normal tool retry still stream normally.
    tool_calls = 0
    model_calls = 0

    async def _tool_retry_then_answer(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            yield "Checking. "
            yield {0: DeltaToolCall(name="flaky", json_args="{}", tool_call_id="c1")}
        elif model_calls == 2:
            yield {0: DeltaToolCall(name="flaky", json_args="{}", tool_call_id="c2")}
        else:
            yield "Done."

    ok_agent = create_llm_agent(
        "unit.stream_validator_ok", model=FunctionModel(stream_function=_tool_retry_then_answer)
    )

    @ok_agent.tool_plain
    def flaky() -> str:
        nonlocal tool_calls
        tool_calls += 1
        if tool_calls == 1:
            raise ModelRetry("retry tool")
        return "ok"

    @ok_agent.output_validator
    def _accept_all(output: str) -> str:
        return output.strip()

    assert "".join([delta async for delta in stream_text(ok_agent, "go")]) == "Checking. Done."
    assert tool_calls == 2 and model_calls == 3


@pytest.mark.parametrize("bad", ["\u201ckey\u201d", "\ufeffkey", "key\n", "two words", "k\u00e9y"])
def test_an_api_key_that_no_header_can_hold_is_refused_without_its_text(bad: str) -> None:
    with pytest.raises(ValueError, match="printable ASCII") as refused:
        LlmSettings(provider="openai", api_key=bad, small_model="m")
    assert bad not in str(refused.value) and bad not in repr(refused.value)


async def test_a_fallback_model_is_refused_also_inside_a_wrapper_and_for_one_run() -> None:
    def _fallback() -> FallbackModel:
        return FallbackModel(TestModel(), TestModel())

    for model in (_fallback(), WrapperModel(_fallback())):
        with pytest.raises(ValueError, match="ModelFallback"):
            await create_llm_agent("unit.fallback", model=model).run("hi")
    with pytest.raises(ValueError, match="ModelFallback"):
        await create_llm_agent("unit.fallback", model=TestModel()).run("hi", model=_fallback())


async def test_count_tokens_raises_a_safe_provider_error() -> None:
    class _Counting(TestModel):
        async def count_tokens(self, *_a: Any, **_k: Any) -> Any:
            raise ModelHTTPError(status_code=400, model_name="m", body={"error": BODY_SECRET})

    agent = create_llm_agent("unit.count", model=_Counting())
    with pytest.raises(ModelHTTPError) as failed:
        await agent.run("hi", usage_limits=UsageLimits(count_tokens_before_request=True))
    error = failed.value
    assert error.status_code == 400 and error.body is None
    assert BODY_SECRET not in "".join(traceback.format_exception(error)) + repr(vars(error))


async def test_closing_a_text_stream_stops_its_run() -> None:
    stopped = asyncio.Event()

    async def _endless(_messages: list[ModelMessage], _info: AgentInfo) -> Any:
        try:
            while True:
                yield "x"
                await asyncio.sleep(0)
        finally:
            stopped.set()

    agent = create_llm_agent("unit.close", model=FunctionModel(stream_function=_endless))
    stream = stream_text(agent, "hi")
    assert await anext(stream) == "x"
    await stream.aclose()
    assert stopped.is_set()


async def test_provider_error_preserves_hashed_body_fingerprint_and_type() -> None:
    """ModelAPIError keeps error code/type and sha256/byte_length without raw secret text."""
    import hashlib

    raw_body = {
        "error": {
            "code": "rate_limit_exceeded",
            "type": "tokens",
            "message": f"bad secret {BODY_SECRET}",
        }
    }

    def _fail_rich(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=429, model_name="m", body=raw_body)

    with pytest.raises(ModelHTTPError) as exc_info:
        await create_llm_agent("unit.hash", model=FunctionModel(_fail_rich), max_attempts=1).run(
            "hi"
        )
    err = exc_info.value
    assert _secrets_in(err) == [] and err.body is None
    assert err.provider_error_code == "rate_limit_exceeded"
    assert err.provider_error_type == "tokens"
    canonical = json.dumps(raw_body, ensure_ascii=False).encode("utf-8")
    assert err.response_byte_length == len(canonical)
    assert err.response_sha256 == hashlib.sha256(canonical).hexdigest()


def _post(base_url: str, body: dict[str, Any]) -> tuple[int, str]:
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def _ask(base_url: str, prompt: str) -> str:
    """One run of a real agent: its own HTTP client, request shaping and response parsing."""
    settings = LlmSettings(
        provider="openai-compatible", api_key="sk-local", base_url=base_url, small_model="model-s"
    )
    agent = create_llm_agent("tests.replay", settings=settings, max_attempts=1)
    return agent.run_sync(prompt).output


def _record(chat: _ChatServer, directory: Path, prompt: str, **options: Any) -> None:
    with LlmStandIn(
        directory, upstream_url=chat.base_url, upstream_api_key="sk-upstream-secret", **options
    ) as recorder:
        assert _ask(recorder.base_url, prompt) == "wire-ok"
        assert recorder.recorded == 1


def test_a_recorded_answer_replays_through_a_real_agent_without_the_provider(
    chat: _ChatServer, tmp_path: Path
) -> None:
    # The key can reach a body, for example in a prompt that quotes an error.
    prompt = "read this statement, the key is sk-upstream-secret"
    _record(chat, tmp_path, prompt)
    assert chat.requests[0][0]["authorization"] == "Bearer sk-upstream-secret"
    [recording] = list(tmp_path.glob("*.json"))
    stored = recording.read_text("utf-8")
    assert "read this statement, the key is [REDACTED]" in stored
    assert "sk-upstream-secret" not in stored

    with LlmStandIn(tmp_path) as replay:
        assert _ask(replay.base_url, prompt) == "wire-ok"
        assert (replay.served, replay.missed, replay.unused()) == (1, 0, [])
    assert len(chat.requests) == 1  # the replay called no provider


def test_a_changed_prompt_is_a_miss_that_names_the_difference(
    chat: _ChatServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _record(chat, tmp_path, "read this statement")
    with LlmStandIn(tmp_path) as replay:
        with pytest.raises(ModelHTTPError) as raised:
            _ask(replay.base_url, "read that statement")
        assert raised.value.status_code == 400
        assert (replay.served, replay.missed) == (0, 1)
        assert replay.unused() == [next(tmp_path.glob("*.json")).name]
    said = capsys.readouterr().err
    assert "llm replay miss" in said
    assert "differs first at $.messages[0].content" in said


def test_the_app_names_the_values_that_change_from_run_to_run(
    chat: _ChatServer, tmp_path: Path
) -> None:
    dates = [r"\d{4}-\d{2}-\d{2}"]
    _record(chat, tmp_path, "today is 2026-01-31", ignore_patterns=dates)
    with LlmStandIn(tmp_path, ignore_patterns=dates) as replay:
        assert _ask(replay.base_url, "today is 2026-12-22") == "wire-ok"
    with LlmStandIn(tmp_path) as strict, pytest.raises(ModelHTTPError):
        _ask(strict.base_url, "today is 2026-12-22")


def test_ignored_fields_are_not_part_of_the_match_and_a_type_change_is(
    chat: _ChatServer, tmp_path: Path
) -> None:
    body = {"model": "model-s", "max_tokens": 20, "request_id": "a"}
    with LlmStandIn(tmp_path, upstream_url=chat.base_url, ignore_fields=["request_id"]) as recorder:
        recorded = _post(recorder.base_url, body)
    with LlmStandIn(tmp_path, ignore_fields=["request_id"]) as replay:
        assert _post(replay.base_url, {**body, "request_id": "b"}) == recorded
        assert _post(replay.base_url, {**body, "max_tokens": 20.0})[0] == 400


def test_an_upstream_failure_passes_through_and_is_not_recorded(
    chat: _ChatServer, tmp_path: Path
) -> None:
    chat.plan = [503]
    with LlmStandIn(tmp_path, upstream_url=chat.base_url) as recorder:
        status, _ = _post(recorder.base_url, {"model": "model-s"})
        assert (status, recorder.recorded, recorder.missed) == (503, 0, 1)
    assert list(tmp_path.glob("*.json")) == []


def test_rewrite_records_an_existing_answer_again(chat: _ChatServer, tmp_path: Path) -> None:
    _record(chat, tmp_path, "read this statement")
    _record(chat, tmp_path, "read this statement", rewrite=True)
    assert len(chat.requests) == 2
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_replay_refuses_a_missing_directory_and_a_rewrite_without_an_upstream(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="no recordings directory"):
        LlmStandIn(tmp_path / "absent", environ={})
    with pytest.raises(ValueError, match="give upstream_url"):
        LlmStandIn(tmp_path, rewrite=True, environ={})
    with pytest.raises(ValueError, match="needs a recordings directory|requires a recordings"):
        LlmStandIn(upstream_url="http://127.0.0.1:1/v1", environ={})
    with pytest.raises(ValueError, match="upstream_url"):
        LlmStandIn(tmp_path, upstream_url="not-a-url", environ={})
    for one_string in ({"ignore_fields": "request_id"}, {"ignore_patterns": r"\d+"}):
        with pytest.raises(TypeError, match="take a sequence"):
            LlmStandIn(tmp_path, environ={}, **one_string)


def test_the_replay_command_serves_and_reports_its_counts(
    chat: _ChatServer, tmp_path: Path
) -> None:
    _record(chat, tmp_path, "read this statement")
    command = [sys.executable, "-m", "infra2_sdk.llm", "replay", "--recordings", str(tmp_path)]
    process = subprocess.Popen(
        [*command, "--port", "0"], stdout=subprocess.PIPE, text=True, env={**os.environ}
    )
    try:
        assert process.stdout is not None
        banner = process.stdout.readline().strip()
        assert banner.startswith("llm replay on http://127.0.0.1:")
        base_url = banner.removeprefix("llm replay on ")
        assert _ask(base_url, "read this statement") == "wire-ok"
        with urllib.request.urlopen(base_url.removesuffix("/v1") + "/stats", timeout=5) as reply:
            stats = json.load(reply)
        assert stats == {"served": 1, "recorded": 0, "missed": 0, "unused": []}
    finally:
        process.terminate()
        process.wait(timeout=10)
    missing = subprocess.run(
        [*command[:-1], str(tmp_path / "absent")], capture_output=True, text=True, timeout=30
    )
    assert missing.returncode == 2
    assert "no recordings directory" in missing.stderr


def _delta(model: str, content: str) -> bytes:
    chunk = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
    }
    return f"data: {json.dumps(chunk)}\n\n".encode()


_WORDS = ("one ", "two ", "three ", "four ", "five ", "six")
_ANSWER = [_delta("model-s", word) for word in _WORDS] + [b"data: [DONE]\n\n"]


class _SlowStream:
    """An upstream that sends a chunked event stream one part at a time.

    ``parts`` are the chunks. ``pause`` passes before each part after the first. ``gate`` holds
    back the second part until it is set, ``tail`` the end of the body after the last part.
    """

    def __init__(
        self,
        *,
        parts: list[bytes] = _ANSWER,
        pause: float = 0.0,
        tail: float = 0.0,
        gate: Any = None,
    ) -> None:
        self.finished = threading.Event()
        slow = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for index, part in enumerate(parts):
                    if index == 1 and gate is not None:
                        gate.wait(10)
                    if index:
                        time.sleep(pause)
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                time.sleep(tail)
                slow.finished.set()
                self.wfile.write(b"0\r\n\r\n")

            def log_message(self, *_a: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _open(base_url: str, timeout: float = 5.0) -> http.client.HTTPResponse:
    request = urllib.request.Request(
        f"{base_url}/chat/completions", data=b'{"model": "model-s"}', method="POST"
    )
    return urllib.request.urlopen(request, timeout=timeout)


async def _stream(base_url: str, timeout: float) -> str:
    settings = LlmSettings(
        provider="openai-compatible", api_key="sk-local", base_url=base_url, small_model="model-s"
    )
    agent = create_llm_agent(
        "tests.replay", settings=settings, max_attempts=1, decoding=DecodingSpec(timeout=timeout)
    )
    return "".join([delta async for delta in stream_text(agent, "think for a long time")])


async def test_a_long_streamed_answer_is_recorded_through_a_client_with_a_timeout(
    tmp_path: Path,
) -> None:
    # Six pauses: the whole answer takes longer than the timeout, no single part does.
    upstream = _SlowStream(pause=0.3)
    try:
        with (
            models.override_allow_model_requests(True),
            LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder,
        ):
            assert await _stream(recorder.base_url, 1.2) == "".join(_WORDS)
            assert (recorder.recorded, recorder.missed) == (1, 0)
    finally:
        upstream.close()
    with models.override_allow_model_requests(True), LlmStandIn(tmp_path) as replay:
        assert await _stream(replay.base_url, 1.2) == "".join(_WORDS)
        assert (replay.served, replay.missed) == (1, 0)


def test_each_part_reaches_the_client_before_the_upstream_sends_the_next(tmp_path: Path) -> None:
    gate = threading.Event()
    upstream = _SlowStream(gate=gate)
    try:
        with (
            LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder,
            _open(recorder.base_url) as response,
        ):
            assert response.read(len(_ANSWER[0])) == _ANSWER[0]
            assert not upstream.finished.is_set() and recorder.recorded == 0
            assert list(tmp_path.glob("*.json")) == []
            gate.set()
            assert response.read() == b"".join(_ANSWER[1:])
    finally:
        gate.set()
        upstream.close()
    [recording] = list(tmp_path.glob("*.json"))
    stored = json.loads(recording.read_text("utf-8"))["response"]
    assert stored == {
        "status": 200,
        "content_type": "text/event-stream",
        "body": b"".join(_ANSWER).decode(),
    }


def test_a_relayed_stream_leaves_the_connection_for_the_next_request(tmp_path: Path) -> None:
    upstream = _SlowStream()
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            host, port = recorder.base_url.removeprefix("http://").removesuffix("/v1").split(":")
            connection = http.client.HTTPConnection(host, int(port), timeout=5)
            try:
                used = []
                for _ in range(2):
                    connection.request("POST", "/v1/chat/completions", body=b'{"model": "m"}')
                    used.append(connection.sock)
                    assert connection.getresponse().read() == b"".join(_ANSWER)
                assert used[0] is used[1]
            finally:
                connection.close()
            assert (recorder.recorded, recorder.served) == (1, 1)
    finally:
        upstream.close()


def test_an_http_1_0_client_gets_the_stream_without_chunks(tmp_path: Path) -> None:
    upstream = _SlowStream()
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            port = int(recorder.base_url.removesuffix("/v1").rsplit(":", 1)[1])
            body = b'{"model": "model-s"}'
            with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                client.sendall(
                    b"POST /v1/chat/completions HTTP/1.0\r\n"
                    + b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
                )
                received = b""
                while part := client.recv(65536):
                    received += part
    finally:
        upstream.close()
    headers, _, answer = received.partition(b"\r\n\r\n")
    assert b"Transfer-Encoding" not in headers
    assert answer == b"".join(_ANSWER)


@pytest.mark.parametrize(
    "parts",
    [_ANSWER, [*_ANSWER[:-1], b"data: [DO", b"NE]\n\n"]],
    ids=["one-part", "two-parts"],
)
def test_the_end_mark_reaches_the_client_only_when_the_answer_is_recorded(
    parts: list[bytes], tmp_path: Path
) -> None:
    # A client can stop at the end mark, while the upstream still holds the connection.
    upstream = _SlowStream(parts=parts, pause=0.02, tail=0.5)
    try:
        with (
            LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder,
            _open(recorder.base_url) as response,
        ):
            while response.readline().strip() != b"data: [DONE]":
                pass
            assert recorder.recorded == 1
            assert len(list(tmp_path.glob("*.json"))) == 1
    finally:
        upstream.close()


def test_a_client_that_leaves_does_not_stop_the_recording(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = threading.Event()
    upstream = _SlowStream(pause=0.05, gate=gate)
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            port = int(recorder.base_url.removesuffix("/v1").rsplit(":", 1)[1])
            body = b'{"model": "model-s"}'
            with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                client.sendall(
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: replay\r\n"
                    + b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
                )
                received = b""
                while b'"one "' not in received:
                    part = client.recv(65536)
                    assert part, received
                    received += part
            gate.set()
            assert upstream.finished.wait(10)
            deadline = time.monotonic() + 5
            while recorder.recorded == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (recorder.recorded, recorder.missed) == (1, 0)
    finally:
        gate.set()
        upstream.close()
    with LlmStandIn(tmp_path) as replay, _open(replay.base_url) as response:
        assert response.read() == b"".join(_ANSWER)
    assert "Traceback" not in capsys.readouterr().err


class _CutShort:
    """An upstream that answers 200 and closes before the answer is whole."""

    def __init__(
        self, content_type: str, part: bytes, headers: tuple[tuple[str, str], ...] = ()
    ) -> None:
        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1" if headers else "HTTP/1.0"

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.close_connection = True
                self.wfile.write(part)

            def log_message(self, *_a: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_a_json_answer_that_ends_early_is_not_recorded(tmp_path: Path) -> None:
    part = b'{"choices": [{"message": {"content": "part'
    upstream = _CutShort("application/json", part)
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            status, said = _post(recorder.base_url, {"model": "model-s"})
            assert status == 502 and "ended early" in said
            assert (recorder.recorded, recorder.missed) == (0, 1)
    finally:
        upstream.close()
    assert list(tmp_path.glob("*.json")) == []


_PART = b'data: {"choices": [{"delta": {"content": "partial "}}]}\n\n'


@pytest.mark.parametrize(
    ("part", "headers"),
    [
        # A body that ends when the connection closes.
        (_PART, ()),
        # The end mark as words of the answer is not the end mark.
        (b'data: {"choices": [{"delta": {"content": "data: [DONE]"}}]}\n\n', ()),
        # A chunked body without its last chunk.
        (b"%x\r\n%s\r\n" % (len(_PART), _PART), (("Transfer-Encoding", "chunked"),)),
        # Fewer bytes than announced, with the end mark in them.
        (_PART + b"data: [DONE]\n\n", (("Content-Length", "9999"),)),
    ],
)
def test_a_stream_that_ends_early_is_not_recorded_and_does_not_look_whole(
    part: bytes,
    headers: tuple[tuple[str, str], ...],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    upstream = _CutShort("text/event-stream", part, headers)
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            with _open(recorder.base_url) as response:
                assert response.status == 200
                with pytest.raises(http.client.IncompleteRead) as raised:
                    response.read()
            assert b"data: [DONE]" not in raised.value.partial.splitlines()
            assert (recorder.recorded, recorder.missed) == (0, 1)
    finally:
        upstream.close()
    assert list(tmp_path.glob("*.json")) == []
    assert "llm replay failed: the upstream answer ended early" in capsys.readouterr().err


def test_a_cut_stream_closes_the_connection_of_a_client_that_keeps_it(tmp_path: Path) -> None:
    upstream = _CutShort("text/event-stream", _PART)
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            host, port = recorder.base_url.removeprefix("http://").removesuffix("/v1").split(":")
            connection = http.client.HTTPConnection(host, int(port), timeout=5)
            try:
                connection.request("POST", "/v1/chat/completions", body=b'{"model": "m"}')
                # With the connection left open, the client waits for the rest until it times out.
                with pytest.raises(http.client.IncompleteRead):
                    connection.getresponse().read()
            finally:
                connection.close()
    finally:
        upstream.close()


@pytest.mark.parametrize(
    "damage",
    [
        "<<<<<<< ours",
        '{"format": 9}',
        '{"format": 1}',
        "[]",
        '{"format": 1, "response": {"status": "200", "content_type": "a/b", "body": ""}}',
    ],
)
def test_a_recording_that_cannot_be_read_is_a_counted_failure(
    damage: str, chat: _ChatServer, tmp_path: Path
) -> None:
    _record(chat, tmp_path, "read this statement")
    next(tmp_path.glob("*.json")).write_text(damage, "utf-8")
    with LlmStandIn(tmp_path) as replay:
        with pytest.raises(ModelAPIError):
            _ask(replay.base_url, "read this statement")
        assert (replay.served, replay.missed) == (0, 1)


def test_two_queries_are_two_recordings_and_neither_is_stored(
    chat: _ChatServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = {"model": "model-s"}
    with LlmStandIn(tmp_path, upstream_url=chat.base_url) as recorder:
        for version in ("a", "b"):
            url = f"{recorder.base_url}/chat/completions?key=app-secret-{version}"
            request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
            with urllib.request.urlopen(request, timeout=5) as response:
                assert response.status == 200
        assert recorder.recorded == 2
    stored = [file.read_text("utf-8") for file in tmp_path.glob("*.json")]
    assert len(stored) == 2 and not any("app-secret" in text for text in stored)
    with LlmStandIn(tmp_path) as replay:
        request = urllib.request.Request(
            f"{replay.base_url}/chat/completions?key=app-secret-c",
            data=json.dumps(body).encode(),
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(request, timeout=5)
    said = capsys.readouterr().err
    assert "differs only in the query" in said and "app-secret" not in said


def test_a_stream_end_mark_needs_no_space(tmp_path: Path) -> None:
    part = b'data: {"choices": []}\n\ndata:[DONE]\n\n'
    upstream = _CutShort("text/event-stream", part)
    try:
        with LlmStandIn(tmp_path, upstream_url=upstream.base_url) as recorder:
            assert _post(recorder.base_url, {"model": "model-s"})[0] == 200
            assert recorder.recorded == 1
    finally:
        upstream.close()


def test_a_path_without_a_slash_does_not_reach_the_upstream(
    chat: _ChatServer, tmp_path: Path
) -> None:
    with LlmStandIn(
        tmp_path, upstream_url=chat.base_url, upstream_api_key="sk-upstream-secret"
    ) as recorder:
        host, port = recorder.base_url.removeprefix("http://").removesuffix("/v1").split(":")
        connection = http.client.HTTPConnection(host, int(port), timeout=5)
        try:
            # Joined to the upstream URL as it is, this would name another host.
            connection.request("POST", "@other.invalid/v1", body=b"{}")
            assert connection.getresponse().status == 404
        finally:
            connection.close()
    assert chat.requests == []


def test_recordings_mode_never_falls_back_to_fixed_answer(
    chat: _ChatServer, tmp_path: Path
) -> None:
    _record(chat, tmp_path, "recorded prompt")
    with LlmStandIn(tmp_path, answer="should-never-be-returned") as replay:
        assert _ask(replay.base_url, "recorded prompt") == "wire-ok"
        with pytest.raises(ModelHTTPError) as raised:
            _ask(replay.base_url, "missing prompt")
        assert raised.value.status_code == 400
        assert (replay.served, replay.missed) == (1, 1)


def test_the_two_replay_commands_of_the_document_record_then_replay(
    chat: _ChatServer, tmp_path: Path
) -> None:
    doc = (Path(__file__).resolve().parents[1] / "docs" / "llm.md").read_text(encoding="utf-8")
    record, replay = [
        shlex.split(line)
        for block in re.findall(r"```bash\n(.*?)```", doc, flags=re.S)
        for line in block.splitlines()
        if line.startswith("python -m infra2_sdk.llm replay ")
    ]
    env = {**os.environ, "LLM_API_KEY": "sk-upstream-secret", "ENVIRONMENT": ""}

    def _argv(command: list[str]) -> list[str]:
        # The document's command, with this test's interpreter, directory, provider and port.
        argv = [sys.executable, *command[1:], "--port", "0"]
        argv[argv.index("--recordings") + 1] = str(tmp_path / "recordings")
        if "--upstream" in argv:
            argv[argv.index("--upstream") + 1] = chat.base_url
        return argv

    def _run(command: list[str]) -> str:
        with subprocess.Popen(_argv(command), stdout=subprocess.PIPE, text=True, env=env) as served:
            try:
                assert served.stdout is not None
                banner = served.stdout.readline().strip()
                assert " on http://127.0.0.1:" in banner, banner
                return _ask(banner.rsplit(" ", 1)[1], "read this statement")
            finally:
                served.terminate()

    assert "--upstream" in record and "--upstream" not in replay
    assert _run(record) == "wire-ok"
    assert _run(replay) == "wire-ok"
    assert len(chat.requests) == 1  # the replay called no provider
    for tier in ("preview", "staging", "production"):
        refused = subprocess.run(
            _argv(replay),
            capture_output=True,
            text=True,
            timeout=30,
            env={**env, "ENVIRONMENT": tier},
        )
        assert refused.returncode == 2, (tier, refused.stdout)
        assert "does not run in a deployed tier" in refused.stderr


@pytest.mark.parametrize("tier", ["preview", "staging", "production"])
def test_a_substitute_does_not_start_in_a_deployed_tier(tier: str) -> None:
    with pytest.raises(ValueError, match="does not run in a deployed tier"):
        LlmStandIn(environ={"ENVIRONMENT": tier})


def test_a_substitute_starts_in_sandbox_tier() -> None:
    with LlmStandIn(environ={"ENVIRONMENT": "sandbox"}) as server:
        assert server.port > 0


def test_close_stops_serve_forever_of_another_thread() -> None:
    server = LlmStandIn()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    assert _post(server.base_url, {"model": "model-s"})[0] == 400
    server.close()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_fixed_mode_and_api_key_enforcement() -> None:
    with LlmStandIn(answer='{"headline": "fixed"}', api_key="secret-k") as server:
        unauth = urllib.request.Request(
            f"{server.base_url}/chat/completions",
            data=json.dumps(
                {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(unauth, timeout=5)
        assert exc.value.code == 401

        auth = urllib.request.Request(
            f"{server.base_url}/chat/completions",
            data=json.dumps(
                {
                    "model": "m",
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{"type": "function", "function": {"name": "emit"}}],
                }
            ).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret-k"},
            method="POST",
        )
        with urllib.request.urlopen(auth, timeout=5) as resp:
            body = json.load(resp)
        call = body["choices"][0]["message"]["tool_calls"][0]
        assert call["function"] == {"name": "emit", "arguments": '{"headline": "fixed"}'}
        assert len(server.received["refused"]) == 1
        assert len(server.received["accepted"]) == 1


def test_scripted_mode_says_hold_release_pictures_and_reset() -> None:
    import base64

    image_bytes = b"\x89PNG\r\n\x1a\nfake"
    image_url = f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}"
    with LlmStandIn(answer="fallback") as server:
        server.says("invoice", {"total": 42})
        server.says("lookup", tool_calls=[{"name": "get_rate", "arguments": {"pair": "USD"}}])
        server.hold(1)

        result: dict[str, Any] = {}

        def _send_held() -> None:
            status, payload = _post(
                server.base_url,
                {
                    "model": "m",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "read invoice"},
                                {"type": "image_url", "image_url": {"url": image_url}},
                            ],
                        }
                    ],
                },
            )
            result["status"] = status
            result["payload"] = json.loads(payload)

        worker = threading.Thread(target=_send_held, daemon=True)
        worker.start()
        deadline = time.monotonic() + 5
        while server.held == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.held == 1
        assert len(server.requests) == 1
        req = server.requests[0]
        assert req["prompt"] == "read invoice"
        assert req["pictures"] == [
            {
                "url": image_url,
                "media_type": "image/png",
                "data_base64": base64.b64encode(image_bytes).decode(),
            }
        ]
        assert server.release() == 1
        worker.join(timeout=5)
        assert result["status"] == 200
        assert result["payload"]["choices"][0]["message"]["content"] == '{"total": 42}'

        status, tool_raw = _post(
            server.base_url,
            {"model": "m", "messages": [{"role": "user", "content": "please lookup USD"}]},
        )
        assert status == 200
        tool_call = json.loads(tool_raw)["choices"][0]["message"]["tool_calls"][0]
        assert tool_call["function"] == {"name": "get_rate", "arguments": '{"pair": "USD"}'}

        server.reset()
        assert server.requests == []
        assert server.held == 0
        status, after_reset = _post(
            server.base_url,
            {"model": "m", "messages": [{"role": "user", "content": "read invoice"}]},
        )
        assert status == 200
        assert json.loads(after_reset)["choices"][0]["message"]["content"] == "fallback"


def test_docs_llm_testmodel_example_runs() -> None:
    import re

    doc = (Path(__file__).resolve().parents[1] / "docs" / "llm.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", doc, flags=re.S)
    assert blocks, "docs/llm.md must include a runnable Python TestModel example"
    example = blocks[0]
    assert "TestModel" in example
    namespace: dict[str, Any] = {}
    exec(compile(example, "docs/llm.md", "exec"), namespace)  # noqa: S102


async def test_scripted_says_returns_text_with_tools_and_supports_once() -> None:
    tools = [{"type": "function", "function": {"name": "get_balance"}}]
    with LlmStandIn(answer="fallback") as server:
        server.says("hello", "first reply", once=True)
        server.says("hello", "second reply")

        for expected in ("first reply", "second reply", "second reply"):
            status, raw = _post(
                server.base_url,
                {
                    "model": "m",
                    "messages": [{"role": "user", "content": "hello"}],
                    "tools": tools,
                },
            )
            assert status == 200
            choice = json.loads(raw)["choices"][0]
            assert choice["finish_reason"] == "stop"
            assert choice["message"] == {"role": "assistant", "content": expected}

        # /control/says supports once=True and /control/clear_replies keeps request history.
        before_count = len(server.requests)
        ctl = urllib.request.Request(
            f"{server.base_url.removesuffix('/v1')}/control/clear_replies",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(ctl, timeout=5) as resp:
            assert resp.status == 200
        assert len(server.requests) == before_count

        ctl_says = urllib.request.Request(
            f"{server.base_url.removesuffix('/v1')}/control/says",
            data=json.dumps({"match": "ping", "reply": "pong once", "once": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(ctl_says, timeout=5) as resp:
            assert resp.status == 200
        s1, r1 = _post(
            server.base_url, {"model": "m", "messages": [{"role": "user", "content": "ping"}]}
        )
        s2, r2 = _post(
            server.base_url, {"model": "m", "messages": [{"role": "user", "content": "ping"}]}
        )
        assert (s1, json.loads(r1)["choices"][0]["message"]["content"]) == (200, "pong once")
        assert (s2, json.loads(r2)["choices"][0]["message"]["content"]) == (200, "fallback")


async def test_on_request_handler_pictures_tools_stream_break_and_clear_replies() -> None:
    import base64

    image_bytes = b"\x89PNG\r\n\x1a\npayload"
    image_url = f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}"
    tools = [{"type": "function", "function": {"name": "search"}}]
    seen_calls: list[tuple[str, list[bytes], bool, int]] = []
    turns: list[Any] = [
        LlmStandIn.Reply(tool_calls=[{"name": "search", "arguments": {"q": "coffee"}}]),
        "Plain answer with tools.",
        LlmStandIn.StreamBreak(text="It was a ", error="the stand-in broke off"),
    ]

    with LlmStandIn(answer="fallback") as server:
        server.says("fallthrough", [{"index": 0, "category": "FOOD"}])

        def handle(prompt: str, pictures: list[bytes], body: dict[str, Any]) -> Any:
            seen_calls.append((prompt, pictures, bool(body.get("tools")), len(server.requests)))
            if body.get("tools"):
                return turns.pop(0) if turns else "no more turns"
            if pictures:
                return {"saw_bytes": len(pictures[0])}
            if "fail-http" in prompt:
                return LlmStandIn.Reply(status=503, error="busy")
            if "boom" in prompt:
                raise RuntimeError("handler exploded")
            return None

        server.on_request(handle)

        # 1. Pictures decoded to bytes and JSON dict returned as assistant text.
        status, raw = _post(
            server.base_url,
            {
                "model": "m",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "describe"},
                            {"type": "image_url", "image_url": {"url": image_url}},
                        ],
                    }
                ],
            },
        )
        assert status == 200
        assert json.loads(raw)["choices"][0]["message"]["content"] == json.dumps(
            {"saw_bytes": len(image_bytes)}
        )
        assert seen_calls[-1][1] == [image_bytes]

        # 2. Sequential turns with tools: tool_calls -> plain text -> SSE StreamBreak.
        s1, r1 = _post(
            server.base_url,
            {
                "model": "m",
                "tools": tools,
                "messages": [{"role": "user", "content": "find coffee"}],
            },
        )
        assert s1 == 200
        assert json.loads(r1)["choices"][0]["message"]["tool_calls"][0]["function"] == {
            "name": "search",
            "arguments": '{"q": "coffee"}',
        }
        s2, r2 = _post(
            server.base_url,
            {
                "model": "m",
                "tools": tools,
                "messages": [{"role": "user", "content": "summarize"}],
            },
        )
        assert s2 == 200
        c2 = json.loads(r2)["choices"][0]
        assert (c2["finish_reason"], c2["message"]) == (
            "stop",
            {"role": "assistant", "content": "Plain answer with tools."},
        )

        # StreamBreak raw SSE check (no [DONE]) and real pydantic-ai stream_text check.
        s3, r3 = _post(
            server.base_url,
            {
                "model": "m",
                "tools": tools,
                "stream": True,
                "messages": [{"role": "user", "content": "break here"}],
            },
        )
        assert s3 == 200
        assert '"It was a "' in r3
        assert '{"error": {"message": "the stand-in broke off"}}' in r3
        assert "[DONE]" not in r3

        # 3. Returning None falls through to scripted says() rules (JSON list kept as text).
        s4, r4 = _post(
            server.base_url,
            {"model": "m", "messages": [{"role": "user", "content": "fallthrough prompt"}]},
        )
        assert s4 == 200
        assert json.loads(r4)["choices"][0]["message"]["content"] == json.dumps(
            [{"index": 0, "category": "FOOD"}]
        )

        # 4. Explicit HTTP error and raised handler exception both count in missed.
        s5, r5 = _post(
            server.base_url,
            {"model": "m", "messages": [{"role": "user", "content": "fail-http"}]},
        )
        assert s5 == 503 and "busy" in r5
        s6, r6 = _post(
            server.base_url,
            {"model": "m", "messages": [{"role": "user", "content": "boom"}]},
        )
        assert s6 == 500 and "standin_handler_error" in r6
        assert server.missed == 2

        # 5. says(..., StreamBreak, once=True) works end-to-end through stream_text().
        server.clear_replies()
        assert len(server.requests) == 7
        server.says("cut", LlmStandIn.StreamBreak(text="part ", error="cut off"), once=True)
        settings = LlmSettings(
            provider="openai-compatible",
            api_key="sk-local",
            base_url=server.base_url,
            small_model="model-s",
        )
        agent = create_llm_agent("tests.streambreak", settings=settings, max_attempts=1)
        seen_deltas: list[str] = []
        with models.override_allow_model_requests(True), pytest.raises(ModelAPIError):
            async for delta in stream_text(agent, "cut"):
                seen_deltas.append(delta)
        assert "".join(seen_deltas) == "part "
        # After once=True consumed the break and clear_replies cleared handler, fallback answers.
        s7, r7 = _post(
            server.base_url,
            {"model": "m", "messages": [{"role": "user", "content": "cut"}]},
        )
        assert s7 == 200
        assert json.loads(r7)["choices"][0]["message"]["content"] == "fallback"

        # 6. Input validation checks.
        with pytest.raises(TypeError, match="callable"):
            server.on_request("not-callable")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="once"):
            server.says("x", "y", once="yes")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="StreamBreak"):
            server.says("x", LlmStandIn.StreamBreak(), tool_calls=[{"name": "t"}])
        # Handler format errors return 500 standin_handler_error.
        for bad_result in (
            LlmStandIn.Reply(status=200, error="bad"),
            LlmStandIn.Reply(status=201, error="bad"),
            LlmStandIn.Reply(),
            object(),
        ):
            server.on_request(lambda _p, _pics, _b, r=bad_result: r)
            s_bad, r_bad = _post(
                server.base_url, {"model": "m", "messages": [{"role": "user", "content": "x"}]}
            )
            assert s_bad == 500
            assert json.loads(r_bad)["error"]["type"] == "standin_handler_error"

        # Mutating body inside on_request must not corrupt server.requests.
        def mutator(_p: str, _pics: list[bytes], body: dict[str, Any]) -> str:
            body["messages"].clear()
            body["mutated"] = True
            return "ok"

        server.on_request(mutator)
        s_mut, _ = _post(
            server.base_url, {"model": "m", "messages": [{"role": "user", "content": "keep me"}]}
        )
        assert s_mut == 200
        assert server.requests[-1]["body"]["messages"] == [{"role": "user", "content": "keep me"}]
        assert "mutated" not in server.requests[-1]["body"]

        server.on_request(None)
        server.clear_replies()
        assert len(server.requests) == 14
        server.reset()
        assert server.requests == [] and server.missed == 0
