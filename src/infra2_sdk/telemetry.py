"""Process telemetry from the standard OpenTelemetry variables, log context, and redaction."""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from typing import Any, Self

from infra2_sdk import _core, _telemetry_runtime
from infra2_sdk.config import EnvironmentManifest, _redaction_keys


class Telemetry:
    """The telemetry of a process. As a context manager, it ends a worker cleanly.

    ``with Telemetry.init("worker"):`` sends the buffered telemetry at the end of the
    block. In the main thread, SIGTERM calls ``on_sigterm`` once, ends the block and exits
    with code 143. OpenTelemetry shuts down its providers when the process exits.
    """

    def __init__(self, *, enabled: bool, on_sigterm: Callable[[], Any] | None = None) -> None:
        self._enabled = enabled
        self._on_sigterm = on_sigterm
        self._previous_handler: Any = None
        self._handles_sigterm = False
        self._stopping = False

    @classmethod
    def init(
        cls,
        name: str,
        *,
        manifest: EnvironmentManifest | None = None,
        log_level: int | None = logging.INFO,
        on_sigterm: Callable[[], Any] | None = None,
    ) -> Self:
        """Start the redaction, the JSON logs and the OpenTelemetry export of this process.

        The standard OpenTelemetry variables configure the export. Without an OTLP
        endpoint, nothing is exported. A provider that the application set stays. Use the
        ``opentelemetry`` API for spans and metrics. ``log_level=None`` leaves the logging
        configuration as it is. ``manifest`` names the variables to redact: the value of
        each is hidden in log text.
        """
        sensitive, declared = _redaction_keys(manifest) if manifest is not None else ((), ())
        enabled = _telemetry_runtime.start_process(
            name, sensitive_keys=sensitive, declared_keys=declared, log_level=log_level
        )
        return cls(enabled=enabled, on_sigterm=on_sigterm)

    @property
    def enabled(self) -> bool:
        """True when this process exports telemetry."""
        return self._enabled

    def force_flush(self, timeout_millis: int = 5_000) -> bool:
        """Send the buffered spans, metrics and logs. False when they are not sent in time."""
        return _telemetry_runtime.flush_pipeline(timeout_millis / 1000)

    def __enter__(self) -> Self:
        self._stopping = False
        if threading.current_thread() is threading.main_thread():
            self._previous_handler = signal.signal(signal.SIGTERM, self._handle_sigterm)
            self._handles_sigterm = True
        return self

    def _handle_sigterm(self, signum: int, _frame: Any) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self._on_sigterm is not None:
            self._on_sigterm()
        raise SystemExit(128 + signum)

    def __exit__(self, *_exc: object) -> bool:
        # A second SIGTERM must not stop the flush.
        self._stopping = True
        try:
            self.force_flush()
        finally:
            if self._handles_sigterm:
                signal.signal(signal.SIGTERM, self._previous_handler)
                self._handles_sigterm = False
        return False


def current_request_id() -> str | None:
    """Return the active request ID bound to the current execution context."""
    return _core.current_request_id()


@contextmanager
def bind_log_context(**fields: Any) -> Iterator[dict[str, Any]]:
    """Bind structured context fields onto JSON logs, OTLP logs, and request correlation."""
    with _core.bind_log_context(**fields) as bound:
        yield bound


def redact(value: str | BaseException, *, extra_secrets: Collection[str] = ()) -> str:
    """Redact credentials, URL passwords, tokens, emails, and init-cached secret values."""
    return _core.redact_value(value, extra_secrets=extra_secrets)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "Telemetry",
    "bind_log_context",
    "current_request_id",
    "redact",
)
