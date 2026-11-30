"""Black-box tests for `infra2_sdk.telemetry`: environ -> OTel SDK pipeline, context & redaction."""

from __future__ import annotations

import io
import json
import logging
import signal
import sys
import warnings
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace

from infra2_sdk import _core
from infra2_sdk.config import EnvironmentField, EnvironmentManifest
from infra2_sdk.telemetry import Telemetry, bind_log_context, current_request_id, redact


class _Ok200Handler(BaseHTTPRequestHandler):
    captured_headers: list[dict[str, str]] = []

    def do_POST(self) -> None:  # noqa: N802
        self.captured_headers.append({k.lower(): v for k, v in self.headers.items()})
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _issued_attrs(deployment_env: str = "staging") -> str:
    return (
        f"deployment.environment.name={deployment_env},"
        "infra.service.id=platform/demo,"
        "service.version=4.15.0,"
        "infra.iac.ref=0123456789abcdef0123456789abcdef01234567"
    )


def test_standard_otel_api_noop_before_sdk_and_telemetry_init_gates() -> None:
    tracer = otel_trace.get_tracer("unit-noop")
    meter = otel_metrics.get_meter("unit-noop")
    with tracer.start_as_current_span("noop") as span:
        span.set_attribute("k", "v")
    meter.create_counter("c").add(1)

    with pytest.raises(ValueError, match="blank"):
        Telemetry.init("   ", log_level=None)

    local_t = Telemetry.init(
        "w-local",
        environ={"ENVIRONMENT": "local_dev"},
        strict=True,
        log_level=None,
    )
    assert local_t.enabled is False and local_t.tracer_provider is None
    assert local_t.force_flush() is True
    local_t.shutdown()

    # Deployed tier requires all 5 issued coordinates (OTEL_SERVICE_NAME + 4 infra attributes).
    with pytest.raises(ValueError, match="infra.service.id"):
        Telemetry.init(
            "w-missing-infra",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "w-missing-infra",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=staging,service.version=1.0"
                ),
            },
            strict=True,
            log_level=None,
        )

    # Preview slot resolves over ENVIRONMENT=staging (infra2 preview compose pattern), while
    # deployment.environment.name=production in preview raises mismatch error.
    with pytest.raises(ValueError, match="deployment_environment"):
        Telemetry.init(
            "w-preview",
            environ={
                "ENVIRONMENT": "preview",
                "OTEL_SERVICE_NAME": "w-preview",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("production"),
            },
            strict=True,
            log_level=None,
        )

    # Local_test does not require infra.service.id / infra.iac.ref even when endpoint is set.
    local_ep = Telemetry.init(
        "w-local-ep",
        environ={
            "ENVIRONMENT": "local_test",
            "OTEL_SERVICE_NAME": "w-local-ep",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
            "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment.name=local_test",
        },
        strict=True,
        log_level=None,
    )
    assert local_ep.enabled is True
    local_ep.shutdown()

    # Invalid OTLP scheme + strict_hint triggers ValueError.
    with pytest.raises(ValueError, match="OTLP endpoint"):
        _core.bootstrap_telemetry(
            "w-bad",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "w-bad",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "ftp://bad.internal",
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("staging"),
            },
            strict_otel=True,
            log_level=None,
            strict_hint="bad otel",
        )

    # Under strict=False, real tier (production) is preserved on logs even when sampler is invalid.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = Telemetry.init(
            "w-prod-lenient",
            environ={
                "ENVIRONMENT": "production",
                "OTEL_SERVICE_NAME": "w-prod-lenient",
                "OTEL_TRACES_SAMPLER": "bad_sampler",
            },
            strict=False,
            log_level=logging.INFO,
        )
    assert res.enabled is False
    assert any("OTEL_TRACES_SAMPLER" in str(w.message) for w in caught)
    handler = next(
        h
        for h in logging.getLogger().handlers
        if isinstance(getattr(h, "formatter", None), _core.JsonLogFormatter)
    )
    rec = logging.LogRecord("w-prod-lenient", logging.INFO, "", 0, "ok", (), None)
    assert json.loads(handler.formatter.format(rec))["deployment.environment.name"] == "production"

    # OTEL_SDK_DISABLED suppresses export cleanly even when endpoint is configured.
    disabled_t = Telemetry.init(
        "w-disabled",
        environ={
            "ENVIRONMENT": "staging",
            "OTEL_SERVICE_NAME": "w-disabled",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_SDK_DISABLED": "true",
        },
        log_level=None,
    )
    assert disabled_t.enabled is False


def test_telemetry_preview_headers_structlog_bridge_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Ok200Handler.captured_headers.clear()
    import threading

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    manifest = EnvironmentManifest(
        source="worker-manifest",
        fields=(
            EnvironmentField(
                field="custom_tok", env="CUSTOM_WORKER_KEY", sensitive=True, empty_ok=True
            ),
        ),
    )
    telemetry: Telemetry | None = None
    try:
        telemetry = Telemetry.init(
            "demo-worker",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "demo-worker",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
                "OTEL_EXPORTER_OTLP_HEADERS": (
                    "Authorization=Bearer%20otlp-hdr-secret-88,X-Tenant=acme"
                ),
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("pr-12"),
                "OTEL_TRACES_SAMPLER": "parentbased_traceidratio",
                "OTEL_TRACES_SAMPLER_ARG": "0.25",
                "OTEL_METRIC_EXPORT_INTERVAL": "15000",
                "CUSTOM_WORKER_KEY": "worker-secret-alpha-991",
            },
            manifest=manifest,
            strict=True,
            log_level=logging.INFO,
        )
        assert telemetry.enabled is True
        assert telemetry.tracer_provider is not None
        attrs = dict(telemetry.tracer_provider.resource.attributes)
        assert attrs["service.name"] == "demo-worker"
        assert attrs["deployment.environment.name"] == "pr-12"
        assert attrs["infra.service.id"] == "platform/demo"
        assert attrs["service.version"] == "4.15.0"
        assert "0.25" in telemetry.tracer_provider.sampler.get_description()

        # OTLP export actually sends parsed OTEL_EXPORTER_OTLP_HEADERS.
        telemetry.tracer_provider.get_tracer("hdr-test").start_span("ping").end()
        assert telemetry.force_flush() is True
        assert any(
            h.get("authorization") == "Bearer otlp-hdr-secret-88" and h.get("x-tenant") == "acme"
            for h in _Ok200Handler.captured_headers
        )

        # Log context merges loaded structlog.contextvars and bind_log_context (incl. request_id).
        fake_sl = ModuleType("structlog.contextvars")
        fake_sl.get_contextvars = lambda: {  # type: ignore[attr-defined]
            "structlog_key": "sl-val",
            "token": "sl-secret-should-redact",
            "request_id": "stale-sl-rid",
        }
        monkeypatch.setitem(sys.modules, "structlog.contextvars", fake_sl)
        from types import SimpleNamespace

        otlp_rec = SimpleNamespace(body="Bearer tok-11", attributes=None)
        with _core.bind_request_id("req-var-wins"):
            _core._RedactingLogRecordProcessor().on_emit(otlp_rec)
        assert otlp_rec.attributes["request_id"] == "req-var-wins"
        assert "[REDACTED]" in otlp_rec.body

        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        sdk_fmt = next(
            h.formatter
            for h in logging.getLogger().handlers
            if isinstance(getattr(h, "formatter", None), _core.JsonLogFormatter)
        )
        handler.setFormatter(sdk_fmt)
        logger = logging.getLogger("worker.blackbox")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        Point = namedtuple("Point", ["x", "y"])
        try:
            with bind_log_context(
                **{
                    "infra.llm.call_site": "jobs.sync",
                    "api_key": "raw-should-scrub",
                    "job_id": "ambient-job",
                    "request_id": "req-bound-77",
                }
            ):
                assert current_request_id() == "req-bound-77"
                logger.info(
                    '{"email":"alice@example.com"} postgres://u:supersecret@/db?host=/var/run/postgresql',
                    extra={
                        "infra.llm.decoding_version": "v1",
                        "job_id": "per-call-job",
                        "pt": Point(1, float("nan")),
                        "DATABASE_URL": "postgresql://u:pw@host/db",
                    },
                )
        finally:
            logger.removeHandler(handler)

        record = json.loads(buf.getvalue().splitlines()[0])
        assert record["infra.llm.call_site"] == "jobs.sync"
        assert record["infra.llm.decoding_version"] == "v1"
        assert record["structlog_key"] == "sl-val"
        assert record["token"] == "[REDACTED]"
        assert record["request_id"] == "req-bound-77"
        assert record["job_id"] == "per-call-job"
        assert record["api_key"] == "[REDACTED]"
        assert record["DATABASE_URL"] == "[REDACTED]"
        assert record["pt"] == [1, "nan"]
        assert '{"email":"[EMAIL]"}' in record["message"]
        assert "supersecret" not in record["message"]

        scrubbed = redact(
            'leak otlp-hdr-secret-88 acme bearer tok-11 ops_12345678 client_secret="s1" '
            "worker-secret-alpha-991",
            extra_secrets=("extra-sec",),
        )
        assert "otlp-hdr-secret-88" not in scrubbed
        assert "acme" in scrubbed  # Non-sensitive header values are not over-redacted.
        assert "tok-11" not in scrubbed
        assert "ops_12345678" not in scrubbed
        assert "s1" not in scrubbed
        assert "worker-secret-alpha-991" not in scrubbed
        assert "extra-sec" not in scrubbed
        assert current_request_id() == "stale-sl-rid"
        monkeypatch.delitem(sys.modules, "structlog.contextvars")
        assert current_request_id() is None
    finally:
        if telemetry is not None:
            telemetry.shutdown()
        srv.shutdown()
        srv.server_close()


def test_telemetry_context_manager_instance_id_and_sigterm_restore() -> None:
    import threading

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    seen_sigterm: list[str] = []
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        with Telemetry.init(
            "batch-worker",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "batch-worker",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("staging"),
            },
            log_level=logging.INFO,
            on_sigterm=lambda: seen_sigterm.append("sigterm"),
        ) as tel:
            assert tel.enabled is True
            assert tel.tracer_provider is not None
            attrs = dict(tel.tracer_provider.resource.attributes)
            assert attrs["service.instance.id"]
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            with pytest.raises(SystemExit) as exc_info:
                handler(signal.SIGTERM, None)
            assert exc_info.value.code == 128 + signal.SIGTERM
            # Second SIGTERM during stopping is a no-op rather than re-raising SystemExit.
            handler(signal.SIGTERM, None)
            assert seen_sigterm == ["sigterm"]
        assert signal.getsignal(signal.SIGTERM) == prev_sigterm
    finally:
        srv.shutdown()
        srv.server_close()
