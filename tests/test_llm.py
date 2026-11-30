"""Black-box tests for `infra2_sdk.llm`: env derivation, decoding, retries, redaction, and SSE."""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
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

from infra2_sdk.llm import (
    DecodingSpec,
    LlmSettings,
    create_llm_agent,
    stream_text,
)
from infra2_sdk.telemetry import bind_log_context

models.ALLOW_MODEL_REQUESTS = False


def test_llm_settings_from_env_and_decoding_spec() -> None:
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

    zai_ms = DecodingSpec(
        decoding_version="todo.v1",
        thinking=False,
        temperature=0.1,
        max_tokens=256,
        timeout=12.0,
    )._to_model_settings(provider="zai")
    assert zai_ms["thinking"] is False
    assert zai_ms["extra_body"] == {"max_tokens": 256}
    assert zai_ms["temperature"] == 0.1 and zai_ms["timeout"] == 12.0

    with pytest.raises(ValueError, match="boolean"):
        DecodingSpec(max_tokens=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DecodingSpec(timeout=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        DecodingSpec(timeout=float("inf"))


def test_create_llm_agent_providers_user_agent_and_zai_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_clients: list[dict[str, Any]] = []

    class _FakeAsyncOpenAI:
        chat = SimpleNamespace(completions=object())

        def __init__(self, **kwargs: Any) -> None:
            self.base_url = kwargs.get("base_url", "https://api.openai.com/v1")
            captured_clients.append(kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeAsyncOpenAI)

    for prov, base in (
        ("openrouter", None),
        ("zai", None),
        ("openai-compatible", "https://vllm.internal/v1"),
    ):
        cfg = LlmSettings(
            provider=prov,
            api_key=f"sk-{prov}",
            base_url=base,
            small_model="openai/m-small" if prov == "openrouter" else "m-small",
        )
        agent = create_llm_agent(
            "unit.provider",
            role="small",
            settings=cfg,
            decoding=DecodingSpec(decoding_version="v2", max_tokens=100, timeout=15.0),
            model_settings={"max_tokens": 200},
        )
        assert agent is not None
        if prov == "zai":
            # Z.AI patch updates extra_body["max_tokens"] to match overridden max_tokens=200.
            assert agent.model_settings["extra_body"] == {"max_tokens": 200}

    assert captured_clients[0]["base_url"] == "https://openrouter.ai/api/v1"
    assert captured_clients[1]["base_url"] == "https://api.z.ai/api/coding/paas/v4"
    assert captured_clients[2]["base_url"] == "https://vllm.internal/v1"
    for kw in captured_clients:
        assert kw["max_retries"] == 0
        hc = kw["http_client"]
        assert isinstance(hc, httpx.AsyncClient)
        assert hc.timeout.read == 15.0
        assert hc.timeout.connect == 5.0
        assert hc.follow_redirects is False
        assert hc.headers["user-agent"].startswith("infra2-sdk/")
        assert hc.event_hooks["request"] == []

    with pytest.raises(ValueError, match="timeout"):
        create_llm_agent(
            "unit.bad_timeout",
            model=TestModel(custom_output_text="ok"),
            model_settings={"timeout": True},
        )


async def test_create_llm_agent_spans_metrics_transport_retries_and_redaction(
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
        assert res.output == "ok-result"

        spans = span_exporter.get_finished_spans()
        invoke_spans = [s for s in spans if s.name == "invoke_agent unit.summary"]
        chat_spans = [s for s in spans if s.name.startswith("chat ")]
        assert len(invoke_spans) >= 1 and len(chat_spans) >= 1
        assert dict(invoke_spans[0].attributes or {})["infra.llm.prompt_sha256"] == "abc123"
        assert dict(invoke_spans[0].attributes or {})["infra.llm.batch_id"] == "batch-7"
        attrs = dict(chat_spans[0].attributes or {})
        assert attrs["infra.llm.call_site"] == "unit.summary"
        assert attrs["infra.llm.decoding_version"] == "unit.v1"
        assert "SECRET_TEXT_99" not in str(spans)

        # Metrics actually emitted and include gen_ai.operation.name=chat & infra.llm.* attrs.
        metric_attrs = [
            dict(dp.attributes or {})
            for rm in metric_reader.get_metrics_data().resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "gen_ai.client.operation.duration"
            for dp in m.data.data_points
        ]
        assert any(
            a.get("gen_ai.operation.name") == "chat"
            and a.get("infra.llm.call_site") == "unit.summary"
            for a in metric_attrs
        )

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
