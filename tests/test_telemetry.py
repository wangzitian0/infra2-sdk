"""Black-box tests for `infra2_sdk.telemetry`: OTLP export, log context, SIGTERM, redaction."""

from __future__ import annotations

import io
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Link, SpanKind, Status, StatusCode
from pydantic import ValidationError

from infra2_sdk.config import EnvironmentField, EnvironmentManifest
from infra2_sdk.http import create_http_client
from infra2_sdk.llm import LlmSettings
from infra2_sdk.storage import Postgres, Redis
from infra2_sdk.telemetry import (
    Telemetry,
    bind_log_context,
    current_request_id,
    redact,
    track_event,
)

SECRET = "worker-secret-alpha-991"


def _attributes(item: Any) -> dict[str, str]:
    return {a.key: a.value.string_value for a in item.attributes}


def _formatters() -> list[logging.Formatter]:
    return [
        h.formatter
        for h in logging.getLogger().handlers
        if h.formatter is not None and type(h.formatter).__module__.startswith("infra2_sdk")
    ]


def _json_handlers() -> list[logging.StreamHandler[Any]]:
    return [
        handler
        for handler in logging.getLogger().handlers
        if type(handler) is logging.StreamHandler
        and type(handler.formatter).__module__.startswith("infra2_sdk")
    ]


def test_standard_variables_configure_the_export_of_a_plain_service(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production with no infra2 identity: the standard variables are enough."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SERVICE_VERSION", "v1.2.3")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-tenant=acme")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "team=data%20platform,service.version=old")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "15000")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "parentbased_traceidratio")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "1.0")
    with Telemetry.init("plain-worker") as telemetry:
        assert telemetry.enabled is True
        with trace.get_tracer("t").start_as_current_span("job"):
            logging.getLogger("t").info("hello")
        metrics.get_meter("t").create_counter("jobs").add(1)
        assert collector.bodies == {"traces": [], "metrics": [], "logs": []}
    # The end of the block sent everything.
    span = collector.spans()["job"]
    (record,) = [item for item in collector.logs() if item.body.string_value == "hello"]
    assert record.trace_id == span.trace_id and record.span_id == span.span_id
    assert {"jobs", "process.uptime"} <= collector.metric_names()
    assert {headers["x-tenant"] for headers in collector.headers.values()} == {"acme"}
    resource = collector.resource()
    assert resource["service.name"] == "plain-worker"
    assert resource["service.version"] == "v1.2.3"
    assert resource["deployment.environment.name"] == "production"
    assert resource["team"] == "data platform" and resource["service.instance.id"]
    description = trace.get_tracer_provider().sampler.get_description()
    assert description.startswith("ParentBased") and "TraceIdRatioBased" in description

    # Another block in the same process uses the same pipeline.
    with Telemetry.init("plain-worker") as again:
        assert again.enabled is True
        trace.get_tracer("t").start_span("second").end()
    assert "second" in collector.spans()
    assert len(_json_handlers()) == 1
    kinds = [type(handler).__name__ for handler in logging.getLogger().handlers]
    assert sum("SafeHandler" in kind for kind in kinds) == 1


@pytest.mark.parametrize(
    ("variables", "enabled", "sent"),
    [
        ({}, False, set()),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "URL", "OTEL_SDK_DISABLED": "true"}, False, set()),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "URL", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"},
            False,
            set(),
        ),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "URL", "OTEL_METRICS_EXPORTER": "none"},
            True,
            {"traces", "logs"},
        ),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "URL/v1/traces"}, True, {"traces"}),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "not a url"}, False, set()),
    ],
)
def test_the_variables_select_the_signals(
    collector: Any,
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, str],
    enabled: bool,
    sent: set[str],
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value.replace("URL", collector.url))
    with Telemetry.init("select") as telemetry:
        trace.get_tracer("t").start_span("job").end()
        metrics.get_meter("t").create_counter("jobs").add(1)
        logging.getLogger("t").info("hello")
    assert telemetry.enabled is enabled
    assert {kind for kind, bodies in collector.bodies.items() if bodies} == sent


def test_a_flush_without_a_collector_stops_at_its_timeout(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenTelemetry tries a batch again for seconds; a stop must not wait for that."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    telemetry = Telemetry.init("no-collector")
    collector.close()
    for index in range(50):
        logging.getLogger("t").info("line %d", index)
        trace.get_tracer("t").start_span(f"span {index}").end()
    started = time.monotonic()
    assert telemetry.force_flush(timeout_millis=500) is False
    assert time.monotonic() - started < 1.5
    # A flush that still runs is the one that the next call waits for: no second thread.
    for _ in range(4):
        telemetry.force_flush(timeout_millis=100)
    flushers = [t for t in threading.enumerate() if t.name == "infra2-telemetry-flush"]
    assert len(flushers) <= 1


def test_the_exit_of_a_process_with_no_collector_is_short(tmp_path: Path) -> None:
    """OpenTelemetry waits 30 s at exit for a collector that does not answer."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    code = (
        "import logging\n"
        "from opentelemetry import trace\n"
        "from infra2_sdk.telemetry import Telemetry\n"
        "Telemetry.init('exit')\n"
        "for i in range(200):\n"
        "    trace.get_tracer('t').start_span(f'span {i}').end()\n"
        "    logging.getLogger('t').info('line %d', i)\n"
    )
    env = {**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{closed_port}"}
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr[-500:]
    assert time.monotonic() - started < 8


def test_the_exit_sends_the_rest_to_a_slow_collector(collector: Any) -> None:
    """Each answer takes 1.4 s, and a batch waits for the answer to the batch before it.

    The 4 span batches leave at 0, 1.4, 2.8 and 4.2 s, inside the 5 s of the exit. The
    providers stop at the same time: one after another, the metrics and the logs would
    start after 5.6 s and not leave.
    """
    collector.delay = 1.4
    code = (
        "import logging\n"
        "from opentelemetry import trace\n"
        "from infra2_sdk.telemetry import Telemetry\n"
        "Telemetry.init('slow')\n"
        "for i in range(1600):\n"
        "    trace.get_tracer('t').start_span(f'span {i}').end()\n"
        "for i in range(10):\n"
        "    logging.getLogger('t').info('line %d', i)\n"
    )
    env = {**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": collector.url}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr[-500:]
    assert sum(collector.span_counts().values()) == 1600
    assert sum(r.body.string_value.startswith("line ") for r in collector.logs()) == 10
    assert "process.uptime" in collector.metric_names()


def test_a_second_flush_waits_for_the_first_and_sends_what_came_after(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    telemetry = Telemetry.init("join", log_level=None)
    collector.delay = 0.5
    tracer = trace.get_tracer("t")
    tracer.start_span("early").end()
    first: list[bool] = []
    flushing = threading.Thread(target=lambda: first.append(telemetry.force_flush(4000)))
    flushing.start()
    time.sleep(0.2)
    tracer.start_span("late").end()
    assert telemetry.force_flush(timeout_millis=4000) is True
    assert {"early", "late"} <= set(collector.span_counts())
    flushing.join()
    assert first == [True]


def test_the_rebuilt_span_keeps_its_fields_and_dropped_counts(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "4")
    monkeypatch.setenv("OTEL_SPAN_EVENT_COUNT_LIMIT", "2")
    monkeypatch.setenv("OTEL_SPAN_LINK_COUNT_LIMIT", "1")
    monkeypatch.setenv("CUSTOM_TOKEN", SECRET)
    with Telemetry.init("fields", log_level=None):
        tracer = trace.get_tracer("scope-x")
        other = tracer.start_span("other")
        other.end()
        links = [Link(other.get_span_context(), {"note": f"pw {SECRET}"}) for _ in range(3)]
        with tracer.start_as_current_span(
            f"query {SECRET}", kind=SpanKind.CLIENT, links=links
        ) as span:
            span.set_attributes({f"a{index}": index for index in range(10)})
            for _ in range(5):
                span.add_event(f"retry {SECRET}")
    assert not any(SECRET.encode() in body for body in collector.bodies["traces"])
    query = collector.spans()["query [REDACTED]"]
    assert query.kind == 3  # SPAN_KIND_CLIENT
    assert collector.span_scopes()["query [REDACTED]"] == "scope-x"
    assert (query.dropped_attributes_count, len(query.attributes)) == (6, 4)
    assert (query.dropped_events_count, [e.name for e in query.events]) == (
        3,
        ["retry [REDACTED]"] * 2,
    )
    assert (query.dropped_links_count, len(query.links)) == (2, 1)
    assert _attributes(query.links[0]) == {"note": "pw [REDACTED]"}


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        (None, "local_dev"),
        ("prod", "production"),
        ("Production", "production"),
        ("dev", "local_dev"),
    ],
)
def test_the_environment_name_is_canonical(
    raw: str | None, name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    if raw is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", raw)
    Telemetry.init("env-name")
    capsys.readouterr()
    logging.getLogger("t").warning("which environment")
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line["deployment.environment.name"] == name


def test_wrong_variables_do_not_stop_the_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "staging")
    with Telemetry.init("no-endpoint") as telemetry:
        assert telemetry.enabled is False
    line = json.loads(capsys.readouterr().out.splitlines()[0])
    assert (line["level"], line["message"]) == (
        "WARNING",
        "OpenTelemetry export is off for no-endpoint",
    )

    class _Broken:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            raise ValueError(f"bad setting {SECRET}")

    monkeypatch.setenv("CUSTOM_TOKEN", SECRET)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", _Broken
    )
    assert Telemetry.init("broken").enabled is False
    output = capsys.readouterr().out
    assert "OpenTelemetry did not start: ValueError: bad setting [REDACTED]" in output

    with pytest.raises(ValueError, match="blank"):
        Telemetry.init("   ")


def test_a_provider_of_the_application_stays(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    trace.set_tracer_provider(provider)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    with Telemetry.init("own-provider") as telemetry:
        trace.get_tracer("t").start_span("mine").end()
        Redis(url="redis://127.0.0.1:1/0", connect_timeout=0.2).probe()
    assert telemetry.enabled is True and trace.get_tracer_provider() is provider
    assert [span.name for span in spans.get_finished_spans()] == ["mine", "redis.probe"]
    assert collector.bodies["traces"] == [] and collector.bodies["metrics"]


def test_spans_and_logs_leave_without_secrets(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    field = EnvironmentField(field="key", env="CUSTOM_WORKER_KEY", sensitive=True, empty_ok=True)
    monkeypatch.setenv("CUSTOM_WORKER_KEY", SECRET)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    manifest = EnvironmentManifest(source="worker", fields=(field,))
    tracer = trace.get_tracer("t")
    with (
        Telemetry.init("redacting", manifest=manifest),
        tracer.start_as_current_span("parent"),
        tracer.start_as_current_span("query") as span,
    ):
        span.set_attributes({"sql": f"pw {SECRET}", "api_key": "short", "rows": 3})
        span.add_event("retry", {"detail": f"pw {SECRET}"})
        span.set_status(Status(StatusCode.ERROR, f"failed {SECRET}"))
        logging.getLogger("t").error("pw %s", SECRET, extra={"token": "abc", "detail": SECRET})
    assert not any(
        SECRET.encode() in body for bodies in collector.bodies.values() for body in bodies
    )
    spans = collector.spans()
    query = spans["query"]
    assert _attributes(query) | {"rows": ""} == {
        "sql": "pw [REDACTED]",
        "api_key": "[REDACTED]",
        "rows": "",
    }
    assert [a.value.int_value for a in query.attributes if a.key == "rows"] == [3]
    assert [(e.name, _attributes(e)) for e in query.events] == [
        ("retry", {"detail": "pw [REDACTED]"})
    ]
    assert query.status.message == "failed [REDACTED]" and query.status.code == 2
    assert query.parent_span_id == spans["parent"].span_id
    assert 0 < query.start_time_unix_nano <= query.end_time_unix_nano
    (record,) = [item for item in collector.logs() if item.body.string_value.startswith("pw ")]
    assert record.body.string_value == "pw [REDACTED]"
    assert _attributes(record)["token"] == _attributes(record)["detail"] == "[REDACTED]"


def test_json_logs_hold_the_identity_and_the_bound_context(
    collector: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "named-by-the-platform")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=pr-12")
    file_handler = logging.FileHandler(tmp_path / "app.log")
    console = logging.StreamHandler(sys.stderr)
    root = logging.getLogger()
    root.handlers.clear()  # The capture handler of pytest raises on a wrong log call.
    root.addHandler(file_handler)
    root.addHandler(console)
    Telemetry.init("fallback")
    # A console handler would write each line twice. A file handler is another output.
    assert file_handler in root.handlers and console not in root.handlers
    # A file handler with the JSON format of the SDK stays too.
    sdk_format = _formatters()[0]
    json_file = logging.FileHandler(tmp_path / "app.jsonl")
    json_file.setFormatter(sdk_format)
    root.addHandler(json_file)
    Telemetry.init("fallback")
    assert json_file in root.handlers and file_handler in root.handlers
    assert len(_json_handlers()) == 1
    # The handler of the first call goes, also when stdout is another stream now.
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", io.StringIO())
        Telemetry.init("fallback")
        assert len(_json_handlers()) == 1
    Telemetry.init("fallback")
    assert len(_json_handlers()) == 1
    file_handler.close()
    json_file.close()
    root.removeHandler(json_file)

    fake_structlog = ModuleType("structlog.contextvars")
    fake_structlog.get_contextvars = lambda: {  # type: ignore[attr-defined]
        "structlog_key": "sl-val",
        "token": "sl-secret-should-redact",
        "request_id": "stale-sl-rid",
    }
    monkeypatch.setitem(sys.modules, "structlog.contextvars", fake_structlog)
    point = namedtuple("point", ["x", "y"])

    class _BrokenStr:
        def __str__(self) -> str:
            raise RuntimeError("boom-str")

    logger = logging.getLogger("worker.blackbox")
    context = {"job_id": "ambient-job", "api_key": "raw", "request_id": "req-bound-77"}
    with bind_log_context(**context):
        assert current_request_id() == "req-bound-77"
        logger.info(
            '{"email":"alice@example.com"} postgres://u:supersecret@/db?host=/var/run/postgresql',
            extra={
                "job_id": "per-call-job",
                "pt": point(1, float("nan")),
                "bad_dict": {1: "int-key-safe"},
                "DATABASE_URL": "postgresql://u:pw@host/db",
            },
        )
    # A wrong log call does not fail its caller, also with the OTLP handler.
    logger.info("bad placeholders %s %s", "only-one")
    with bind_log_context(broken_obj=_BrokenStr()):
        logger.info("a broken context object")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    record = next(line for line in lines if line["message"].startswith('{"email"'))
    assert record["service.name"] == "named-by-the-platform"
    assert record["deployment.environment.name"] == "pr-12"
    assert record["structlog_key"] == "sl-val" and record["request_id"] == "req-bound-77"
    assert record["job_id"] == "per-call-job" and record["pt"] == [1, "nan"]
    assert record["bad_dict"] == {"1": "int-key-safe"}
    for key in ("token", "api_key", "DATABASE_URL"):
        assert record[key] == "[REDACTED]"
    assert '{"email":"[EMAIL]"}' in record["message"] and "supersecret" not in record["message"]
    assert any("format error" in line["message"] for line in lines)
    assert any(line["message"] == "a broken context object" for line in lines)

    # An unsafe request ID does not reach the headers of a request.
    with (
        bind_log_context(request_id="bad\r\ninjection"),
        create_http_client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, request=req))
        ) as client,
    ):
        sent = client.get("https://example.test/ok").request.headers["x-request-id"]
        assert sent == current_request_id() != "bad\r\ninjection"
    assert current_request_id() == "stale-sl-rid"
    monkeypatch.delitem(sys.modules, "structlog.contextvars")
    assert current_request_id() is None


def test_redact_uses_the_variables_and_the_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20otlp-hdr-secret-88,X-Tenant=acme"
    )
    monkeypatch.setenv("CUSTOM_TOKEN", SECRET)
    Telemetry.init("redact", log_level=None)
    scrubbed = redact(
        f'leak otlp-hdr-secret-88 acme bearer tok-11 ops_12345678 client_secret="s1" {SECRET} x9',
        extra_secrets=("x9",),
    )
    for secret in ("otlp-hdr-secret-88", "tok-11", "ops_12345678", "s1", SECRET, "x9"):
        assert secret not in scrubbed
    assert "acme" in scrubbed


def test_adversarial_redaction_corpus_and_pydantic_error_hiding() -> None:
    json_blob = (
        '{"password": "MyS3cret(Pass) with, spaces", '
        '"Authorization": "CustomTok99", '
        '"private_key": "pk_live_12345"}'
    )
    corpus = (
        ("[postgresql://admin:MyUltraSecretPw@postgres:5432]", "MyUltraSecretPw"),
        ("redis://:SuperSecretPass99@127.0.0.1:6379, retrying", "SuperSecretPass99"),
        (json_blob, "MyS3cret(Pass)"),
        (json_blob, "CustomTok99"),
        (json_blob, "pk_live_12345"),
    )
    for raw, secret in corpus:
        assert secret not in redact(raw), f"secret leaked for {raw!r}"

    with pytest.raises(ValidationError) as pg_err:
        Postgres(url="mysql://u:MyPgSecret99@localhost/db")
    assert "MyPgSecret99" not in str(pg_err.value)

    with pytest.raises(ValidationError) as rds_err:
        Redis(url="http://:MyRedisSecret99@localhost")
    assert "MyRedisSecret99" not in str(rds_err.value)

    with pytest.raises(ValidationError) as llm_err:
        LlmSettings(provider="unknown", api_key="sk-MyLlmSecret99")
    assert "sk-MyLlmSecret99" not in str(llm_err.value)


def test_sigterm_calls_the_hook_once_and_restores_the_handler() -> None:
    calls: list[str] = []
    previous = signal.getsignal(signal.SIGTERM)
    with Telemetry.init("batch", on_sigterm=lambda: calls.append("stop"), log_level=None):
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        with pytest.raises(SystemExit) as stopped:
            handler(signal.SIGTERM, None)
        assert stopped.value.code == 128 + signal.SIGTERM
        handler(signal.SIGTERM, None)
    assert calls == ["stop"] and signal.getsignal(signal.SIGTERM) == previous


def test_sigterm_sends_the_telemetry_of_a_worker_process(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    code = (
        "import time\n"
        "from opentelemetry import trace\n"
        "from infra2_sdk.telemetry import Telemetry\n"
        "with Telemetry.init('worker', on_sigterm=lambda: print('hook', flush=True)):\n"
        "    trace.get_tracer('t').start_span('before-stop').end()\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(30)\n"
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert worker.stdout is not None
    while worker.stdout.readline().strip() != "ready":
        assert worker.poll() is None
    assert collector.bodies["traces"] == []
    worker.send_signal(signal.SIGTERM)
    output, errors = worker.communicate(timeout=20)
    assert worker.returncode == 128 + signal.SIGTERM, errors
    assert "hook" in output and "before-stop" in collector.spans()


def test_track_event_sends_sanitized_payload_and_respects_config_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    done = threading.Event()
    status_code = 200

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            received.append((self.path, hdrs, json.loads(raw)))
            # Before the answer: a caller that has its answer then clears a flag that is set.
            done.set()
            self.send_response(status_code)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/api"
    try:
        # Config gate: missing client id or api url is a clean no-op.
        monkeypatch.delenv("OPENPANEL_CLIENT_ID", raising=False)
        monkeypatch.delenv("OPENPANEL_API_URL", raising=False)
        monkeypatch.delenv("OPENPANEL_ENVIRONMENT", raising=False)
        assert track_event("login_succeeded", {"role": "admin"}, background=False) is False
        assert received == []

        # Malformed/unsafe URLs and invalid timeouts are rejected without raising.
        for bad_url in (
            "ftp://openpanel.invalid",
            "http://[::1",
            "https://openpanel.zitian.party#frag",
            "https://user:secret@openpanel.zitian.party",
        ):
            assert (
                track_event(
                    "login_succeeded",
                    client_id="cid-1",
                    api_url=bad_url,
                    background=False,
                )
                is False
            )
        for bad_timeout in (0, -1.0):
            assert (
                track_event(
                    "login_succeeded",
                    client_id="cid-1",
                    api_url=base_url,
                    timeout_seconds=bad_timeout,
                    background=False,
                )
                is False
            )
        assert received == []

        # Configured via env vars, PII (both key-based and value-based) & secrets stripped/redacted.
        monkeypatch.setenv("CUSTOM_TOKEN", SECRET)
        Telemetry.init("openpanel-test", log_level=None)
        monkeypatch.setenv("OPENPANEL_CLIENT_ID", "cid-staging")
        monkeypatch.setenv("OPENPANEL_API_URL", base_url)
        monkeypatch.setenv("OPENPANEL_ENVIRONMENT", "staging")
        ok = track_event(
            "login_succeeded",
            {
                "principal_kind": "admin",
                "count": 2,
                "valid": True,
                "email": "user@example.com",
                "password": "pw",
                "passwd": "pw2",
                "token": "tok",
                "amount": 100.5,
                "account_number": "12345678",
                "contact": " alice@example.com ",
                "reference": "1234-5678-9012",
                "note": f"ok {SECRET}",
                "bad_float": float("nan"),
                "nested": {"a": 1},
                "ignored": None,
            },
            background=False,
        )
        assert ok is True
        assert len(received) == 1
        path, hdrs, body = received[0]
        assert path == "/api/track"
        assert hdrs["openpanel-client-id"] == "cid-staging"
        assert body["type"] == "track"
        assert body["payload"]["name"] == "login_succeeded"
        assert "profileId" not in body["payload"]
        assert body["payload"]["properties"] == {
            "source": "backend",
            "deployment_environment": "staging",
            "principal_kind": "admin",
            "count": 2,
            "valid": True,
            "note": "ok [REDACTED]",
        }

        # ENVIRONMENT fallback canonicalizes "prod" -> "production"; empty env omits the field.
        monkeypatch.delenv("OPENPANEL_ENVIRONMENT", raising=False)
        monkeypatch.setenv("ENVIRONMENT", "prod")
        assert track_event("env_fallback", background=False) is True
        assert received[-1][2]["payload"]["properties"] == {
            "source": "backend",
            "deployment_environment": "production",
        }
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        assert track_event("env_empty", background=False) is True
        assert received[-1][2]["payload"]["properties"] == {"source": "backend"}

        # profile_id included only when non-empty; background=True delivers asynchronously.
        done.clear()
        assert (
            track_event(
                "entity_viewed",
                {"ticker": "MU"},
                profile_id="user-42",
                background=True,
            )
            is True
        )
        assert done.wait(timeout=5.0)
        assert received[-1][2]["payload"]["profileId"] == "user-42"

        # Server 500 returns False synchronously without raising.
        status_code = 500
        assert track_event("failing_event", background=False) is False
    finally:
        server.shutdown()
        server.server_close()

    # Unreachable endpoint returns False without raising.
    assert (
        track_event(
            "unreachable_event",
            client_id="cid-1",
            api_url=base_url,
            timeout_seconds=0.5,
            background=False,
        )
        is False
    )


def test_openpanel_script_snippet_uses_set_global_properties_and_sanitizes(monkeypatch) -> None:
    from infra2_sdk.telemetry import Telemetry, openpanel_script_snippet

    monkeypatch.delenv("OPENPANEL_CLIENT_ID", raising=False)
    monkeypatch.delenv("OPENPANEL_API_URL", raising=False)
    monkeypatch.delenv("OPENPANEL_SCRIPT_URL", raising=False)
    monkeypatch.delenv("OPENPANEL_ENVIRONMENT", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    assert openpanel_script_snippet() == ""

    for bad_url in (
        "ftp://openpanel.invalid",
        "https://openpanel.zitian.party#frag",
        "https://user:secret@openpanel.zitian.party",
    ):
        assert openpanel_script_snippet(client_id="cid-1", api_url=bad_url) == ""
        assert (
            openpanel_script_snippet(
                client_id="cid-1",
                api_url="https://openpanel.zitian.party/api",
                script_url=bad_url,
            )
            == ""
        )

    monkeypatch.setenv("CUSTOM_SNIPPET_SECRET", "s3cr3t-snip")
    Telemetry.init("openpanel-snippet-test", log_level=None)
    snippet = openpanel_script_snippet(
        client_id="cid-staging",
        api_url="https://openpanel.zitian.party/api",
        environment="staging",
        service="platform-todo-v4-15",
        global_properties={
            "email": "user@example.com",
            "note": "</script>s3cr3t-snip",
            "region": "sg",
        },
    )
    assert "window.op('init'," in snippet
    assert "window.op('setGlobalProperties'," in snippet
    assert "push([].slice.call(arguments))" in snippet
    assert "push(arguments)" not in snippet
    assert '"globalProperties"' not in snippet
    assert "https://openpanel.zitian.party/api/op1.js" in snippet
    assert '"service": "platform-todo-v4-15"' in snippet
    assert '"deployment_environment": "staging"' in snippet
    assert '"source": "frontend"' in snippet
    assert '"region": "sg"' in snippet
    assert "user@example.com" not in snippet
    assert "s3cr3t-snip" not in snippet
    assert "</script>" in snippet  # only our real closing script tag; injected value is escaped
    assert "\\u003c/script>" in snippet


def test_browser_otel_script_snippet_validates_and_builds_otlp_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from infra2_sdk.telemetry import browser_otel_script_snippet

    monkeypatch.delenv("NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT", raising=False)
    monkeypatch.delenv("NEXT_PUBLIC_GIT_SHA", raising=False)
    assert browser_otel_script_snippet() == ""

    for bad_url in (
        "ftp://otel.invalid",
        "https://otel.zitian.party#frag",
        "https://user:secret@otel.zitian.party",
    ):
        assert browser_otel_script_snippet(endpoint=bad_url) == ""

    snippet = browser_otel_script_snippet(
        endpoint="https://otel.zitian.party",
        service="todo-v4-15-app",
        environment="staging",
        git_sha="deadbeef</script>",
    )
    assert "https://otel.zitian.party/v1/traces" in snippet
    assert '"service.name"' in snippet and '"todo-v4-15-app"' in snippet
    assert '"deployment.environment.name"' in snippet and '"staging"' in snippet
    assert '"git.commit.sha"' in snippet
    assert "browser.page_load" in snippet
    assert "</script>" in snippet
    assert "\\u003c/script>" in snippet

    # Preserve already-suffixed /v1/traces path without doubling it.
    with_path = browser_otel_script_snippet(endpoint="https://otel.zitian.party/v1/traces")
    assert "https://otel.zitian.party/v1/traces" in with_path
    assert "/v1/traces/v1/traces" not in with_path


def test_telemetry_static_log_context_set_get_and_clear(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    Telemetry.clear_log_context()
    assert Telemetry.get_log_context() == {}

    Telemetry.init("static-ctx", log_level=logging.INFO)
    capsys.readouterr()

    set_out = Telemetry.set_log_context(
        job="nightly",
        ignored=None,
        request_id="bad\r\ninjection",
    )
    assert set_out["job"] == "nightly" and "ignored" not in set_out
    assert set_out["request_id"] != "bad\r\ninjection"
    set_out["mutated"] = True
    assert "mutated" not in Telemetry.get_log_context()

    ctx = Telemetry.get_log_context()
    assert ctx["job"] == "nightly"
    assert current_request_id() == ctx["request_id"]

    with bind_log_context(step="inner"):
        inner_ctx = Telemetry.get_log_context()
        assert inner_ctx["job"] == "nightly" and inner_ctx["step"] == "inner"
        logging.getLogger("t").info("with static context")

    assert "step" not in Telemetry.get_log_context()
    Telemetry.clear_log_context()
    assert Telemetry.get_log_context() == {}
    assert current_request_id() is None

    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line["job"] == "nightly" and line["step"] == "inner"
