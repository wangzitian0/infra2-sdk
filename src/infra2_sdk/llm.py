"""PydanticAI agent factory, call-site telemetry, text streaming, and one safe error type."""

from __future__ import annotations

import asyncio as _asyncio
import contextlib as _contextlib
import json as _json
import math as _math
import os as _os
import random as _random
import re as _re
import threading as _threading
import time as _time
from collections.abc import AsyncIterator as _AsyncIterator
from collections.abc import Callable as _Callable
from collections.abc import Collection as _Collection
from collections.abc import Mapping as _Mapping
from collections.abc import Sequence as _Sequence
from contextlib import asynccontextmanager as _asynccontextmanager
from typing import Any as _Any
from typing import Literal as _Literal
from typing import Self as _Self
from weakref import WeakKeyDictionary as _WeakKeyDictionary

from opentelemetry import metrics as _otel_metrics
from opentelemetry import trace as _otel_trace
from pydantic import Field as _Field
from pydantic import field_validator as _field_validator
from pydantic import model_validator as _model_validator

from infra2_sdk._core import (
    TRANSIENT_HTTP_STATUSES as _TRANSIENT_HTTP_STATUSES,
)
from infra2_sdk._core import (
    ContractModel as _ContractModel,
)
from infra2_sdk._core import (
    is_transient_http_transport_error as _is_transient_http_transport_error,
)
from infra2_sdk._core import (
    merged_log_context as _merged_log_context,
)
from infra2_sdk._core import (
    require_optional as _require_optional,
)
from infra2_sdk._core import (
    shared_env_contract as _shared_env_contract,
)
from infra2_sdk._core import (
    validate_http_url as _validate_http_url,
)
from infra2_sdk._core import (
    validate_positive_float as _validate_positive_float,
)
from infra2_sdk.http import create_async_http_client as _create_async_http_client
from infra2_sdk.telemetry import bind_log_context as _bind_log_context

_PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "zai": "https://api.z.ai/api/coding/paas/v4",
    "openrouter": "https://openrouter.ai/api/v1",
}
_TERMINAL_PROVIDER_CODES: frozenset[str] = frozenset(
    {"1113", *(str(code) for code in range(1308, 1322))}
)
_ROLES = ("large", "small", "multimodal")

_CALL_SITE_RE = _re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_SAFE_TOKEN_RE = _re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
#: The wait before a retry when the provider gives none: it doubles for each attempt.
_INITIAL_RETRY_DELAY = 0.5
#: The longest wait before a retry. A provider that asks for more gets no retry.
_MAX_RETRY_DELAY = 8.0

_GUARDED_MODEL_CLS: type[_Any] | None = None
_HIST_LOCK = _threading.Lock()
_DURATION_HISTOGRAMS: _WeakKeyDictionary[_Any, _Any] = _WeakKeyDictionary()


def _validate_call_site(call_site: str) -> str:
    if not isinstance(call_site, str) or not _CALL_SITE_RE.fullmatch(call_site):
        raise ValueError("call_site must match ^[a-z][a-z0-9_.-]{1,63}$")
    return call_site


def _safe_token(raw: _Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return text if _SAFE_TOKEN_RE.fullmatch(text) else "redacted"


def _extract_provider_code(exc: BaseException) -> str | None:
    direct = getattr(exc, "provider_error_code", None) or getattr(exc, "code", None)
    if direct is not None:
        return _safe_token(direct)
    body = getattr(exc, "body", None)
    if isinstance(body, str):
        with _contextlib.suppress(ValueError):
            body = _json.loads(body)
    if isinstance(body, _Mapping):
        if (code := body.get("code")) is not None:
            return _safe_token(code)
        err = body.get("error")
        if isinstance(err, _Mapping) and (code := err.get("code")) is not None:
            return _safe_token(code)
    return None


class LlmError(Exception):
    """A failed request to the LLM provider. Each field is safe to log.

    The SDK raises it in place of the exception of the provider library, of the HTTP
    transport, or of other code in the model request. The message holds the class name
    of that exception, the HTTP status and the provider code only.
    """

    def __init__(
        self,
        message: str,
        *,
        model_name: str,
        status_code: int | None = None,
        provider_code: str | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.model_name = model_name
        self.status_code = status_code
        self.provider_code = provider_code
        self.retryable = retryable
        self.retry_after = retry_after


def _retryable_provider_classes() -> tuple[type[BaseException], ...]:
    """The provider exception classes that a later attempt can fix."""
    from pydantic_ai.exceptions import (
        ModelConnectionError,
        ModelOverloadedError,
        ModelRateLimitError,
        ModelRequestTimeout,
        ModelServerError,
        ModelTimeoutError,
        ModelUnavailableError,
    )

    return (
        ModelConnectionError,
        ModelOverloadedError,
        ModelRateLimitError,
        ModelRequestTimeout,
        ModelServerError,
        ModelTimeoutError,
        ModelUnavailableError,
    )


def _is_retryable_llm_error(
    exc: BaseException,
    *,
    retryable_classes: tuple[type[BaseException], ...] = (),
    terminal_codes: _Collection[str] = _TERMINAL_PROVIDER_CODES,
) -> bool:
    code = _extract_provider_code(exc)
    if code is not None and code in terminal_codes:
        return False
    if getattr(exc, "provider_retry_hint", None) is False:
        return False
    if code in {"1302", "1305"}:
        return True
    raw_status = getattr(exc, "status_code", None)
    if type(raw_status) is int and (
        raw_status in _TRANSIENT_HTTP_STATUSES or raw_status in {500, 529}
    ):
        return True
    if isinstance(exc, retryable_classes):
        return True
    return _is_transient_http_transport_error(exc)


def _retry_after_seconds(exc: BaseException) -> float | None:
    raw = getattr(exc, "retry_after", None)
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return float(raw) if _math.isfinite(raw) and raw >= 0 else None


def _to_llm_error(
    exc: BaseException,
    *,
    model_name: str,
    retryable_classes: tuple[type[BaseException], ...] = (),
) -> LlmError:
    """Build the safe error for ``exc``. It reads attributes of ``exc`` only."""
    raw_status = getattr(exc, "status_code", None)
    status_code = raw_status if type(raw_status) is int else None
    provider_code = _extract_provider_code(exc)
    message = (
        f"{type(exc).__name__} (http={status_code if status_code is not None else 'none'}, "
        f"provider_code={provider_code or 'none'})"
    )
    return LlmError(
        message,
        model_name=model_name,
        status_code=status_code,
        provider_code=provider_code,
        retryable=_is_retryable_llm_error(exc, retryable_classes=retryable_classes),
        retry_after=_retry_after_seconds(exc),
    )


def _passes_unchanged(exc: Exception, model_api_error: type[BaseException]) -> bool:
    """True for ``LlmError`` and for an exception of pydantic_ai that is not a provider error.

    The agent uses these exceptions for its own control: a usage limit, a retry of the
    model, an output that it cannot read.
    """
    if isinstance(exc, LlmError):
        return True
    owner = type(exc).__module__.split(".", 1)[0]
    return owner == "pydantic_ai" and not isinstance(exc, model_api_error)


def _is_provider_failure(exc: Exception, model_api_error: type[BaseException]) -> bool:
    """True for an exception of the provider library or of the HTTP client."""
    if isinstance(exc, model_api_error):
        return True
    return type(exc).__module__.split(".", 1)[0] in {"httpx", "httpcore", "openai"}


def _retry_delay(error: LlmError, attempt: int, max_attempts: int) -> float | None:
    """The wait before the next attempt, or None when ``error`` gets no other attempt."""
    if not error.retryable or attempt >= max_attempts:
        return None
    if error.retry_after is not None:
        return error.retry_after if error.retry_after <= _MAX_RETRY_DELAY else None
    backoff = min(_INITIAL_RETRY_DELAY * 2 ** (attempt - 1), _MAX_RETRY_DELAY)
    return backoff * (1 - _random.random() / 2)


class LlmSettings(_ContractModel):
    """Typed LLM provider, credentials, and model names derived from ``shared_env.yaml``."""

    provider: str
    api_key: str = _Field(repr=False)
    base_url: str | None = None
    large_model: str = ""
    small_model: str = ""
    multimodal_model: str = ""

    @_model_validator(mode="after")
    def _validate_settings(self) -> LlmSettings:
        prov = self.provider.strip().lower()
        if not prov:
            raise ValueError("LLM provider must be non-empty")
        if prov not in {"openai", "openai-compatible", "openrouter", "zai"}:
            raise ValueError(f"unsupported LLM provider: {prov!r}")
        object.__setattr__(self, "provider", prov)
        if not self.api_key.strip():
            raise ValueError(f"LlmSettings.api_key is required for provider {prov!r}")
        resolved_base = (
            self.base_url.strip()
            if isinstance(self.base_url, str) and self.base_url.strip()
            else _PROVIDER_DEFAULT_BASE_URLS.get(prov)
        )
        if prov == "openai-compatible" and resolved_base is None:
            raise ValueError("LLM_BASE_URL is required for provider 'openai-compatible'")
        if resolved_base is not None:
            _validate_http_url(resolved_base, label="base_url")
        object.__setattr__(self, "base_url", resolved_base)
        for role in _ROLES:
            rf = f"{role}_model"
            object.__setattr__(self, rf, str(getattr(self, rf) or "").strip())
        return self

    def role_model(self, role: _Literal["large", "small", "multimodal"]) -> str:
        """Return configured model identifier for ``role``, failing fast if blank."""
        if role not in _ROLES:
            raise ValueError(f"unknown model role: {role!r}")
        chosen = str(getattr(self, f"{role}_model") or "").strip()
        if not chosen:
            raise ValueError(f"LLM_{role.upper()}_MODEL is required for role {role!r}")
        return chosen

    @classmethod
    def from_env(cls, environ: _Mapping[str, str] | None = None, **overrides: _Any) -> LlmSettings:
        """Build ``LlmSettings`` strictly from canonical ``shared_env.yaml`` LLM variables."""
        env = _os.environ if environ is None else environ
        llm_keys = {str(e["name"]) for e in _shared_env_contract()["groups"]["llm"]}
        attr_to_key = {k.removeprefix("LLM_").lower(): k for k in llm_keys}
        if "provider" in attr_to_key and not (
            overrides.get("provider") or (env.get(attr_to_key["provider"]) or "").strip()
        ):
            raise ValueError(f"{attr_to_key['provider']} is required")
        if "api_key" in attr_to_key and not (
            overrides.get("api_key") or (env.get(attr_to_key["api_key"]) or "").strip()
        ):
            raise ValueError(f"{attr_to_key['api_key']} is required")
        values: dict[str, _Any] = {}
        for attr, key in attr_to_key.items():
            if attr in overrides and overrides[attr] is not None:
                continue
            raw = env.get(key)
            if isinstance(raw, str) and raw.strip():
                values[attr] = raw.strip()
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)


class DecodingSpec(_ContractModel):
    """Versioned decoding parameters mapped onto PydanticAI ModelSettings."""

    decoding_version: str = "v1"
    thinking: bool | _Literal["minimal", "low", "medium", "high", "xhigh"] | None = None
    temperature: float | None = _Field(default=None, ge=0.0)
    top_p: float | None = _Field(default=None, ge=0.0, le=1.0)
    seed: int | None = None
    max_tokens: int | None = _Field(default=None, ge=1)
    timeout: float | None = _Field(default=None, gt=0.0)

    @_field_validator("seed", "max_tokens", "temperature", "top_p", "timeout", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value: _Any) -> _Any:
        if isinstance(value, bool):
            raise ValueError("boolean values are not valid numeric decoding settings")
        return value

    @_model_validator(mode="after")
    def _validate_decoding(self) -> DecodingSpec:
        if not self.decoding_version.strip():
            raise ValueError("decoding_version must be non-empty")
        if (self.max_tokens is not None and type(self.max_tokens) is not int) or (
            self.seed is not None and type(self.seed) is not int
        ):
            raise ValueError("seed and max_tokens must be integers")
        for label in ("temperature", "top_p", "timeout"):
            val = getattr(self, label)
            if val is not None and not _math.isfinite(float(val)):
                raise ValueError(f"{label} must be finite")
        return self

    def _to_model_settings(self) -> dict[str, _Any]:
        keys = ("thinking", "temperature", "top_p", "seed", "max_tokens", "timeout")
        return {k: v for k in keys if (v := getattr(self, k)) is not None}


def _llm_context_attrs(call_site: str, decoding_version: str) -> dict[str, _Any]:
    ctx_extras = {
        k: v
        for k, v in _merged_log_context().items()
        if k.startswith(("infra.llm.", "code.")) and isinstance(v, (str, int, float, bool))
    }
    return {
        **ctx_extras,
        "infra.llm.call_site": call_site,
        "infra.llm.decoding_version": decoding_version,
    }


def _stamp_current_span(attrs: _Mapping[str, _Any], *, agent_call_site: str | None = None) -> None:
    span = _otel_trace.get_current_span()
    if span is not None and span.is_recording():
        span.set_attributes(dict(attrs))
        if agent_call_site and getattr(span, "name", "").startswith("invoke_agent"):
            span.update_name(f"invoke_agent {agent_call_site}")


def _record_llm_duration(duration_seconds: float, attrs: _Mapping[str, str]) -> None:
    provider = _otel_metrics.get_meter_provider()
    with _HIST_LOCK:
        hist = _DURATION_HISTOGRAMS.get(provider)
        if hist is None:
            hist = _otel_metrics.get_meter("infra2_sdk.llm").create_histogram(
                "gen_ai.client.operation.duration",
                unit="s",
                description="Duration of LLM client operations",
            )
            with _contextlib.suppress(TypeError):
                _DURATION_HISTOGRAMS[provider] = hist
    hist.record(duration_seconds, attributes=dict(attrs))


class _ClientLease:
    """Reference-counted lifecycle manager for SDK-owned ``AsyncOpenAI`` HTTP clients."""

    def __init__(self, oai_client: _Any, factory: _Callable[[], _Any]) -> None:
        self._oai_client = oai_client
        self._factory = factory
        self._holders = 0
        self._closing: set[int] = set()
        self._lock = _threading.Lock()

    async def __aenter__(self) -> _Self:
        with self._lock:
            cur = getattr(self._oai_client, "_client", None)
            if cur is None or getattr(cur, "is_closed", False) or id(cur) in self._closing:
                self._oai_client._client = self._factory()
            self._holders += 1
        return self

    async def __aexit__(self, *_exc: object) -> None:
        to_close: _Any = None
        with self._lock:
            if self._holders > 0:
                self._holders -= 1
            if self._holders == 0:
                cur = getattr(self._oai_client, "_client", None)
                if (
                    cur is not None
                    and not getattr(cur, "is_closed", True)
                    and id(cur) not in self._closing
                ):
                    self._closing.add(id(cur))
                    to_close = cur
        if to_close is not None:
            try:
                await to_close.aclose()
            finally:
                with self._lock:
                    self._closing.discard(id(to_close))


def _build_provider_model(
    cfg: LlmSettings,
    model_name: str,
    *,
    model_settings: _Mapping[str, _Any] | None,
    timeout: float | None,
) -> _Any:
    openai_mod = _require_optional("openai", extra="llm")
    eff_timeout = timeout if timeout is not None else 60.0

    def _make_http() -> _Any:
        return _create_async_http_client(
            timeout=eff_timeout,
            max_attempts=1,
            propagate_trace=False,
        )

    client_kw: dict[str, _Any] = {
        "api_key": cfg.api_key,
        "max_retries": 0,
        "http_client": _make_http(),
    }
    if cfg.base_url is not None:
        client_kw["base_url"] = cfg.base_url
    oai_client = openai_mod.AsyncOpenAI(**client_kw)

    prov = cfg.provider
    if prov == "zai":
        zai_mod = _require_optional("pydantic_ai.models.zai", extra="llm")
        zai_prov = _require_optional("pydantic_ai.providers.zai", extra="llm")
        provider: _Any = zai_prov.ZaiProvider(openai_client=oai_client)
        model_cls: _Any = zai_mod.ZaiModel
    elif prov == "openai":
        oai_mod = _require_optional("pydantic_ai.models.openai", extra="llm")
        oai_prov = _require_optional("pydantic_ai.providers.openai", extra="llm")
        provider = oai_prov.OpenAIProvider(openai_client=oai_client)
        model_cls = oai_mod.OpenAIChatModel
    elif prov == "openai-compatible":
        oai_mod = _require_optional("pydantic_ai.models.openai", extra="llm")
        oc_prov = _require_optional("pydantic_ai.providers.openai_compatible", extra="llm")
        provider = oc_prov.OpenAICompatibleProvider("openai-compatible", openai_client=oai_client)
        model_cls = oai_mod.OpenAIChatModel
    elif prov == "openrouter":
        or_mod = _require_optional("pydantic_ai.models.openrouter", extra="llm")
        or_prov = _require_optional("pydantic_ai.providers.openrouter", extra="llm")
        provider = or_prov.OpenRouterProvider(openai_client=oai_client)
        model_cls = or_mod.OpenRouterModel
    else:
        raise ValueError(f"unsupported LLM provider: {prov!r}")

    ms = dict(model_settings) if model_settings else None
    model_obj = model_cls(model_name, provider=provider, settings=ms)
    model_obj._infra2_http_lease = _ClientLease(oai_client, _make_http)
    return model_obj


def _guarded_model_class() -> type[_Any]:
    global _GUARDED_MODEL_CLS
    if _GUARDED_MODEL_CLS is not None:
        return _GUARDED_MODEL_CLS
    pydantic_ai = _require_optional("pydantic_ai", extra="llm")
    pydantic_ai.BANNER_ENABLED = False
    wrapper_mod = _require_optional("pydantic_ai.models.wrapper", extra="llm")
    model_api_error = _require_optional("pydantic_ai.exceptions", extra="llm").ModelAPIError
    retryable_classes = _retryable_provider_classes()

    class _Impl(wrapper_mod.WrapperModel):  # type: ignore[misc]
        def __init__(
            self,
            wrapped: _Any,
            *,
            call_site: str,
            decoding_version: str,
            max_attempts: int,
        ) -> None:
            super().__init__(wrapped)
            self._call_site = call_site
            self._decoding_version = decoding_version
            self._max_attempts = max_attempts

        def _http_lease(self) -> _Any:
            return getattr(self.wrapped, "_infra2_http_lease", None)

        def _lease_ctx(self) -> _Any:
            lease = self._http_lease()
            return lease if lease is not None else _contextlib.nullcontext()

        def _normalize_model_settings(self, model_settings: _Any | None) -> _Any | None:
            if str(getattr(self.wrapped, "system", "")) != "zai":
                return model_settings
            wrapped_settings = getattr(self.wrapped, "settings", None)
            combined = dict(wrapped_settings) if isinstance(wrapped_settings, _Mapping) else {}
            if isinstance(model_settings, _Mapping):
                combined.update(model_settings)
            if "max_tokens" not in combined:
                return model_settings
            out = dict(model_settings) if isinstance(model_settings, _Mapping) else {}
            wrapped_eb = (
                wrapped_settings.get("extra_body")
                if isinstance(wrapped_settings, _Mapping)
                else None
            )
            call_eb = (
                model_settings.get("extra_body") if isinstance(model_settings, _Mapping) else None
            )
            eb: dict[str, _Any] = {}
            if isinstance(wrapped_eb, _Mapping):
                eb.update(wrapped_eb)
            if isinstance(call_eb, _Mapping):
                eb.update(call_eb)
            has_call_max = isinstance(model_settings, _Mapping) and "max_tokens" in model_settings
            has_call_eb_max = isinstance(call_eb, _Mapping) and "max_tokens" in call_eb
            if (has_call_max and not has_call_eb_max) or "max_tokens" not in eb:
                eb["max_tokens"] = combined["max_tokens"]
            out["extra_body"] = eb
            return out

        async def __aenter__(self) -> _Self:
            await super().__aenter__()
            if (lease := self._http_lease()) is not None:
                await lease.__aenter__()
            return self

        async def __aexit__(self, *args: _Any) -> _Any:
            try:
                return await super().__aexit__(*args)
            finally:
                if (lease := self._http_lease()) is not None:
                    await lease.__aexit__(*args)

        def _finish_metric(
            self,
            started: float,
            response_model: str,
            error_type: str | None,
        ) -> None:
            metric_attrs: dict[str, str] = {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": str(self.wrapped.system),
                "gen_ai.request.model": str(self.wrapped.model_name),
                "gen_ai.response.model": response_model,
                "infra.llm.call_site": self._call_site,
                "infra.llm.decoding_version": self._decoding_version,
            }
            if error_type is not None:
                metric_attrs["error.type"] = error_type
            _record_llm_duration(
                max(_time.perf_counter() - started, 0.0),
                metric_attrs,
            )

        @_asynccontextmanager
        async def _guarded_span(
            self,
            model_box: list[str],
            caller_active: list[bool] | None = None,
        ) -> _AsyncIterator[None]:
            """Record one attempt. Replace a failure of the request with ``LlmError``.

            ``caller_active`` is true while the consumer of a stream runs: an exception
            that is not of the provider then comes from that consumer and passes.
            """
            attrs = _llm_context_attrs(self._call_site, self._decoding_version)
            _stamp_current_span(attrs)
            started = _time.perf_counter()
            error_type: str | None = None
            with _bind_log_context(**attrs):
                try:
                    yield
                except BaseException as exc:
                    error_type = type(exc).__name__
                    if not isinstance(exc, Exception) or _passes_unchanged(exc, model_api_error):
                        raise
                    if (
                        caller_active
                        and caller_active[0]
                        and not _is_provider_failure(exc, model_api_error)
                    ):
                        raise
                    error = _to_llm_error(
                        exc, model_name=model_box[0], retryable_classes=retryable_classes
                    )
                    # The traceback shows where the failure started. The message of the
                    # original exception can hold a secret or content: it is not kept.
                    raise error.with_traceback(exc.__traceback__) from None
                finally:
                    self._finish_metric(started, model_box[0], error_type)

        async def request(
            self,
            messages: list[_Any],
            model_settings: _Any | None,
            model_request_parameters: _Any,
        ) -> _Any:
            norm_settings = self._normalize_model_settings(model_settings)
            send = super().request
            attempt = 1
            while True:
                model_box = [str(self.wrapped.model_name)]
                try:
                    async with self._guarded_span(model_box), self._lease_ctx():
                        response = await send(messages, norm_settings, model_request_parameters)
                        model_box[0] = str(getattr(response, "model_name", None) or model_box[0])
                        return response
                except LlmError as error:
                    if (delay := _retry_delay(error, attempt, self._max_attempts)) is None:
                        raise
                await _asyncio.sleep(delay)
                attempt += 1

        @_asynccontextmanager
        async def request_stream(
            self,
            messages: list[_Any],
            model_settings: _Any | None,
            model_request_parameters: _Any,
            run_context: _Any | None = None,
        ) -> _AsyncIterator[_Any]:
            """Open the stream. A failure before the stream opens gets the next attempt."""
            norm_settings = self._normalize_model_settings(model_settings)
            open_stream = super().request_stream
            attempt = 1
            while True:
                model_box = [str(self.wrapped.model_name)]
                caller_active = [False]
                opened = False
                try:
                    async with (
                        self._guarded_span(model_box, caller_active),
                        self._lease_ctx(),
                        open_stream(
                            messages, norm_settings, model_request_parameters, run_context
                        ) as stream,
                    ):
                        caller_active[0] = opened = True
                        try:
                            yield stream
                            caller_active[0] = False
                        finally:
                            model_box[0] = str(getattr(stream, "model_name", None) or model_box[0])
                    return
                except LlmError as error:
                    if opened:
                        raise
                    if (delay := _retry_delay(error, attempt, self._max_attempts)) is None:
                        raise
                await _asyncio.sleep(delay)
                attempt += 1

    _Impl.__name__ = "_GuardedLlmModel"
    _Impl.__qualname__ = "_GuardedLlmModel"
    _GUARDED_MODEL_CLS = _Impl
    return _GUARDED_MODEL_CLS


def create_llm_agent(
    call_site: str,
    *,
    role: _Literal["large", "small", "multimodal"] = "small",
    settings: LlmSettings | None = None,
    model: _Any | None = None,
    decoding: DecodingSpec | None = None,
    max_attempts: int = 3,
    model_settings: _Mapping[str, _Any] | None = None,
    capabilities: _Sequence[_Any] = (),
    **agent_kwargs: _Any,
) -> _Any:
    """Build a ``pydantic_ai.Agent`` whose model requests have telemetry, retries and ``LlmError``.

    A failed model request is tried ``max_attempts`` times when a later attempt can fix
    it. It then raises ``LlmError``. Pass ``usage_limits`` to ``agent.run``.
    """
    pydantic_ai = _require_optional("pydantic_ai", extra="llm")
    validated_site = _validate_call_site(call_site)
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be an integer of 1 or more")

    needs_cfg = settings is not None or isinstance(model, (str, type(None)))
    cfg = settings or (LlmSettings.from_env() if needs_cfg else None)
    eff_dec = decoding.decoding_version if decoding is not None else "default"
    merged = {
        **(decoding._to_model_settings() if decoding is not None else {}),
        **(dict(model_settings) if model_settings is not None else {}),
    } or None

    guarded_cls = _guarded_model_class()
    timeout_val: float | None = None
    if merged and (raw_timeout := merged.get("timeout")) is not None:
        timeout_val = _validate_positive_float(raw_timeout, label="timeout")

    def _wrap(spec: _Any) -> _Any:
        if isinstance(spec, guarded_cls):
            return spec
        if spec is None:
            eff_cfg = cfg or LlmSettings.from_env()
            base = _build_provider_model(
                eff_cfg,
                eff_cfg.role_model(role),
                model_settings=merged,
                timeout=timeout_val,
            )
        elif isinstance(spec, str):
            eff_cfg = cfg or LlmSettings.from_env()
            base = _build_provider_model(
                eff_cfg,
                spec,
                model_settings=merged,
                timeout=timeout_val,
            )
        else:
            base = spec
        return guarded_cls(
            base, call_site=validated_site, decoding_version=eff_dec, max_attempts=max_attempts
        )

    guarded_primary = _wrap(model)

    inst_mod = _require_optional("pydantic_ai.models.instrumented", extra="llm")
    isettings = inst_mod.InstrumentationSettings(
        include_content=False,
        include_binary_content=False,
        include_model_request_parameters=False,
        use_aggregated_usage_attribute_names=True,
    )
    cap_mod = _require_optional("pydantic_ai.capabilities", extra="llm")

    class _InfraLlmCapability(cap_mod.AbstractCapability):  # type: ignore[misc]
        def get_wrapper_model(self, candidate: _Any) -> _Any | None:
            return candidate if isinstance(candidate, guarded_cls) else _wrap(candidate)

        async def wrap_run(self, _ctx: _Any, *, handler: _Any) -> _Any:
            attrs = _llm_context_attrs(validated_site, eff_dec)
            _stamp_current_span(attrs, agent_call_site=validated_site)
            with _bind_log_context(**attrs):
                return await handler()

    caps: list[_Any] = [
        cap_mod.Instrumentation(isettings),
        _InfraLlmCapability(),
    ]
    caps.extend(capabilities)

    kw = dict(agent_kwargs)
    kw.setdefault("name", validated_site)
    if merged is not None and "model_settings" not in kw:
        kw["model_settings"] = merged
    return pydantic_ai.Agent(guarded_primary, capabilities=caps, **kw)


async def stream_text(
    agent: _Any,
    user_prompt: _Any,
    *,
    usage_limits: _Any | None = None,
    usage_out: dict[str, int] | None = None,
    **run_kwargs: _Any,
) -> _AsyncIterator[str]:
    """Stream text deltas from an agent via a bounded single-producer queue with safe cancel."""
    queue: _asyncio.Queue[tuple[str, _Any]] = _asyncio.Queue(maxsize=1)

    async def _produce() -> None:
        try:
            stream_kw = dict(run_kwargs)
            if usage_limits is not None:
                stream_kw["usage_limits"] = usage_limits
            async with agent.run_stream(user_prompt, **stream_kw) as result:
                async for delta in result.stream_text(delta=True):
                    if delta:
                        await queue.put(("delta", str(delta)))
                if usage_out is not None:
                    raw_usage = result.usage
                    usage_out["input_tokens"] = int(getattr(raw_usage, "input_tokens", 0) or 0)
                    usage_out["output_tokens"] = int(getattr(raw_usage, "output_tokens", 0) or 0)
            await queue.put(("done", None))
        except _asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            await queue.put(("error", exc))

    producer = _asyncio.create_task(_produce())
    try:
        while True:
            kind, payload = await queue.get()
            if kind == "delta":
                yield str(payload)
            elif kind == "done":
                return
            elif kind == "error":
                raise payload
    finally:
        if not producer.done():
            producer.cancel()
        with _contextlib.suppress(_asyncio.CancelledError):
            await producer


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "DecodingSpec",
    "LlmError",
    "LlmSettings",
    "create_llm_agent",
    "stream_text",
)
