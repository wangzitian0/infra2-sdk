"""Black-box tests for `infra2_sdk.llm` derivation, decoding, lifecycle, retries, and SSE."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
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
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelHTTPError,
    ModelTimeoutError,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from infra2_sdk.llm import (
    DecodingSpec,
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
            usage_limits=UsageLimits(request_limit=2),
        )
        fake_sl = ModuleType("structlog.contextvars")
        fake_sl.get_contextvars = lambda: {"infra.llm.batch_id": "batch-7"}  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "structlog.contextvars", fake_sl)
        with bind_log_context(**{"infra.llm.prompt_sha256": "abc123"}):
            res = await agent.run("summarize secret payload SECRET_TEXT_99")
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

        # ConnectTimeout wraps as ModelTimeoutError so RetryOnModelErrors retries cleanly.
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

        # ModelHTTPError scrubs headers & body; terminal 1113 fails without retrying.
        terminal_calls = {"n": 0}

        def _terminal_fail(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            terminal_calls["n"] += 1
            req = httpx.Request("POST", "https://api.z.ai/api/coding/paas/v4?api_key=leak-param")
            resp = httpx.Response(401, request=req, json={"code": "1113"})
            raise openai.AuthenticationError(
                "Bearer sk-leak-999", response=resp, body={"code": "1113"}
            )

        fail_agent = create_llm_agent(
            "unit.terminal",
            model=FunctionModel(_terminal_fail),
            max_attempts=3,
        )
        with pytest.raises(RuntimeError) as exc_info:
            await fail_agent.run("hi")
        assert terminal_calls["n"] == 1
        assert "sk-leak-999" not in str(exc_info.value) and "leak-param" not in str(exc_info.value)

        def _http_err(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise ModelHTTPError(
                status_code=500,
                model_name="glm",
                body="Bearer sk-body-leak-1",
                headers={"Authorization": "Bearer sk-hdr-leak-2"},
            )

        http_err_agent = create_llm_agent(
            "unit.http_err",
            model=FunctionModel(_http_err),
            max_attempts=1,
        )
        with pytest.raises(ModelHTTPError) as http_exc:
            await http_err_agent.run("hi")
        assert "sk-body-leak-1" not in str(http_exc.value)
        assert "sk-hdr-leak-2" not in str(http_exc.value.headers)
        assert isinstance(ModelConnectionError("m", "err"), Exception)
        assert isinstance(ModelTimeoutError("m", "err"), Exception)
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

    err_agent = create_llm_agent(
        "unit.stream_err",
        model=FunctionModel(
            lambda _m, _i: (_ for _ in ()).throw(RuntimeError("upstream secret Bearer sk-sse-leak"))
        ),
        max_attempts=1,
    )
    with pytest.raises(RuntimeError) as exc_info:
        _ = [chunk async for chunk in stream_text(err_agent, "hello")]
    assert "sk-sse-leak" not in str(exc_info.value)
