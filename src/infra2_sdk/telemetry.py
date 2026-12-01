"""OpenTelemetry OTLP pipeline setup, structured context propagation, and redaction."""

from __future__ import annotations

import atexit
import contextlib
import logging
import signal
import threading
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Self

from infra2_sdk._core import bind_log_context as _bind_log_context
from infra2_sdk._core import current_request_id as _current_request_id
from infra2_sdk._core import redact_value
from infra2_sdk._telemetry_runtime import (
    _PROCESS_INSTANCE_ID,
    TelemetryProviders,
    bootstrap_telemetry,
    configure_telemetry,
)
from infra2_sdk.config import EnvironmentManifest


class Telemetry:
    """Global OpenTelemetry pipeline and process/worker lifecycle controller."""

    def __init__(
        self,
        providers: TelemetryProviders | None = None,
        *,
        on_sigterm: Callable[[], Any] | None = None,
    ) -> None:
        self._providers = providers
        self._on_sigterm = on_sigterm
        self._prev_sigterm: Any = None
        self._installed_sigterm = False
        self._stopping = False

    @property
    def enabled(self) -> bool:
        """Return True when active OpenTelemetry providers are configured."""
        return self._providers is not None and self._providers.tracer_provider is not None

    @property
    def tracer_provider(self) -> Any | None:
        return None if self._providers is None else self._providers.tracer_provider

    @property
    def meter_provider(self) -> Any | None:
        return None if self._providers is None else self._providers.meter_provider

    @property
    def logger_provider(self) -> Any | None:
        return None if self._providers is None else self._providers.logger_provider

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        """Flush buffered spans, metrics, and logs across attached providers."""
        if self._providers is None:
            return True
        return self._providers.force_flush(timeout_millis)

    def shutdown(self) -> None:
        """Flush and shut down attached providers and remove owned handlers."""
        if self._providers is not None:
            self._providers.shutdown()

    def __enter__(self) -> Self:
        self._stopping = False
        if threading.current_thread() is threading.main_thread():
            self._prev_sigterm = signal.getsignal(signal.SIGTERM)

            def _handle_sigterm(signum: int, _frame: Any) -> None:
                if self._stopping:
                    return
                self._stopping = True
                if callable(self._on_sigterm):
                    self._on_sigterm()
                raise SystemExit(128 + signum)

            signal.signal(signal.SIGTERM, _handle_sigterm)
            self._installed_sigterm = True
        return self

    def __exit__(self, *_exc: object) -> bool:
        self._stopping = True
        try:
            if self._installed_sigterm:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if self._providers is not None:
                with contextlib.suppress(Exception):
                    self.force_flush()
                self.shutdown()
        finally:
            if self._installed_sigterm:
                signal.signal(signal.SIGTERM, self._prev_sigterm)
                self._installed_sigterm = False
        return False

    @classmethod
    def init(
        cls,
        name: str,
        *,
        environ: Mapping[str, str] | None = None,
        manifest: EnvironmentManifest | None = None,
        strict: bool = True,
        log_level: int | None = logging.INFO,
        on_sigterm: Callable[[], Any] | None = None,
    ) -> Self:
        """Configure JSON stdout logging, redaction snapshot, and global OTLP providers."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must not be blank")
        extra_keys = manifest._sensitive_env_names() if manifest is not None else ()
        _parsed, active_settings, _tier, _release_info = bootstrap_telemetry(
            name,
            environ=environ,
            strict_otel=strict,
            suppress_probes=False,
            log_level=log_level,
            clear_root_handlers=True,
            extra_sensitive_keys=extra_keys,
            default_instance_id=_PROCESS_INSTANCE_ID,
        )
        if active_settings is None:
            return cls(None, on_sigterm=on_sigterm)
        try:
            providers = configure_telemetry(active_settings, set_global=True)
        except Exception as exc:  # noqa: BLE001
            if strict:
                raise
            from warnings import warn

            warn(str(exc), RuntimeWarning, stacklevel=2)
            return cls(None, on_sigterm=on_sigterm)
        atexit.register(providers.shutdown)
        return cls(providers, on_sigterm=on_sigterm)


def current_request_id() -> str | None:
    """Return the active request ID bound to the current execution context."""
    return _current_request_id()


@contextmanager
def bind_log_context(**fields: Any) -> Iterator[dict[str, Any]]:
    """Bind structured context fields onto JSON logs, OTLP logs, and request correlation."""
    with _bind_log_context(**fields) as bound:
        yield bound


def redact(
    value: str | BaseException,
    *,
    extra_secrets: Collection[str] = (),
) -> str:
    """Redact credentials, URL passwords, tokens, emails, and init-cached secret values."""
    return redact_value(value, extra_secrets=extra_secrets)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "Telemetry",
    "bind_log_context",
    "current_request_id",
    "redact",
)
