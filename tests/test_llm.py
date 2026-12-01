"""Black-box tests for `infra2_sdk.llm` derivation, decoding, lifecycle, retries, and SSE."""

from __future__ import annotations

import asyncio
import copy
import json
import pickle
import sys
import threading
import traceback
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from typing import Any

import httpx
import openai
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
    ModelConnectionError,
    ModelHTTPError,
    ModelRateLimitError,
    ModelTimeoutError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from infra2_sdk.llm import (
    DecodingSpec,
    LlmError,
    LlmSettings,
    create_llm_agent,
    stream_text,
)
from infra2_sdk.telemetry import bind_log_context

models.ALLOW_MODEL_REQUESTS = False


def test_llm_settings_from_env_and_decoding_spec_validation() -> None:
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        LlmSettings.from_env({})
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        LlmSettings.from_env({"LLM_PROVIDER": "zai"})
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
    assert settings.base_url == "https://api.z.ai/api/coding/paas/v4"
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


async def test_create_llm_agent_wire_zai_override_providers_and_client_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[tuple[dict[str, str], dict[str, Any]]] = []
    created_http_clients: list[httpx.AsyncClient] = []

    class _SpyAsyncClient(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created_http_clients.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _SpyAsyncClient)

    class _ChatHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode())
            captured_requests.append(({k.lower(): v for k, v in self.headers.items()}, body))
            payload = json.dumps(
                {
                    "id": "chatcmpl-loop",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "wire-ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{srv.server_port}/v4"
    try:
        with models.override_allow_model_requests(True):
            # 1. Z.AI sets extra_body.max_tokens and honors per-run overrides.
            zai_cfg = LlmSettings(
                provider="zai",
                api_key="sk-zai-wire",
                base_url=base_url,
                small_model="glm-5.3-flash",
            )
            zai_agent = create_llm_agent(
                "unit.zai",
                role="small",
                settings=zai_cfg,
                decoding=DecodingSpec(
                    decoding_version="v2", thinking=False, max_tokens=256, timeout=15.0
                ),
            )
            async with zai_agent:
                r1 = await zai_agent.run("first")
                r2 = await zai_agent.run("second", model_settings={"max_tokens": 512})
                assert r1.output == "wire-ok" and r2.output == "wire-ok"
            # http_client closed cleanly when async with agent exits.
            assert created_http_clients[-1].is_closed is True
            assert captured_requests[0][1]["max_tokens"] == 256
            thinking_payload = captured_requests[0][1]["thinking"]
            assert (
                thinking_payload == {"type": "disabled"}
                or thinking_payload.get("clear_thinking") is False
            )
            assert captured_requests[1][1]["max_tokens"] == 512
            assert captured_requests[0][0]["user-agent"]
            assert "x-request-id" not in captured_requests[0][0]

            # 2. Bare agent.run() closes http_client and reopens transparently on 2nd run.
            bare_agent = create_llm_agent(
                "unit.bare",
                role="small",
                settings=zai_cfg,
                decoding=DecodingSpec(max_tokens=128),
            )
            assert (await bare_agent.run("call 1")).output == "wire-ok"
            first_hc = created_http_clients[-1]
            assert first_hc.is_closed is True
            assert (await bare_agent.run("call 2")).output == "wire-ok"
            second_hc = created_http_clients[-1]
            assert second_hc is not first_hc and second_hc.is_closed is True

            # 3. openai-compatible uses OpenAICompatibleProvider cleanly against custom base_url.
            compat_cfg = LlmSettings(
                provider="openai-compatible",
                api_key="sk-compat",
                base_url=base_url,
                small_model="qwen-local",
            )
            compat_agent = create_llm_agent("unit.compat", role="small", settings=compat_cfg)
            assert isinstance(compat_agent.model.wrapped.provider, OpenAICompatibleProvider)
            async with compat_agent:
                assert (await compat_agent.run("ping")).output == "wire-ok"
            assert created_http_clients[-1].is_closed is True

            # 4. openrouter default base_url wires cleanly.
            or_cfg = LlmSettings(
                provider="openrouter",
                api_key="sk-or",
                small_model="openai/gpt-4o-mini",
            )
            or_agent = create_llm_agent("unit.or", role="small", settings=or_cfg)
            assert (
                or_agent.model.wrapped.provider.base_url.rstrip("/")
                == "https://openrouter.ai/api/v1"
            )

        with pytest.raises(ValueError, match="timeout"):
            create_llm_agent(
                "unit.bad_timeout",
                model=TestModel(custom_output_text="ok"),
                model_settings={"timeout": True},
            )
    finally:
        srv.shutdown()
        srv.server_close()


async def test_create_llm_agent_spans_metrics_model_override_retries_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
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

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    try:
        agent = create_llm_agent(
            "unit.summary",
            role="small",
            model=TestModel(custom_output_text="ok-result"),
            decoding=DecodingSpec(decoding_version="unit.v1", thinking=False),
        )
        fake_sl = ModuleType("structlog.contextvars")
        fake_sl.get_contextvars = lambda: {"infra.llm.batch_id": "batch-7"}  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "structlog.contextvars", fake_sl)
        with bind_log_context(**{"infra.llm.prompt_sha256": "abc123"}):
            res = await agent.run(
                "summarize secret payload SECRET_TEXT_99",
                usage_limits=UsageLimits(request_limit=2),
            )
            # Per-run model= and agent.override(model=...) keep call_site telemetry & guards.
            res_run_ovr = await agent.run(
                "override per-run",
                model=TestModel(model_name="ovr-run", custom_output_text="run-ovr-ok"),
            )
            with agent.override(
                model=TestModel(model_name="ovr-ctx", custom_output_text="ctx-ovr-ok")
            ):
                res_ctx_ovr = await agent.run("override ctx")
        assert res.output == "ok-result"
        assert res_run_ovr.output == "run-ovr-ok"
        assert res_ctx_ovr.output == "ctx-ovr-ok"

        spans = span_exporter.get_finished_spans()
        invoke_spans = [s for s in spans if s.name == "invoke_agent unit.summary"]
        chat_spans = [s for s in spans if s.name.startswith("chat ")]
        assert len(invoke_spans) >= 3 and len(chat_spans) >= 3
        assert dict(invoke_spans[0].attributes or {})["infra.llm.prompt_sha256"] == "abc123"
        assert dict(invoke_spans[0].attributes or {})["infra.llm.batch_id"] == "batch-7"
        for cs in chat_spans:
            attrs = dict(cs.attributes or {})
            assert attrs["infra.llm.call_site"] == "unit.summary"
            assert attrs["infra.llm.decoding_version"] == "unit.v1"
        assert "SECRET_TEXT_99" not in str(spans)

        # Metrics include gen_ai.operation.name=chat and infra.llm.* across overrides.
        metric_attrs = [
            dict(dp.attributes or {})
            for rm in metric_reader.get_metrics_data().resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "gen_ai.client.operation.duration"
            for dp in m.data.data_points
        ]
        models_seen = {a.get("gen_ai.request.model") for a in metric_attrs}
        assert models_seen >= {"test", "ovr-run", "ovr-ctx"}
        assert sum(1 for a in metric_attrs if a.get("infra.llm.call_site") == "unit.summary") >= 3

        # A transport timeout is tried again.
        timeout_calls = {"n": 0}

        def _timeout_then_ok(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            timeout_calls["n"] += 1
            if timeout_calls["n"] == 1:
                raise httpx.ConnectTimeout("connect timeout Bearer sk-secret-timeout-1")
            return ModelResponse(parts=[TextPart("recovered-timeout")])

        retrying_agent = create_llm_agent(
            "unit.retry",
            model=FunctionModel(_timeout_then_ok),
            max_attempts=3,
        )
        assert (await retrying_agent.run("hi")).output == "recovered-timeout"
        assert timeout_calls["n"] == 2

        # A terminal provider code fails with no retry, on a status that is retried without
        # the code. The error holds safe fields only.
        terminal_calls = {"n": 0}
        terminal_secret = "-".join(("sk", "leak", "999"))
        terminal_param = "-".join(("leak", "param"))

        def _terminal_fail(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            terminal_calls["n"] += 1
            url = f"https://api.z.ai/api/coding/paas/v4?api_key={terminal_param}"
            resp = httpx.Response(429, request=httpx.Request("POST", url), json={"code": "1113"})
            message = f"Bearer {terminal_secret}"
            raise openai.RateLimitError(message, response=resp, body={"code": "1113"})

        fail_agent = create_llm_agent(
            "unit.terminal",
            model=FunctionModel(_terminal_fail),
            max_attempts=3,
        )
        with pytest.raises(LlmError) as exc_info:
            await fail_agent.run("hi")
        terminal = exc_info.value
        assert terminal_calls["n"] == 1
        assert type(terminal) is LlmError
        assert str(terminal) == "RateLimitError (http=429, provider_code=1113)"
        assert (terminal.status_code, terminal.provider_code) == (429, "1113")
        assert (terminal.retryable, terminal.retry_after) == (False, None)
        assert terminal.model_name == "function:_terminal_fail:"
        # The original exception is not the cause and not the context.
        assert terminal.__cause__ is None and terminal.__context__ is None
        # The traceback shows where the failure started.
        assert "_terminal_fail" in [f.name for f in traceback.extract_tb(terminal.__traceback__)]
        rendered = "".join(traceback.format_exception(terminal))
        assert terminal_secret not in rendered and terminal_param not in rendered
        # A pickle and a copy have the same class and the same fields.
        for duplicate in (pickle.loads(pickle.dumps(terminal)), copy.copy(terminal)):
            assert type(duplicate) is LlmError and str(duplicate) == str(terminal)
            assert vars(duplicate) == vars(terminal)

        # A provider error of pydantic_ai: the object is LlmError and that class also. The
        # body and each credential of the headers do not leave.
        body_secret = "-".join(("sk", "body", "leak", "1"))
        header_secret = "-".join(("sk", "hdr", "leak", "2"))

        def _http_err(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise ModelHTTPError(
                status_code=500,
                model_name="glm",
                body=f"Bearer {body_secret}",
                headers={"Authorization": f"Bearer {header_secret}", "x-request-id": "req-1"},
            )

        http_err_agent = create_llm_agent(
            "unit.http_err",
            model=FunctionModel(_http_err),
            max_attempts=1,
        )
        with pytest.raises(LlmError) as http_exc:
            await http_err_agent.run("hi")
        http_error = http_exc.value
        assert isinstance(http_error, ModelHTTPError) and type(http_error) is not ModelHTTPError
        assert type(http_error).__name__ == "ModelHTTPError"
        assert str(http_error) == "ModelHTTPError (http=500, provider_code=none)"
        assert (http_error.status_code, http_error.retryable) == (500, True)
        assert http_error.body == str(http_error) and http_error.message == str(http_error)
        assert http_error.headers == {"authorization": "[REDACTED]", "x-request-id": "req-1"}
        leaked = "".join(traceback.format_exception(http_error)) + repr(vars(http_error))
        assert body_secret not in leaked and header_secret not in leaked
        # A copy and a pickle keep the class and the safe attributes, and no state of the run.
        for duplicate in (copy.copy(http_error), pickle.loads(pickle.dumps(http_error))):
            assert type(duplicate) is type(http_error) and str(duplicate) == str(http_error)
            assert vars(duplicate) == {
                "model_name": "function:_http_err:",
                "status_code": 500,
                "provider_code": None,
                "retryable": True,
                "retry_after": None,
                "headers": {"authorization": "[REDACTED]", "x-request-id": "req-1"},
                "suggested_model_id": None,
                "hint": None,
                "body": str(http_error),
                "provider_error_code": None,
                "provider_error_type": None,
                "in_stream": False,
                "message": str(http_error),
                "_safe_names": duplicate._safe_names,
            }

        # pydantic_ai names an HTTP error class after its category. The safe error keeps
        # that name and that category class.
        from pydantic_ai import exceptions as pa_exceptions

        def _categorized(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise pa_exceptions._HTTPModelRateLimitError(  # noqa: SLF001
                status_code=429, model_name="glm", body=None, retry_after=60.0
            )

        with pytest.raises(LlmError) as categorized_exc:
            await create_llm_agent(
                "unit.categorized", model=FunctionModel(_categorized), max_attempts=3
            ).run("hi")
        categorized = categorized_exc.value
        assert type(categorized).__name__ == "ModelRateLimitError"
        assert isinstance(categorized, ModelRateLimitError) and isinstance(
            categorized, ModelHTTPError
        )
        assert str(categorized) == "ModelRateLimitError (http=429, provider_code=none)"
        # pydantic_ai renames this class: a pickle finds it by its module attribute.
        for duplicate in (copy.copy(categorized), pickle.loads(pickle.dumps(categorized))):
            assert type(duplicate) is type(categorized)
            assert (str(duplicate), duplicate.retry_after) == (str(categorized), 60.0)

        # The retry capability of pydantic_ai reads the wait of the provider from the safe
        # error: a short wait gets the next attempt, a wait that is too long gets none.
        def _limited(retry_after: float) -> tuple[Any, dict[str, int]]:
            calls = {"n": 0}

            def _fn(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise ModelHTTPError(
                        status_code=429, model_name="glm", body=None, retry_after=retry_after
                    )
                return ModelResponse(parts=[TextPart("after-limit")])

            return create_llm_agent("unit.limit", model=FunctionModel(_fn), max_attempts=3), calls

        limited_agent, limited_calls = _limited(0.01)
        assert (await limited_agent.run("hi")).output == "after-limit"
        assert limited_calls["n"] == 2

        long_agent, long_calls = _limited(30.0)
        with pytest.raises(LlmError) as long_exc:
            await long_agent.run("hi")
        assert long_calls["n"] == 1
        assert (long_exc.value.status_code, long_exc.value.retry_after) == (429, 30.0)
        assert long_exc.value.retryable is True and isinstance(long_exc.value, ModelAPIError)

        # The provider says that a retry does not help: no other attempt.
        hint_calls = {"n": 0}

        def _no_retry_hint(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            hint_calls["n"] += 1
            raise ModelHTTPError(
                status_code=503, model_name="glm", body=None, headers={"x-should-retry": "false"}
            )

        with pytest.raises(LlmError) as hint_exc:
            await create_llm_agent(
                "unit.hint", model=FunctionModel(_no_retry_hint), max_attempts=3
            ).run("hi")
        assert (hint_calls["n"], hint_exc.value.retryable) == (1, False)

        # Each attempt fails: the last error is raised after max_attempts.
        always_calls = {"n": 0}

        def _always_503(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            always_calls["n"] += 1
            raise ModelHTTPError(status_code=503, model_name="glm", body=None, retry_after=0.01)

        with pytest.raises(LlmError, match="http=503"):
            await create_llm_agent(
                "unit.always", model=FunctionModel(_always_503), max_attempts=3
            ).run("hi")
        assert always_calls["n"] == 3

        for bad_attempts in (0, -1, True, 1.5):
            with pytest.raises(ValueError, match="max_attempts"):
                create_llm_agent("unit.bad", model=TestModel(), max_attempts=bad_attempts)  # type: ignore[arg-type]

        # The fallback capability of pydantic_ai selects the safe error by its class.
        backup_calls = {"n": 0}

        def _backup(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            backup_calls["n"] += 1
            return ModelResponse(parts=[TextPart("from-backup")])

        fallback_agent = create_llm_agent(
            "unit.fallback",
            model=FunctionModel(_always_503),
            max_attempts=1,
            capabilities=[ModelFallback(FunctionModel(_backup))],
        )
        assert (await fallback_agent.run("hi")).output == "from-backup"
        assert backup_calls["n"] == 1

        # A transport failure is the timeout or the connection class of pydantic_ai also.
        def _connect_timeout(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise httpx.ConnectTimeout("connect timeout")

        def _connect_error(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise httpx.ConnectError("connection refused")

        for failing, provider_class in (
            (_connect_timeout, ModelTimeoutError),
            (_connect_error, ModelConnectionError),
        ):
            backup_calls["n"] = 0
            transport_agent = create_llm_agent(
                "unit.transport",
                model=FunctionModel(failing),
                max_attempts=1,
                capabilities=[ModelFallback(FunctionModel(_backup))],
            )
            assert (await transport_agent.run("hi")).output == "from-backup"
            assert backup_calls["n"] == 1
            with pytest.raises(LlmError) as transport_exc:
                await create_llm_agent(
                    "unit.transport", model=FunctionModel(failing), max_attempts=1
                ).run("hi")
            assert isinstance(transport_exc.value, provider_class)
            assert transport_exc.value.retryable is True
            assert str(transport_exc.value).endswith("(http=none, provider_code=none)")

        # An exception of pydantic_ai that is not a provider error passes unchanged.
        def _bad_output(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise UnexpectedModelBehavior("the model gave no usable output")

        with pytest.raises(UnexpectedModelBehavior, match="no usable output"):
            await create_llm_agent(
                "unit.behavior", model=FunctionModel(_bad_output), max_attempts=3
            ).run("hi")

        # Other code in the model request: the class name stays, the message does not.
        # The value is built at run time: the source line in a traceback does not hold it.
        value_secret = "-".join(("sk", "value", "leak", "3"))

        def _boom(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise ValueError(f"unexpected Bearer {value_secret}")

        with pytest.raises(LlmError) as boom_exc:
            await create_llm_agent("unit.boom", model=FunctionModel(_boom), max_attempts=3).run(
                "hi"
            )
        assert str(boom_exc.value) == "ValueError (http=none, provider_code=none)"
        assert boom_exc.value.retryable is False
        assert value_secret not in "".join(traceback.format_exception(boom_exc.value))
        assert "_boom" in [f.name for f in traceback.extract_tb(boom_exc.value.__traceback__)]
    finally:
        tp.shutdown()
        mp.shutdown()


async def test_stream_text_usage_redaction_and_limit_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-sse-secret-999")
    ok_agent = create_llm_agent(
        "unit.stream_ok",
        model=TestModel(custom_output_text="stream delta ok"),
        max_attempts=1,
    )
    usage_out: dict[str, int] = {}
    chunks = [chunk async for chunk in stream_text(ok_agent, "hello", usage_out=usage_out)]
    assert "".join(chunks) == "stream delta ok"
    assert usage_out["input_tokens"] >= 0 and usage_out["output_tokens"] > 0

    with pytest.raises(UsageLimitExceeded):
        _ = [
            chunk
            async for chunk in stream_text(
                ok_agent, "hello", usage_limits=UsageLimits(request_limit=0)
            )
        ]

    # A failure when the stream opens: the safe error, not the original one.
    err_agent = create_llm_agent(
        "unit.stream_err",
        model=FunctionModel(
            lambda _m, _i: (_ for _ in ()).throw(RuntimeError("upstream secret Bearer sk-sse-leak"))
        ),
        max_attempts=1,
    )
    with pytest.raises(LlmError) as exc_info:
        _ = [chunk async for chunk in stream_text(err_agent, "hello")]
    assert "sk-sse-leak" not in "".join(traceback.format_exception(exc_info.value))

    # A transport failure when the stream opens gets the next attempt.
    opens = {"n": 0}

    async def _two_chunks(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        yield "opened "
        yield "again"

    class _FlakyOpen(FunctionModel):
        @asynccontextmanager
        async def request_stream(self, *args: Any, **kwargs: Any) -> Any:
            opens["n"] += 1
            if opens["n"] == 1:
                raise httpx.ConnectTimeout("connect timeout Bearer sk-open-leak")
            async with super().request_stream(*args, **kwargs) as stream:
                yield stream

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    flaky_agent = create_llm_agent(
        "unit.stream_flaky", model=_FlakyOpen(stream_function=_two_chunks), max_attempts=2
    )
    assert "".join([chunk async for chunk in stream_text(flaky_agent, "hello")]) == "opened again"
    assert opens["n"] == 2

    # Other code fails after the stream opened: stream_text gives the safe error.
    stream_secret = "-".join(("sk", "stream", "value"))

    async def _value_error_midstream(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        yield "partial "
        raise ValueError(f"bad chunk {stream_secret}")

    value_agent = create_llm_agent(
        "unit.stream_value",
        model=FunctionModel(stream_function=_value_error_midstream),
        max_attempts=1,
    )
    with pytest.raises(LlmError) as value_exc:
        _ = [chunk async for chunk in stream_text(value_agent, "hello")]
    assert str(value_exc.value) == "ValueError (http=none, provider_code=none)"
    assert value_exc.value.__cause__ is None and value_exc.value.__context__ is None
    assert stream_secret not in "".join(traceback.format_exception(value_exc.value))

    # A provider failure after the stream opened: the safe error, and no other attempt.
    mid_calls = {"n": 0}
    mid_secret = "-".join(("sk", "mid", "leak"))

    async def _fails_midstream(_msgs: list[ModelMessage], _info: AgentInfo) -> Any:
        mid_calls["n"] += 1
        yield "partial "
        raise httpx.ReadError(f"read failed Bearer {mid_secret}")

    mid_agent = create_llm_agent(
        "unit.stream_mid", model=FunctionModel(stream_function=_fails_midstream), max_attempts=3
    )
    seen: list[str] = []
    with pytest.raises(LlmError) as mid_exc:
        async for chunk in stream_text(mid_agent, "hello"):
            seen.append(chunk)
    assert (mid_calls["n"], mid_exc.value.retryable) == (1, True)
    assert str(mid_exc.value) == "ReadError (http=none, provider_code=none)"
    assert mid_secret not in "".join(traceback.format_exception(mid_exc.value))
