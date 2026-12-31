"""Offline and local LLM-stub regression tests for Canary Todo LLM summary."""

from __future__ import annotations

import io
import json
import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from conftest import (
    SERVICE_KEY,
    FakeTodoPgStore,
    clear_telemetry_env,
    load_todo_module,
    sign_in,
    signed_in,
    wire_fake_redis,
    wire_fake_todo_pg,
)
from demo_data import demo_tasks
from opentelemetry.sdk._logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError, ModelRateLimitError, UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from report import build_prompt
from starlette.testclient import TestClient

from infra2_sdk.llm import LlmStandIn
from infra2_sdk.telemetry import Telemetry, redact

models.ALLOW_MODEL_REQUESTS = False

SAMPLE_TODOS: list[dict[str, Any]] = [
    {
        "id": 1,
        "title": "SECRET_TODO_ALPHA_991 Check Postgres replication lag",
        "completed": False,
        "capability": "postgres",
        "created_at": "2026-11-20T05:00:00Z",
    },
    {
        "id": 2,
        "title": "Verify Redis key TTL probe",
        "completed": True,
        "capability": "redis",
        "created_at": "2026-11-20T05:01:00Z",
        # Done yesterday, whatever day the test runs: the weekly report holds it.
        "completed_at": (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    },
]


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_telemetry_env(monkeypatch)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_SMALL_MODEL", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://todo_app:test_todo_pg_pass_1234@platform-postgres:5432/postgres",
    )
    monkeypatch.setenv("INFRA_SERVICE_ID", SERVICE_KEY)


def _configure_llm(monkeypatch: pytest.MonkeyPatch, api_key: str) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "zai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.z.ai/api/coding/paas/v4")
    monkeypatch.setenv("LLM_SMALL_MODEL", "glm-5.3-flash")
    monkeypatch.setenv("LLM_API_KEY", api_key)


def _load_todo_app() -> Any:
    return load_todo_module("todo_app_llm_summary")


def _sample_summary_json() -> str:
    return json.dumps(
        {
            "headline": "One open Postgres check, one completed Redis check.",
            "open_count": 1,
            "completed_count": 1,
            "focus": "Check Postgres replication lag",
        }
    )


def _seed_store(store: FakeTodoPgStore) -> None:
    store.table_created = True
    owner = store.add_user()
    for row in SAMPLE_TODOS:
        store.next_id += 1
        store.rows.append(
            {
                "id": row["id"],
                "title": row["title"],
                "completed": row["completed"],
                "capability": row["capability"],
                "created_at": datetime(2026, 11, 20, 5, 0, tzinfo=UTC),
                "completed_at": row.get("completed_at"),
                "owner_id": owner,
            }
        )


def _metric_attributes_by_name(reader: InMemoryMetricReader, name: str) -> list[dict[str, Any]]:
    data = reader.get_metrics_data()
    out: list[dict[str, Any]] = []
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    for dp in metric.data.data_points:
                        out.append(dict(dp.attributes))
    return out


class _Ok200Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 0:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def _load_todo_app_with_sdk_formatter() -> tuple[Any, logging.Formatter]:
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    root.handlers = []
    try:
        todo_mod = _load_todo_app()
        stream_handlers = [h for h in root.handlers if isinstance(h, logging.StreamHandler)]
        assert stream_handlers and stream_handlers[0].formatter is not None
        return todo_mod, stream_handlers[0].formatter
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)


@contextmanager
def _capture_otel_and_logs(logger: logging.Logger, sdk_formatter: logging.Formatter):
    """Traces and metrics of the test; logs of the SDK, to a local OTLP receiver."""
    from opentelemetry import _logs as otel_logs
    from opentelemetry import metrics as otel_metrics
    from opentelemetry import trace as otel_trace

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    root = logging.getLogger()
    saved_handlers = list(root.handlers)

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])
    otel_trace.set_tracer_provider(tracer_provider)
    otel_metrics.set_meter_provider(meter_provider)

    variables = {
        "ENVIRONMENT": "staging",
        "OTEL_SERVICE_NAME": "platform-todo",
        "OTEL_RESOURCE_ATTRIBUTES": "service.version=4.16.9",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
    }
    with mock.patch.dict(os.environ, variables):
        telemetry = Telemetry.init("platform-todo", log_level=logging.INFO)
    assert telemetry.enabled is True
    # The providers of the application stay; the SDK adds only the logs.
    assert otel_trace.get_tracer_provider() is tracer_provider
    assert otel_metrics.get_meter_provider() is meter_provider
    log_exporter = InMemoryLogRecordExporter()
    otel_logs.get_logger_provider().add_log_record_processor(SimpleLogRecordProcessor(log_exporter))

    stream_buf = io.StringIO()
    json_handler = logging.StreamHandler(stream_buf)
    json_handler.setLevel(logging.INFO)
    json_handler.setFormatter(sdk_formatter)

    prev_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(json_handler)
    try:
        yield (
            tracer_provider,
            meter_provider,
            span_exporter,
            metric_reader,
            log_exporter,
            stream_buf,
        )
    finally:
        logger.removeHandler(json_handler)
        logger.setLevel(prev_level)
        root.handlers[:] = saved_handlers
        for provider in (tracer_provider, meter_provider, otel_logs.get_logger_provider()):
            provider.shutdown()
        otel_trace._TRACER_PROVIDER_SET_ONCE._done = False
        otel_trace._TRACER_PROVIDER = None
        otel_metrics._internal._METER_PROVIDER_SET_ONCE._done = False
        otel_metrics._internal._METER_PROVIDER = None
        otel_logs._internal._LOGGER_PROVIDER_SET_ONCE._done = False
        otel_logs._internal._LOGGER_PROVIDER = None
        srv.shutdown()
        srv.server_close()


def test_summary_unconfigured_without_api_key_and_status_excludes_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert models.ALLOW_MODEL_REQUESTS is False
    todo_mod = _load_todo_app()
    assert "llm" not in todo_mod.GATING_CHECKS
    assert "llm" not in todo_mod.INFORMATIONAL_CHECKS

    store = wire_fake_todo_pg(monkeypatch)
    _seed_store(store)
    signed_in(todo_mod, store)
    client = TestClient(todo_mod.fastapi_app)
    resp = client.post("/api/todos/summary", json={"limit": 10})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "unconfigured"
    assert body["summary"] is None
    assert body["detail"] == "Missing LLM_API_KEY"
    assert body["decoding_version"] == "todo.summary.v2"


@pytest.mark.parametrize("missing", ["LLM_PROVIDER", "LLM_SMALL_MODEL"])
@pytest.mark.parametrize("stream", [False, True])
def test_summary_names_a_missing_llm_variable(
    monkeypatch: pytest.MonkeyPatch, missing: str, stream: bool
) -> None:
    """A key with no provider or model is a red configuration, not an unhandled error."""
    _configure_llm(monkeypatch, "test-zai-key")
    monkeypatch.delenv(missing)
    todo_mod = _load_todo_app()
    signed_in(todo_mod, wire_fake_todo_pg(monkeypatch))
    client = TestClient(todo_mod.fastapi_app, raise_server_exceptions=False)
    resp = client.post("/api/todos/summary", json={"limit": 5, "stream": stream})
    assert resp.status_code == 503
    assert resp.json()["error"] == "LLM is not configured"
    assert f"{missing} is required" in resp.json()["detail"]


@pytest.mark.parametrize("stream", [False, True])
def test_summary_reports_a_model_that_the_provider_cannot_use_as_configuration(
    monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """OpenRouter needs a vendor prefix: pydantic_ai refuses the name with a UserError."""
    _configure_llm(monkeypatch, "test-openrouter-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_SMALL_MODEL", "no-vendor-prefix")
    todo_mod = _load_todo_app()
    signed_in(todo_mod, wire_fake_todo_pg(monkeypatch))
    client = TestClient(todo_mod.fastapi_app, raise_server_exceptions=False)
    resp = client.post("/api/todos/summary", json={"limit": 5, "stream": stream})
    assert resp.status_code == 503
    assert resp.json()["error"] == "LLM is not configured"
    assert "test-openrouter-key" not in resp.text


def test_summary_uses_one_agent_for_one_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_llm(monkeypatch, "test-zai-key")
    todo_mod = _load_todo_app()

    def agent(**options: Any) -> Any:
        prepared = todo_mod._prepare_todo_summary(
            limit=5, todos_loader=lambda _n: SAMPLE_TODOS, **options
        )
        return prepared[4]

    assert agent() is agent()
    assert agent(structured=False) is not agent()
    monkeypatch.setenv("LLM_SMALL_MODEL", "glm-4.7")
    assert agent().model.model_name == "glm-4.7"


@pytest.mark.parametrize("stream_flag", [False, True])
async def test_summary_otel_spans_metrics_logs_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
    stream_flag: bool,
) -> None:
    _configure_llm(monkeypatch, "test-zai-key")
    todo_mod, sdk_formatter = _load_todo_app_with_sdk_formatter()

    fake_model = TestModel(custom_output_args=json.loads(_sample_summary_json()))

    with _capture_otel_and_logs(todo_mod.LOGGER, sdk_formatter) as (
        tracer_provider,
        meter_provider,
        span_exporter,
        metric_reader,
        log_exporter,
        stream_buf,
    ):
        res = await todo_mod.summarize_recent_todos(
            limit=5,
            stream=stream_flag,
            model_override=fake_model,
            todos_loader=lambda _n: SAMPLE_TODOS,
        )

    assert res.status == "pass"
    assert res.todo_count == 2
    assert res.decoding_version == "todo.summary.v2"
    assert res.summary is not None
    assert res.summary.open_count == 1
    assert res.summary.completed_count == 1
    assert len(res.prompt_sha256 or "") == 64
    assert len(res.request_sha256 or "") == 64

    spans = span_exporter.get_finished_spans()
    span_names = [s.name for s in spans]
    assert f"invoke_agent {todo_mod.TODO_SUMMARY_CALL_SITE}" in span_names
    chat_spans = [s for s in spans if s.name.startswith("chat ")]
    assert len(chat_spans) >= 1

    # Dotted OTel attributes must align across spans, metrics, JSON logs, and OTLP LogRecords.
    chat_attrs = dict(chat_spans[0].attributes or {})
    assert chat_attrs["infra.llm.call_site"] == "todo.summary"
    assert chat_attrs["infra.llm.decoding_version"] == "todo.summary.v2"
    assert chat_attrs["infra.llm.prompt_sha256"] == res.prompt_sha256

    # Privacy/redaction: include_content=False & include_model_request_parameters=False.
    serialized_spans = json.dumps([dict(s.attributes or {}) for s in spans], default=str)
    assert "SECRET_TODO_ALPHA_991" not in serialized_spans
    assert "One open Postgres check" not in serialized_spans
    assert "Write a weekly review of a to-do list" not in serialized_spans
    assert "model_request_parameters" not in serialized_spans
    assert "gen_ai.system_instructions" not in serialized_spans
    assert "final_result" not in chat_attrs
    assert '"content":' not in serialized_spans
    assert '"arguments":' not in serialized_spans
    input_msgs = json.loads(str(chat_attrs.get("gen_ai.input.messages", "[]")))
    assert len(input_msgs) >= 1
    assert all("content" not in part for msg in input_msgs for part in msg.get("parts", []))

    # Metrics match dotted infra.llm.* keys.
    dur_attrs = _metric_attributes_by_name(metric_reader, "gen_ai.client.operation.duration")
    assert len(dur_attrs) >= 1
    assert any(
        a.get("infra.llm.call_site") == "todo.summary"
        and a.get("infra.llm.decoding_version") == "todo.summary.v2"
        for a in dur_attrs
    )

    # Stdout JSON log and OTLP LogRecord match dotted keys.
    json_lines = [json.loads(line) for line in stream_buf.getvalue().splitlines() if line.strip()]
    summary_logs = [entry for entry in json_lines if "todo summary ok" in entry["message"]]
    assert len(summary_logs) == 1
    log_entry = summary_logs[0]

    emitted_logs = log_exporter.get_finished_logs()
    otlp_summary = [
        item.log_record
        for item in emitted_logs
        if "todo summary ok" in str(getattr(item.log_record, "body", ""))
    ]
    assert len(otlp_summary) == 1
    otlp_attrs = dict(otlp_summary[0].attributes or {})

    for key in (
        "infra.llm.call_site",
        "infra.llm.decoding_version",
        "infra.llm.prompt_sha256",
    ):
        assert log_entry[key] == chat_attrs[key]
        assert otlp_attrs[key] == chat_attrs[key]


def test_fastapi_summary_returns_429_on_usage_limit_and_502_scrubs_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_llm(monkeypatch, "sk-env-secret-should-not-leak")
    todo_mod = _load_todo_app()
    store = wire_fake_todo_pg(monkeypatch)
    _seed_store(store)
    signed_in(todo_mod, store)
    client = TestClient(todo_mod.fastapi_app)

    async def _raise_limit(**_kwargs: Any) -> Any:
        raise UsageLimitExceeded("output_tokens_limit=10 exceeded")

    monkeypatch.setattr(todo_mod, "summarize_recent_todos", _raise_limit)
    resp_429 = client.post("/api/todos/summary", json={"limit": 5})
    assert resp_429.status_code == 429
    assert resp_429.json()["detail"] == "UsageLimitExceeded"

    # Restore and test HTTP 502 error scrubbing + InstrumentedModel span exception scrubbing.
    todo_mod = _load_todo_app()
    client = TestClient(todo_mod.fastapi_app)
    store = wire_fake_todo_pg(monkeypatch)
    _seed_store(store)
    signed_in(todo_mod, store)

    leaked_token = "sk-live-secret-99999"
    leaked_param = "zai-secret-88888"

    failure = {"status_code": 401, "retry_after": None}

    def _fail_upstream(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        body = {"error": f"bad auth Bearer {leaked_token} api_key={leaked_param}"}
        raise ModelHTTPError.for_category(
            ModelRateLimitError if failure["status_code"] == 429 else None,
            model_name="glm",
            body=body,
            **failure,
        )

    from opentelemetry import trace as otel_trace

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    otel_trace._TRACER_PROVIDER_SET_ONCE._done = False
    otel_trace._TRACER_PROVIDER = None
    otel_trace.set_tracer_provider(tracer_provider)

    orig_summarize = todo_mod.summarize_recent_todos

    async def _call_with_failing_model(**kwargs: Any) -> Any:
        return await orig_summarize(
            **{
                **kwargs,
                "model_override": FunctionModel(_fail_upstream),
                "max_attempts": 1,
            }
        )

    try:
        monkeypatch.setattr(todo_mod, "summarize_recent_todos", _call_with_failing_model)
        resp_502 = client.post("/api/todos/summary", json={"limit": 5})
        assert resp_502.status_code == 502
        body_text = resp_502.text
        assert resp_502.json()["detail"].startswith("ModelHTTPError (http=401")
        assert leaked_token not in body_text
        assert leaked_param not in body_text

        # A transient error of the provider: 503, with the wait that the provider asks for.
        failure |= {"status_code": 429, "retry_after": 2.5}
        resp_503 = client.post("/api/todos/summary", json={"limit": 5})
        assert (resp_503.status_code, resp_503.headers["Retry-After"]) == (503, "3")
        assert leaked_token not in resp_503.text

        scrubbed = redact(ValueError(f"Bearer {leaked_token} api_key={leaked_param}"))
        assert leaked_token not in str(scrubbed)
        assert leaked_param not in str(scrubbed)

        finished = span_exporter.get_finished_spans()
        assert len(finished) >= 1
        events_dump = json.dumps(
            [
                {"name": ev.name, "attrs": dict(ev.attributes or {})}
                for s in finished
                for ev in s.events
            ],
            default=str,
        )
        assert leaked_token not in events_dump
        assert leaked_param not in events_dump
    finally:
        tracer_provider.shutdown()
        otel_trace._TRACER_PROVIDER_SET_ONCE._done = False
        otel_trace._TRACER_PROVIDER = None


@contextmanager
def _zai_llm_stub() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """In-process Z.AI-compatible HTTP stub enforcing wire contract for non-stream & stream."""
    requests_seen: list[dict[str, Any]] = []
    summary_args = _sample_summary_json()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            requests_seen.append(req)
            if req.get("max_tokens") != 512 or "max_completion_tokens" in req:
                err = json.dumps({"error": "invalid Z.AI max_tokens"}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            tools = req.get("tools") or []
            tool_name = tools[0]["function"]["name"] if tools else "final_result"
            model_name = req.get("model") or "glm-5.3-flash"
            if req.get("stream"):
                chunk1 = {
                    "id": "stub-stream-1",
                    "created": 1795164698,
                    "object": "chat.completion.chunk",
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "id": "call_stub_1",
                                        "index": 0,
                                        "type": "function",
                                        "function": {"name": tool_name, "arguments": summary_args},
                                    }
                                ]
                            },
                        }
                    ],
                }
                chunk2 = {
                    "id": "stub-stream-1",
                    "created": 1795164698,
                    "object": "chat.completion.chunk",
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "delta": {"role": "assistant", "content": ""},
                        }
                    ],
                    "usage": {"prompt_tokens": 24, "completion_tokens": 12, "total_tokens": 36},
                }
                sse = (
                    f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2)}\n\ndata: [DONE]\n\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
                return
            body = json.dumps(
                {
                    "id": "stub-chat-1",
                    "object": "chat.completion",
                    "created": 1795164698,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_stub_1",
                                        "index": 0,
                                        "type": "function",
                                        "function": {"name": tool_name, "arguments": summary_args},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 24, "completion_tokens": 12, "total_tokens": 36},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}/v4", requests_seen
    finally:
        srv.shutdown()
        srv.server_close()


async def test_todo_summary_zai_stub_non_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_llm(monkeypatch, "test-zai-stub-key")
    todo_mod = _load_todo_app()

    with _zai_llm_stub() as (base_url, seen):
        monkeypatch.setenv("LLM_BASE_URL", base_url)
        with models.override_allow_model_requests(True):
            res = await todo_mod.summarize_recent_todos(
                limit=5,
                stream=False,
                todos_loader=lambda _n: SAMPLE_TODOS,
                max_attempts=1,
            )

    assert len(seen) == 1
    assert seen[0]["model"] == "glm-5.3-flash"
    assert seen[0]["max_tokens"] == 512
    assert res.status == "pass"
    assert res.model == "glm-5.3-flash"
    assert res.todo_count == 2
    assert res.input_tokens > 0
    assert res.output_tokens > 0
    assert res.summary is not None
    assert res.summary.headline.strip()
    assert res.summary.focus.strip()
    assert res.summary.open_count >= 0
    assert res.summary.completed_count >= 0


async def test_todo_summary_zai_stub_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_llm(monkeypatch, "test-zai-stub-key")
    todo_mod = _load_todo_app()

    with _zai_llm_stub() as (base_url, seen):
        monkeypatch.setenv("LLM_BASE_URL", base_url)
        with models.override_allow_model_requests(True):
            res = await todo_mod.summarize_recent_todos(
                limit=5,
                stream=True,
                todos_loader=lambda _n: SAMPLE_TODOS,
                max_attempts=1,
            )

    assert len(seen) == 1
    assert seen[0]["stream"] is True
    assert seen[0]["max_tokens"] == 512
    assert res.status == "pass"
    assert res.model == "glm-5.3-flash"
    assert res.todo_count == 2
    assert res.input_tokens > 0
    assert res.output_tokens > 0
    assert res.summary is not None
    assert res.summary.headline.strip()
    assert res.summary.focus.strip()


def _demo_rows(today: date) -> list[dict[str, Any]]:
    return [row | {"id": at} for at, row in enumerate(demo_tasks(today), start=1)]


def test_the_weekly_report_names_last_week_overdue_and_next_week() -> None:
    prompt, count = build_prompt(_demo_rows(date(2026, 12, 29)), as_of=date(2026, 12, 29), limit=50)
    done, late, soon = prompt.split("Overdue:")[0], prompt.split("Overdue:")[1], prompt
    assert "Fit the new windows (6 days ago)" in done and "Measure every room" not in prompt
    assert "Choose the lamps (4 days late)" in late
    assert "Paint the walls (in 5 days)" in soon and "Install the cabinets" not in prompt
    assert count == prompt.count("\n- ") - prompt.count("- (none)")
    assert build_prompt(_demo_rows(date(2026, 12, 29)), as_of=date(2026, 12, 29), limit=3)[1] == 3
    # The same list, weeks later, is the same prompt.
    later = date(2027, 3, 1)
    assert build_prompt(_demo_rows(later), as_of=later, limit=50) == (prompt, count)


async def test_a_recorded_weekly_report_replays_on_a_later_day(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Record the model once; the same list, weeks later, is the same prompt and replays."""
    _configure_llm(monkeypatch, "test-zai-stub-key")
    todo_mod = _load_todo_app()

    async def report(today: date, base_url: str) -> Any:
        monkeypatch.setenv("LLM_BASE_URL", base_url)
        with models.override_allow_model_requests(True):
            return await todo_mod.summarize_recent_todos(
                limit=50, as_of=today, todos_loader=lambda _n: _demo_rows(today)
            )

    with _zai_llm_stub() as (upstream, seen):
        with LlmStandIn(tmp_path, upstream_url=upstream) as recording:
            first = await report(date(2026, 12, 29), recording.base_url)
        with LlmStandIn(tmp_path) as replaying:
            later = await report(date(2027, 3, 1), replaying.base_url)
            assert (replaying.served, replaying.missed) == (1, 0)
    assert len(seen) == 1, "the replay asked the model"
    assert first.status == later.status == "pass", (first, later)
    assert first.summary == later.summary and first.prompt_sha256 == later.prompt_sha256
    assert first.todo_count == later.todo_count > 10


def test_a_long_section_does_not_read_as_an_empty_week() -> None:
    today = date(2026, 3, 10)
    done = [
        {"title": f"done {n:02d}", "completed": True, "completed_at": "2026-03-09T08:00:00Z"}
        for n in range(25)
    ]
    late = [{"title": "pay the plumber", "due_at": "2026-03-01T08:00:00Z"}]
    soon = [{"title": f"soon {n}", "due_at": "2026-03-12T08:00:00Z"} for n in range(3)]

    prompt, count = build_prompt(done + late + soon, as_of=today, limit=5)

    assert count == 5
    assert "- pay the plumber (9 days late)" in prompt and "- soon 0 (in 2 days)" in prompt
    assert "- and 23 more" in prompt and "- and 1 more" in prompt
    assert prompt.count("- (none)") == 1  # only the tasks with no date: there are none

    one, _ = build_prompt(done + late, as_of=today, limit=1)
    assert "Overdue:\n- and 1 more" in one


@pytest.mark.parametrize("stream", [False, True])
def test_a_weekly_report_reads_only_the_todos_of_the_caller(
    monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    _configure_llm(monkeypatch, "test-zai-stub-key")
    monkeypatch.setenv("REDIS_URL", "redis://platform-redis:6379/0")  # the sign-in sessions
    todo_mod = _load_todo_app()
    wire_fake_todo_pg(monkeypatch)
    wire_fake_redis(monkeypatch, todo_mod)
    ada = TestClient(todo_mod.fastapi_app, base_url="https://testserver")
    bob = TestClient(todo_mod.fastapi_app, base_url="https://testserver")
    sign_in(ada)
    sign_in(bob, email="bob@example.com", name="Bob")
    due = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    for client, title in ((ada, "ada waters the plants"), (bob, "bob paints the fence")):
        made = client.post("/api/todos", json={"title": title, "due_at": due})
        assert made.status_code == 201, made.text

    with _zai_llm_stub() as (base_url, seen):

        async def streamed(_agent: Any, prompt: str, **_k: Any) -> Any:
            seen.append({"prompt": prompt})  # what a streamed report gives the model
            yield "Last week"

        monkeypatch.setattr(todo_mod, "stream_text", streamed)
        monkeypatch.setenv("LLM_BASE_URL", base_url)
        with models.override_allow_model_requests(True):
            answer = bob.post("/api/todos/summary", json={"stream": stream})

    assert answer.status_code == 200, answer.text
    sent = json.dumps(seen)  # everything that reached the model
    assert "bob paints the fence" in sent and "ada waters the plants" not in sent
