"""Black-box tests for `infra2_sdk.telemetry`: OTLP export, log context, SIGTERM, redaction."""

from __future__ import annotations

import io
import json
import logging
import math
import os
import signal
import socket
import string
import subprocess
import sys
import threading
import time
from collections import Counter, namedtuple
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

from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.delivery import Step, run_checks
from infra2_sdk.http import create_http_client
from infra2_sdk.llm import LlmSettings
from infra2_sdk.storage import Postgres, Redis
from infra2_sdk.telemetry import (
    Telemetry,
    bind_log_context,
    current_request_id,
    redact,
)

SECRET = "worker-secret-alpha-991"
# 62 different characters, each kind in the first 20: any prefix of them has upper, lower and digit.
_SYMBOLS = "aA1bB2cC3dD4eE5fF6gG7hH8iI9jJ0kKlLmMnNoOpPqQrRsStTuUvVwWxXyYzZ"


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
    query = collector.spans()["query [REDACTED:CUSTOM_TOKEN]"]
    assert query.kind == 3  # SPAN_KIND_CLIENT
    assert collector.span_scopes()["query [REDACTED:CUSTOM_TOKEN]"] == "scope-x"
    assert (query.dropped_attributes_count, len(query.attributes)) == (6, 4)
    assert (query.dropped_events_count, [e.name for e in query.events]) == (
        3,
        ["retry [REDACTED:CUSTOM_TOKEN]"] * 2,
    )
    assert (query.dropped_links_count, len(query.links)) == (2, 1)
    assert _attributes(query.links[0]) == {"note": "pw [REDACTED:CUSTOM_TOKEN]"}


@pytest.mark.parametrize(
    ("environment", "warned"),
    [
        ("production", True),
        ("staging", True),
        ("preview", True),
        ("preview/branch-feat-x", True),
        ("canary", True),
        ("local_dev", False),
        ("test", False),
        ("github_ci", False),
        ("not-a-tier", False),
    ],
)
def test_an_export_that_is_off_is_a_warning_in_a_deployed_tier_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    environment: str,
    warned: bool,
) -> None:
    for key in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_RESOURCE_ATTRIBUTES"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    Telemetry.init("no-endpoint", log_level=logging.INFO)
    out = capsys.readouterr().out
    assert ("OpenTelemetry export is off for no-endpoint" in out) is warned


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
    assert "OpenTelemetry did not start: ValueError: bad setting [REDACTED:CUSTOM_TOKEN]" in output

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
    monkeypatch.setenv("CUSTOM_WORKER_KEY", SECRET)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "worker",
            "fields": [
                {
                    "field": "key",
                    "env": "CUSTOM_WORKER_KEY",
                    "sensitive": True,
                    "empty_ok": True,
                }
            ],
        }
    )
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
        metrics.get_meter("t").create_counter("jobs.count").add(
            1, {"token": SECRET, "note": f"v {SECRET}", "ok_label": "safe"}
        )
        try:
            raise ValueError(f"bad token {SECRET}")
        except ValueError:
            logging.getLogger("t").exception("exc happened")
    assert not any(
        SECRET.encode() in body for bodies in collector.bodies.values() for body in bodies
    )
    spans = collector.spans()
    query = spans["query"]
    assert _attributes(query) | {"rows": ""} == {
        "sql": "pw [REDACTED:CUSTOM_WORKER_KEY]",
        "api_key": "[REDACTED]",
        "rows": "",
    }
    assert [a.value.int_value for a in query.attributes if a.key == "rows"] == [3]
    assert [(e.name, _attributes(e)) for e in query.events] == [
        ("retry", {"detail": "pw [REDACTED:CUSTOM_WORKER_KEY]"})
    ]
    assert query.status.message == "failed [REDACTED:CUSTOM_WORKER_KEY]" and query.status.code == 2
    assert query.parent_span_id == spans["parent"].span_id
    assert 0 < query.start_time_unix_nano <= query.end_time_unix_nano
    (record,) = [item for item in collector.logs() if item.body.string_value.startswith("pw ")]
    assert record.body.string_value == "pw [REDACTED:CUSTOM_WORKER_KEY]"
    assert _attributes(record)["token"] == "[REDACTED]"
    assert _attributes(record)["detail"] == "[REDACTED:CUSTOM_WORKER_KEY]"
    (exc_rec,) = [item for item in collector.logs() if item.body.string_value == "exc happened"]
    exc_attrs = _attributes(exc_rec)
    assert exc_attrs["exception.type"] == "ValueError"
    assert "[REDACTED:CUSTOM_WORKER_KEY]" in exc_attrs["exception.message"]
    assert SECRET not in exc_attrs["exception.stacktrace"]


def test_a_declared_value_leaves_logs_as_its_key_and_stays_in_spans_and_metrics(
    collector: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://api.partner.example/v2"
    listed = "https://list.partner.example/v3"
    monkeypatch.setenv("UPSTREAM_API_URL", url)
    monkeypatch.setenv("LISTED_URL", listed)
    monkeypatch.setenv("CUSTOM_WORKER_KEY", SECRET)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "worker",
            "fields": [
                {"field": "upstream", "env": "UPSTREAM_API_URL", "empty_ok": True},
                {"field": "listed", "env": "LISTED_URL", "empty_ok": True},
                {"field": "key", "env": "CUSTOM_WORKER_KEY", "sensitive": True, "empty_ok": True},
            ],
        }
    )
    with (
        Telemetry.init("labels", manifest=manifest),
        trace.get_tracer("t").start_as_current_span(f"GET {url}") as span,
    ):
        span.set_attributes({"http.url": url, "sql": f"pw {SECRET}", "urls": [listed, listed]})
        span.add_event(f"retry {url}", {"detail": url})
        span.set_status(Status(StatusCode.ERROR, f"failed {url}"))
        logging.getLogger("t").info("calling %s", url, extra={"target": url})
        metrics.get_meter("t").create_counter("calls.count").add(
            1, {"url": url, "key": f"v {SECRET}", "urls": (listed, listed)}
        )

    # A span is a label that people search: it keeps the value, and hides the secret.
    (query,) = collector.spans().values()
    assert query.name == f"GET {url}"
    assert _attributes(query) == {
        "http.url": url,
        "sql": "pw [REDACTED:CUSTOM_WORKER_KEY]",
        "urls": "",  # a list: its strings are in the bytes check below
    }
    assert [(e.name, _attributes(e)) for e in query.events] == [(f"retry {url}", {"detail": url})]
    assert query.status.message == f"failed {url}"
    assert listed.encode() in b"".join(collector.bodies["traces"])
    metric_bytes = b"".join(collector.bodies["metrics"])
    assert url.encode() in metric_bytes and listed.encode() in metric_bytes
    assert SECRET.encode() not in metric_bytes
    # A log shows the key, on stdout and over OTLP.
    (record,) = [item for item in collector.logs() if item.body.string_value.startswith("calling")]
    assert record.body.string_value == "calling [REDACTED:UPSTREAM_API_URL]"
    assert _attributes(record)["target"] == "[REDACTED:UPSTREAM_API_URL]"
    out = capsys.readouterr().out
    assert url not in out and "calling [REDACTED:UPSTREAM_API_URL]" in out


def test_json_logs_hold_the_identity_and_the_bound_context(
    collector: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "named-by-the-platform")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=canary")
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
    assert record["deployment.environment.name"] == "canary"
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
            propagate_trace=True,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, request=req)),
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


def test_redact_keeps_plain_words_that_contain_a_token_prefix() -> None:
    for text in (
        "risk_free_rate",
        "task_scheduler_job started",
        "stop_loss_orders",
        "disk-usage-report",
        "C:\\TOP_SECRET_FILES\\a.txt",
        "50%desk-top-wallpaper",
    ):
        assert redact(text) == text
    # A real token after a space, a quote, a bracket, a colon or the start of the text stays hidden.
    for token in ("sk-abcdefgh12345", "ghp_abcdefgh12345", "ops_abcdefgh12345"):
        for template in ("{t}", "see {t} now", 'x "{t}"', "({t})", "id:{t}"):
            assert token not in redact(template.format(t=token))
    # An escaped newline, tab or quote before a token is a separator, not a word character.
    token = "sk-abcdefgh1234567890"
    for escaped in (
        "a\\n{t}",
        repr("a\n{t}"),
        "a\\t{t}",
        "%22{t}%22",
        "key%3D{t}",
        "%C2%A0{t}",
        "%C3%A9{t}",
        "\\x22{t}",
    ):
        assert token not in redact(escaped.format(t=token))
    assert "AKIAABCDEFGHIJKLMNOP" not in redact("key AKIAABCDEFGHIJKLMNOP end")
    assert "eyJhbGciOiJIUzI1NiJ9.e30.sig" not in redact("jwt eyJhbGciOiJIUzI1NiJ9.e30.sig end")


def test_a_token_after_a_json_unicode_escape_is_hidden() -> None:
    """A JSON encoder writes `<` as `\\u003c` and a space as `\\u0020`: the last hex digit of
    the escape is not a letter of the token. A plain word is still not cut."""
    token = "ghp_A1b2C3d4E5f6G7h8"
    for text in (
        f"<{token}>",
        f"\\u003c{token}\\u003e",
        f"\\u0020{token}",
        f'{{"msg":"\\u003c{token}"}}',
    ):
        assert token not in redact(text), text
    # A letter, a digit, `_` or `-` before the prefix keeps the word whole, an escape or not.
    for word in ("risk_free_rate", "\\u0072isk_free_rate", "backup_" + token, "id-" + token):
        assert redact(word) == word, word
    # Only a lowercase `\\u` and four hex digits are an escape: `\\U0041` and `\\u00ZZ` are words.
    for word in ("\\U0041" + token, "\\u00ZZ" + token, "\\u041" + token):
        assert redact(word) == word, word


@pytest.mark.parametrize(
    "key", ["webhook_url", "slack_webhook_url", "x-webhook-url", "passphrase", "bearer", "jwt"]
)
def test_the_names_of_a_url_with_a_secret_and_of_a_passphrase_are_secret_keys(
    key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Log fields, and `key=value` text, whose name is one of these hide the value."""
    Telemetry.init("secret-keys")
    capsys.readouterr()
    logging.getLogger("t").warning("which keys", extra={key: "plain-value-12345"})
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line[key] == "[REDACTED]"
    for text in (f"{key}=plain-value-12345", f'{{"{key}": "plain-value-12345"}}'):
        assert "plain-value-12345" not in redact(text), text


def test_a_private_key_block_is_hidden() -> None:
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
    for text in (
        f"-----BEGIN PRIVATE KEY-----\\n{body}\\n-----END PRIVATE KEY-----",  # escaped newlines
        f"key:\n-----BEGIN RSA PRIVATE KEY-----\n{body}\nzzzz\n-----END RSA PRIVATE KEY-----\ndone",
        f"-----BEGIN ENCRYPTED PRIVATE KEY-----\n{body}\n-----END ENCRYPTED PRIVATE KEY-----",
        f"-----BEGIN PGP PRIVATE KEY BLOCK-----\n{body}\n-----END PGP PRIVATE KEY BLOCK-----",
        f"boom -----BEGIN OPENSSH PRIVATE KEY-----\n{body}",  # cut off: no END line
    ):
        scrubbed = redact(text)
        assert body not in scrubbed, text
        assert "PRIVATE KEY" not in scrubbed, text
    # What is around the block stays, and a certificate is no private key.
    assert redact(f"a\n-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nb") == (
        "a\n[REDACTED]\nb"
    )
    assert "-----BEGIN CERTIFICATE-----" in redact(
        "-----BEGIN CERTIFICATE-----\nMIIC\n-----END-----"
    )


def test_a_random_token_is_hidden_and_a_hash_a_name_a_path_or_a_blob_is_not() -> None:
    # The shape of an AWS secret access key (40 characters, two `/`) and a random 40-character
    # token, built from pieces so that the source holds no secret-looking literal.
    aws_secret_key = "wJalrXUtnFEMI/K7MDENG" + "/bPxRfiCYEXAMPLEKEY"
    random40 = "aB3dE5gH7jK9mN1pQ3sT" + "5vW7yZ9bD1fG3hJ5kL7n"
    for token in (aws_secret_key, random40, random40 + "=="):
        for template in ("{t}", "value is {t} ok", 'x "{t}"', "({t})", "id:{t},"):
            assert token not in redact(template.format(t=token)), template
    kept = (
        "0e5359d4f3a8b1c2d3e4f5a6b7c8d9e0f1a2b3c4",  # a git commit
        "sha256:" + "a1b2c3d4" * 8,  # an image digest
        "123e4567-e89b-12d3-a456-426614174000",  # a UUID
        "UnsupportedS3AccesspointConfigurationError",  # a long name: little entropy
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqr",  # an alphabet: no digit
        "/Users/SP14016/zitian/infra2_issue_sdk_s1/src/infra2_sdk",  # a path: `_` and 5 `/`
        "-Users-SP14016-zitian-infra2-sdk-dev--claude-worktrees-relaxed-lamport-a961bd",
        "ghcr.io/wangzitian0/infra2-sdk/Todo0Canary9Image",
        "https://example.com/" + random40,  # a URL path is no token: the `/` before it
        random40[:39],  # 39 characters
        "Zq9" * 50,  # a blob of 150 characters is data, not a key
    )
    for text in kept:
        assert redact(text) == text, text


def _spread(symbols: int, length: int) -> str:
    """``length`` characters over the first ``symbols`` of ``_SYMBOLS``, as even as they can be."""
    return (_SYMBOLS[:symbols] * (length // symbols + 1))[:length]


def _bits(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _slashed(text: str, *places: int) -> str:
    return "".join("/" if i in places else c for i, c in enumerate(text))


def test_the_edges_of_the_random_token_rule() -> None:
    token = _spread(30, 40)
    below, above = _spread(23, 40), _spread(24, 40)
    assert 4.4 <= _bits(below) < 4.5 <= _bits(above) < 4.6  # the test builds what it names
    cases = {
        "40 characters": (token, True),
        "39 characters": (token[:39], False),
        "128 characters": (_spread(62, 128), True),
        "129 characters": (_spread(62, 129), False),
        "two slashes": (_slashed(token, 10, 20), True),
        "three slashes": (_slashed(token, 10, 20, 30), False),
        "no digit": (string.ascii_letters, False),
        "no lowercase": ((string.ascii_uppercase + string.digits) * 2, False),
        "no uppercase": ((string.ascii_lowercase + string.digits) * 2, False),
        "all three": (string.ascii_letters + string.digits, True),
        "mixed-case hex": ("0e5359D4f3A8b1c2" + "d3E4f5a6b7c8D9e0f1a2b3c4", False),
        "entropy 4.5 bits less": (below, False),
        "entropy 4.5 bits or more": (above, True),
        "after a colon": (f"key:{token}", True),
        "after a space": (f"key {token} x", True),
        "in quotes": (f'"{token}"', True),
        "after =": (f"x={token}", False),
        "before .": (f"{token}.", False),
        "before _": (f"{token}_x", False),
        "after _": (f"x_{token}", False),
        "after -": (f"x-{token}", False),
        "after a path": (f"a.b/{token}", False),
    }
    for name, (text, hidden) in cases.items():
        scrubbed = redact(text)
        assert (scrubbed != text) is hidden, f"{name}: {scrubbed!r}"
        if hidden:
            assert token[5:30] not in scrubbed, name


def test_a_value_that_follows_a_hidden_token_or_precedes_one_is_hidden_too() -> None:
    """The `key=value` pass runs before the token pass: its value, to the next space, goes whole."""
    token = _spread(30, 45)
    for sep in (": ", " = ", ":"):
        for tail in ("!hunter2", ":hunter2", "@hunter2", "#hunter2", "%41hunter2", "$hunter2"):
            text = f"password{sep}{token}{tail}"
            assert "hunter2" not in redact(text), text
    # A name of 40 characters or more with a stem: its value goes, the name may go too.
    key = _spread(30, 55) + "Token"
    assert "hunter2" not in redact('{"' + key + '": "hunter2hunter2"}')


def test_a_declared_secret_that_is_a_random_token_keeps_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = _spread(30, 40)
    monkeypatch.setenv("CUSTOM_TOKEN", token)
    Telemetry.init("label", log_level=None)
    assert redact(f"pw {token} ok") == "pw [REDACTED:CUSTOM_TOKEN] ok"
    assert redact(f"other {_spread(31, 41)} ok") == "other [REDACTED] ok"


# Is the value of this environment variable a secret? Its last word says so.
_SECRET_ENV_NAMES = {
    "DB_PASSWORD": True,
    "LLM_API_KEY": True,
    "GITHUB_TOKEN": True,
    "PG_PASS": True,
    "DEPLOY_SSH_KEY": True,
    "DB_PWD": True,
    "MY_APIKEY": True,
    "AWS_CREDENTIALS": True,
    "VAULT_SECRET_ID": True,
    "FEISHU_WEBHOOK_URL": True,
    "SENTRY_DSN": True,
    "REDISCLI_AUTH": True,
    "KEY_PASSPHRASE": True,
    "USER_JWT": True,
    "BEARER": True,
    "SECRET_KEY_BASE": True,  # the runner hid these through "any word"
    "PASSWORD_VALUE": True,
    "TOKEN_VALUE": True,
    "API_KEY_1": True,
    "SIGNING_KEY_B64": True,
    "KEY_PEM": True,
    "GOOGLE_CREDENTIALS_JSON": True,
    "SIGNING_KEY_HEX": True,
    "SECRET_KEY_BASE_DEV": True,
    "API_TOKEN_B64URL": True,
    "SECRET_FILE_CONTENT": True,  # a word after FILE says it is the content
    "ADMIN_PASSWORD_DEFAULT": True,
    "AUTH_DEBUG": False,
    "COOKIE_SECURE": False,
    "DB_PWD_VALUE": True,
    "VAULT_SECRET_ID_PATH": False,
    "SECRET_ID_URL": True,
    "DB_PASSWORD_FILE": False,
    "TOKEN_BASE_URL": False,
    "TOKEN_TTL": False,
    "PASSWORD_HASH": False,
    "PWD": False,  # the working directory of a shell
    "OLDPWD": False,
    "REDIS_KEY_PREFIX": False,
    "LLM_MAX_TOKENS": False,
    "KEY_ID": False,
    "TOKEN_FILE": False,
    "PASS_LINE": False,
    "DEFAULT_API_KEY_NAME": False,
    "MIN_PASSWORD_LENGTH": False,
    "VAULT_ROLE_ID": False,
}


def _values_of_the_names() -> dict[str, str]:
    return {name: f"value-of-{n}-for-the-test" for n, name in enumerate(_SECRET_ENV_NAMES)}


def _check_the_names(surface: str, values: dict[str, str], text: str) -> None:
    for name, secret in _SECRET_ENV_NAMES.items():
        assert (values[name] not in text) is secret, f"{surface}: {name}"
        if secret:
            assert f"[REDACTED:{name}]" in text, f"{surface}: {name}"


def test_the_redaction_hides_the_value_of_a_variable_that_has_a_secret_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = _values_of_the_names()
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    Telemetry.init("env-rule", log_level=None)
    _check_the_names("redact", values, redact("\n".join(values.values())))


def test_the_runner_hides_the_value_of_a_variable_that_has_a_secret_name(tmp_path: Path) -> None:
    """The variables are in the ``env`` of the run only: the process holds none of them."""
    values = _values_of_the_names()
    code = f"print({chr(10).join(values.values())!r})"
    (row,) = run_checks(
        [Step("print", (sys.executable, "-c", code), 20)],
        bootstrap=[],
        bootstrap_cap_seconds=20.0,
        budget_seconds=60,
        stop_on_fail=False,
        env={"PATH": os.environ["PATH"], **values},
        cwd=tmp_path,
    )
    _check_the_names("run_checks", values, row.stdout_tail)


def test_the_pattern_passes_take_linear_time_on_a_long_unbroken_value() -> None:
    """A 40,000-character host took 8.9 s (the `key=value` pass tried each start to the end of
    the run), and 128,000 characters of `a-` took 9.97 s in `_EMAIL_RE` (#517): the bound is
    1 s."""
    cases = (
        "http://" + "a" * 40_000,
        "x" * 40_000,
        "A1" * 20_000,
        "k=" * 20_000,
        "a-" * 64_000,
        ("ab-" * 42_667)[:128_000],
        "-" * 128_000,
        "a@b.co-" * 20_000,
        "https://api.example.com/v1?token=secret12345678 " * 12_000,
    )
    for text in cases:
        started = time.monotonic()
        redact(text)
        assert time.monotonic() - started < 1.0, text[:20]

    started = time.monotonic()
    assert redact(("a-" * 64_000) + " user@example.com").endswith(" [EMAIL]")
    assert time.monotonic() - started < 1.0

    started = time.monotonic()
    assert redact("a@b.co-" * 20_000) == "[EMAIL]-" * 20_000
    assert time.monotonic() - started < 1.0


def test_email_redaction_keeps_punctuation_and_replaces_addresses() -> None:
    cases = (
        ("user@example.com", "[EMAIL]"),
        ("first.last+tag%1@sub-domain.example.co.uk", "[EMAIL]"),
        ("mail: -user@example.com, (...admin@a.io)", "mail: -[EMAIL], (...[EMAIL])"),
        ("k9!x@a.bc", "k9![EMAIL]"),
        ("a@b.co/c@d.org", "[EMAIL]/[EMAIL]"),
        ("a@b.co%2Cd@e.fr", "[EMAIL]%[EMAIL]"),
        ("GET /invite?emails=ann@x.io%2Cbob@y.io", "GET /invite?emails=[EMAIL]%[EMAIL]"),
        ("a@b.co+d@e.fr", "[EMAIL]+[EMAIL]"),
        ("a@b.co.d@e.fr", "[EMAIL].[EMAIL]"),
        ("a@b.co-d@e.fr-g@h.it", "[EMAIL]-[EMAIL]-[EMAIL]"),
        ("a@b.co-_d@e.fr", "[EMAIL]-[EMAIL]"),
        ("not-an-email@localhost", "not-an-email@localhost"),
    )
    for raw, expected in cases:
        assert redact(raw) == expected, raw


def test_redact_hides_whole_secret_when_pattern_rule_ends_inside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#438: union by raw-text span hides split secrets (> 512 chars too) and keeps host case."""
    long_secret = "1|" + "Z" * 800
    pem_secret = (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE_BODY_SECRET_999\n-----END RSA PRIVATE KEY-----"
    )
    values = {
        "SPLIT_BEARER_TOKEN": "1|AbcDefSecret999",
        "SPLIT_QUERY_SECRET": "Xk2#p9Lm",
        "SPLIT_PEM_KEY": pem_secret,
        "SPLIT_EMAIL_SECRET": "k9!x@a.bc",
        "SPLIT_LONG_TOKEN": long_secret,
        "SPLIT_HOST_SECRET": "MySecretHost99",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    Telemetry.init("span-union", log_level=None)
    cases = (
        ("Authorization: Bearer 1|AbcDefSecret999", ("AbcDefSecret999",)),
        ("https://example.com/cb?key=Xk2#p9Lm", ("Xk2", "p9Lm")),
        (f"PRIVATE_KEY={pem_secret}", ("RSA", "MIIE_BODY_SECRET_999")),
        ("k9!x@a.bc", ("k9!", "a.bc")),
        (f"Authorization: Bearer {long_secret}", ("Z" * 20,)),
        ("https://MySecretHost99.internal/path", ("mysecrethost99",)),
    )
    for raw, forbidden in cases:
        cleaned = redact(raw)
        for part in forbidden:
            assert part.lower() not in cleaned.lower(), (raw[:60], cleaned[:120])

    # Malformed-port URL with '@' inside userinfo hides everything before the last '@'.
    bad_port = "https://user:p@ss@127.0.0.1:99999/path?token=sec"
    cleaned_bad = redact(bad_port)
    assert "p@ss" not in cleaned_bad and "ss@" not in cleaned_bad and "sec" not in cleaned_bad

    # A fragment containing '?key=public' is not treated as a sensitive query parameter.
    frag = redact("https://user:pass@host.com/p#frag?key=public")
    assert frag == "https://host.com/p#frag?key=public"

    # A whole-URL secret containing sensitive query or token prefixes still keeps its variable name
    # under config_tier=True and its host/path on spans (config_tier=False).
    whole_url = "https://user:PassWord88@MyHost.Internal/v1?api_key=Key999"
    monkeypatch.setenv("WHOLE_DB_URL", whole_url)
    Telemetry.init("span-union-url", log_level=None)
    assert redact(whole_url) == "[REDACTED:WHOLE_DB_URL]"
    # Span export (config_tier=False) keeps host/path; verify via direct span check below is
    # covered by test_spans_and_logs_leave_without_secrets.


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

    # New v4.16.6 stems: cookies, prompt, provider_body, provider_response, sk_ tokens.
    ext_blob = (
        '{"cookies": "sid=xyz999", "prompt": "secret prompt text", '
        '"provider_body": "raw body", "provider_response": "raw resp", '
        '"alt": "sk_live_ABCDEF123456"}'
    )
    red_ext = redact(ext_blob)
    for leak in (
        "sid=xyz999",
        "secret prompt text",
        "raw body",
        "raw resp",
        "sk_live_ABCDEF123456",
    ):
        assert leak not in red_ext


def test_metric_resource_and_scope_attributes_are_redacted(
    collector: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opentelemetry import metrics

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "cookie=ResSecret99,safe_tag=ok")
    with Telemetry.init("metric-scrub-svc", log_level=None):
        meter = metrics.get_meter(
            "scrub-meter",
            attributes={"provider_body": "ScopeSecret99", "component": "worker"},
        )
        meter.create_counter("scrub.events").add(1, {"prompt": "PromptSecret99"})
    joined = b"".join(collector.bodies["metrics"])
    assert joined
    for secret_bytes in (b"ResSecret99", b"ScopeSecret99", b"PromptSecret99"):
        assert secret_bytes not in joined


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
