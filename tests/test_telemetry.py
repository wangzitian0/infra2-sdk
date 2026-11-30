"""Black-box tests for `infra2_sdk.telemetry`: environ -> OTel SDK providers & redaction."""

from __future__ import annotations

import builtins
import io
import json
import logging
import signal
import threading
import warnings
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from infra2_sdk import _core
from infra2_sdk.config import EnvironmentField, EnvironmentManifest
from infra2_sdk.telemetry import (
    ProbeResult,
    TelemetryProviders,
    bind_log_context,
    current_request_id,
    get_meter,
    get_tracer,
    init_worker,
    redact,
    worker_run,
)


class _Ok200Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def test_get_tracer_and_meter_real_and_noop_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    real_tracer = get_tracer("unit-test")
    real_meter = get_meter("unit-test")
    with real_tracer.start_as_current_span("ok") as span:
        span.set_attribute("k", "v")
    real_meter.create_counter("c").add(1)
    tp = TelemetryProviders()
    assert tp._closed is False and "_closed" not in repr(tp)

    orig_import = builtins.__import__

    def _no_otel(name: str, *args: object, **kwargs: object) -> object:
        if name == "opentelemetry" or name.startswith("opentelemetry."):
            raise ImportError(name)
        return orig_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", _no_otel)
    noop_tracer = get_tracer("noop")
    noop_meter = get_meter("noop")
    direct_span = noop_tracer.start_span("direct")
    direct_span.add_event("ev")
    direct_span.record_exception(RuntimeError("x"))
    direct_span.set_status("ERROR")
    direct_span.update_name("renamed")
    assert direct_span.is_recording() is False
    assert direct_span.get_span_context().is_valid is False
    direct_span.end()
    with noop_tracer.start_as_current_span("noop-span") as span:
        span.set_attributes({"a": 1})
    noop_meter.create_histogram("h").record(1.2, {"k": "v"})
    noop_meter.create_gauge("g").set(2.0)
    noop_meter.create_observable_counter("oc")
    noop_meter.create_observable_up_down_counter("oud")
    noop_meter.create_observable_gauge("og")


def test_init_worker_derivation_identity_gate_and_strict_modes() -> None:
    with pytest.raises(ValueError, match="blank"):
        init_worker("   ", log_level=None)

    assert (
        init_worker(
            "w-local",
            environ={"ENVIRONMENT": "local_dev"},
            strict=True,
            log_level=None,
        )
        is None
    )

    assert (
        init_worker(
            "w-staging",
            environ={"ENVIRONMENT": "staging", "OTEL_SERVICE_NAME": "w-staging"},
            strict=True,
            log_level=None,
        )
        is None
    )

    # Deployed tier rejects production deployment.environment.name in preview or missing identity.
    with pytest.raises(ValueError, match="deployment_environment"):
        init_worker(
            "w-preview",
            environ={
                "ENVIRONMENT": "preview",
                "OTEL_SERVICE_NAME": "w-preview",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=production,service.version=1.0"
                ),
            },
            strict=True,
            log_level=None,
        )

    # Invalid OTLP scheme + strict_hint triggers ValueError (not Pydantic TypeError).
    with pytest.raises(ValueError, match="OTLP endpoint"):
        _core.bootstrap_telemetry(
            "w-bad",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "w-bad",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "ftp://bad.internal",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=staging,service.version=1.0"
                ),
            },
            strict_otel=True,
            log_level=None,
            strict_hint="bad otel",
        )

    # Under strict=False, real tier (production) is preserved on logs even when OtelSettings fails.
    buf = io.StringIO()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = init_worker(
            "w-prod-lenient",
            environ={
                "ENVIRONMENT": "production",
                "OTEL_SERVICE_NAME": "w-prod-lenient",
                "OTEL_TRACES_SAMPLER": "bad_sampler",
            },
            strict=False,
            log_level=logging.INFO,
        )
    assert res is None
    assert any("OTEL_TRACES_SAMPLER" in str(w.message) for w in caught)
    handler = next(
        h
        for h in logging.getLogger().handlers
        if isinstance(getattr(h, "formatter", None), _core.JsonLogFormatter)
    )
    rec = logging.LogRecord("w-prod-lenient", logging.INFO, "", 0, "ok", (), None)
    assert json.loads(handler.formatter.format(rec))["deployment.environment.name"] == "production"
    buf.close()

    # OTEL_SDK_DISABLED suppresses export cleanly even when endpoint is configured.
    assert (
        init_worker(
            "w-disabled",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "w-disabled",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_SDK_DISABLED": "true",
            },
            log_level=None,
        )
        is None
    )


def test_init_worker_otel_logging_redaction_and_precedence() -> None:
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
    providers: TelemetryProviders | None = None
    try:
        providers = init_worker(
            "demo-worker",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "demo-worker",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=staging,service.version=4.15.0"
                ),
                "OTEL_TRACES_SAMPLER": "parentbased_traceidratio",
                "OTEL_TRACES_SAMPLER_ARG": "0.25",
                "OTEL_METRIC_EXPORT_INTERVAL": "15000",
                "CUSTOM_WORKER_KEY": "worker-secret-alpha-991",
            },
            manifest=manifest,
            strict=True,
            log_level=logging.INFO,
        )
        assert providers is not None
        attrs = dict(providers.tracer_provider.resource.attributes)
        assert attrs["service.name"] == "demo-worker"
        assert attrs["deployment.environment.name"] == "staging"
        assert attrs["service.version"] == "4.15.0"
        assert "0.25" in providers.tracer_provider.sampler.get_description()

        assert logging.getLogger("httpx").level >= logging.WARNING
        assert logging.getLogger("httpcore").level >= logging.WARNING
        assert logging.getLogger("botocore.credentials").level >= logging.WARNING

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
                }
            ):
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
        assert record["job_id"] == "per-call-job"  # extra overrides ambient context.
        assert record["api_key"] == "[REDACTED]"
        assert record["DATABASE_URL"] == "[REDACTED]"
        assert record["pt"] == [1, "nan"]
        assert '{"email":"[EMAIL]"}' in record["message"]  # JSON quotes preserved.
        assert "supersecret" not in record["message"]

        scrubbed = redact(
            'leak bearer tok-11 ops_12345678 client_secret="s1" worker-secret-alpha-991',
            extra_secrets=("extra-sec",),
        )
        assert "tok-11" not in scrubbed
        assert "ops_12345678" not in scrubbed
        assert "s1" not in scrubbed
        assert "worker-secret-alpha-991" not in scrubbed
        assert "extra-sec" not in scrubbed
        assert current_request_id() is None
    finally:
        if providers is not None:
            providers.force_flush()
            providers.shutdown()
        srv.shutdown()
        srv.server_close()


def test_worker_run_instance_id_sigterm_restore_and_double_sigterm() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    seen_sigterm: list[str] = []
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        with worker_run(
            "batch-worker",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "batch-worker",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=staging,service.version=4.15.0"
                ),
            },
            log_level=logging.INFO,
            on_sigterm=lambda: seen_sigterm.append("sigterm"),
        ) as providers:
            assert providers is not None
            attrs = dict(providers.tracer_provider.resource.attributes)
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


def test_probe_result_contract_validation() -> None:
    ok_res = ProbeResult(name="redis", ok=True, detail="ok", duration_ms=1.5)
    assert ok_res.to_dict() == {"name": "redis", "ok": True, "detail": "ok", "duration_ms": 1.5}
    with pytest.raises(ValueError, match="probe name"):
        ProbeResult(name="   ", ok=True)
    with pytest.raises(ValueError, match="duration_ms"):
        ProbeResult(name="redis", ok=True, duration_ms=-1.0)
    with pytest.raises(ValueError, match="duration_ms"):
        ProbeResult(name="redis", ok=True, duration_ms=float("nan"))
