"""PydanticAI agent factory, explicit call-site telemetry, SSE streaming, and error scrubbing."""

from __future__ import annotations

import asyncio as _asyncio
import contextlib as _contextlib
import dataclasses as _dataclasses
import json as _json
import math as _math
import os as _os
import re as _re
import sys as _sys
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
    redact_value as _redact_value,
)
from infra2_sdk._core import (
    require_optional as _require_optional,
)
from infra2_sdk._core import (
    sanitize_headers as _sanitize_headers,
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
_PASSTHROUGH_PA_EXC_NAMES = (
    "UsageLimitExceeded",
    "ConcurrencyLimitExceeded",
    "UserError",
    "UnexpectedModelBehavior",
    "RunCancelled",
    "SuspendedResponseExpired",
    "ModelRetry",
    "RetryModelRequest",
    "ApprovalRequired",
    "CallDeferred",
    "SkipModelRequest",
    "SkipToolExecution",
    "SkipToolValidation",
    "ToolFailed",
    "ToolFailedError",
    "ToolRetryError",
    "FallbackExceptionGroup",
)

_GUARDED_MODEL_CLS: type[_Any] | None = None
_CONFIGURED_AGENT_CLS: type[_Any] | None = None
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


def _is_retryable_llm_error(
    exc: BaseException,
    *,
    terminal_codes: _Collection[str] = _TERMINAL_PROVIDER_CODES,
) -> bool:
    code = _extract_provider_code(exc)
    if code is not None and code in terminal_codes:
        return False
    if code in {"1302", "1305"}:
        return True
    raw_status = getattr(exc, "status_code", None)
    if type(raw_status) is int and (
        raw_status in _TRANSIENT_HTTP_STATUSES or raw_status in {500, 529}
    ):
        return True
    pa_exc = _sys.modules.get("pydantic_ai.exceptions")
    for name in (
        "ModelRequestTimeout",
        "ModelTimeoutError",
        "ModelConnectionError",
        "ModelServerError",
        "ModelUnavailableError",
        "ModelOverloadedError",
        "ModelRateLimitError",
    ):
        cls = getattr(pa_exc, name, None) if pa_exc is not None else None
        if cls is not None and isinstance(exc, cls):
            return True
    return _is_transient_http_transport_error(exc)


def _is_passthrough_exception(exc: Exception, pa_exc: _Any) -> bool:
    if type(exc).__module__.startswith("vcr."):
        return True
    if isinstance(exc, RuntimeError) and "model requests are not allowed" in str(exc).lower():
        return True
    for name in _PASSTHROUGH_PA_EXC_NAMES:
        cls = getattr(pa_exc, name, None)
        if cls is not None and isinstance(exc, cls):
            return True
    return False


def _is_upstream_llm_error(exc: Exception, pa_exc: _Any) -> bool:
    model_api_err = getattr(pa_exc, "ModelAPIError", None) if pa_exc is not None else None
    if model_api_err is not None and isinstance(exc, model_api_err):
        return True
    return type(exc).__module__.startswith(("httpx", "httpcore", "openai"))


def _redact_llm_error(exc: BaseException, *, model_name: str = "unknown") -> Exception:
    raw_status = getattr(exc, "status_code", None)
    status_code = raw_status if type(raw_status) is int else None
    provider_code = _extract_provider_code(exc)
    cls_label = type(exc).__name__
    summary = (
        f"{cls_label} (http={status_code if status_code is not None else 'none'}, "
        f"provider_code={provider_code or 'none'})"
    )
    pa_exc = _sys.modules.get("pydantic_ai.exceptions")
    model_api_err = getattr(pa_exc, "ModelAPIError", None) if pa_exc is not None else None
    if model_api_err is not None and isinstance(exc, model_api_err):
        safe_type = _safe_token(getattr(exc, "provider_error_type", None))
        retry_after = getattr(exc, "retry_after", None)
        in_stream = bool(getattr(exc, "in_stream", False))
        if isinstance(exc, pa_exc.ModelHTTPError):
            raw_hdrs = getattr(exc, "headers", None)
            safe_hdrs = _sanitize_headers(raw_hdrs) if isinstance(raw_hdrs, _Mapping) else None
            return type(exc)(
                status_code=exc.status_code,
                model_name=exc.model_name,
                body=summary,
                headers=safe_hdrs,
                provider_error_code=provider_code,
                provider_error_type=safe_type,
                retry_after=retry_after,
                in_stream=in_stream,
            )
        if isinstance(exc, pa_exc.ModelRequestTimeout):
            return pa_exc.ModelRequestTimeout(exc.model_name, exc.timeout, setting=exc.setting)
        if isinstance(exc, pa_exc.ModelConnectionError):
            return type(exc)(
                exc.model_name,
                summary,
                phase=exc.phase,
                body=None,
                provider_error_code=provider_code,
                provider_error_type=safe_type,
                retry_after=retry_after,
                in_stream=in_stream,
            )
        return type(exc)(
            exc.model_name,
            summary,
            body=None,
            provider_error_code=provider_code,
            provider_error_type=safe_type,
            retry_after=retry_after,
            in_stream=in_stream,
        )
    if pa_exc is not None and _is_retryable_llm_error(exc):
        is_timeout = isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__
        target_cls = (
            getattr(pa_exc, "ModelTimeoutError", None)
            if is_timeout
            else getattr(pa_exc, "ModelConnectionError", None)
        )
        if target_cls is not None:
            return target_cls(model_name, _redact_value(summary), provider_error_code=provider_code)
    return RuntimeError(_redact_value(summary))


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
    wrapper_mod = _require_optional("pydantic_ai.models.wrapper", extra="llm")
    pa_exc = _require_optional("pydantic_ai.exceptions", extra="llm")

    class _Impl(wrapper_mod.WrapperModel):  # type: ignore[misc]
        def __init__(
            self,
            wrapped: _Any,
            *,
            call_site: str,
            decoding_version: str,
        ) -> None:
            super().__init__(wrapped)
            self._call_site = call_site
            self._decoding_version = decoding_version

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
            attrs = _llm_context_attrs(self._call_site, self._decoding_version)
            _stamp_current_span(attrs)
            started = _time.perf_counter()
            error_type: str | None = None
            with _bind_log_context(**attrs):
                try:
                    yield
                except BaseException as exc:
                    if not isinstance(exc, Exception) or _is_passthrough_exception(exc, pa_exc):
                        error_type = type(exc).__name__
                        raise
                    if (
                        caller_active
                        and caller_active[0]
                        and not _is_upstream_llm_error(exc, pa_exc)
                    ):
                        error_type = type(exc).__name__
                        raise
                    scrubbed = _redact_llm_error(exc, model_name=model_box[0])
                    error_type = type(scrubbed).__name__
                    raise scrubbed from None
                finally:
                    self._finish_metric(started, model_box[0], error_type)

        async def request(
            self,
            messages: list[_Any],
            model_settings: _Any | None,
            model_request_parameters: _Any,
        ) -> _Any:
            model_box = [str(self.wrapped.model_name)]
            norm_settings = self._normalize_model_settings(model_settings)
            async with self._guarded_span(model_box), self._lease_ctx():
                response = await super().request(messages, norm_settings, model_request_parameters)
                model_box[0] = str(getattr(response, "model_name", None) or model_box[0])
                return response

        @_asynccontextmanager
        async def request_stream(
            self,
            messages: list[_Any],
            model_settings: _Any | None,
            model_request_parameters: _Any,
            run_context: _Any | None = None,
        ) -> _AsyncIterator[_Any]:
            model_box = [str(self.wrapped.model_name)]
            caller_active = [False]
            norm_settings = self._normalize_model_settings(model_settings)
            async with (
                self._guarded_span(model_box, caller_active),
                self._lease_ctx(),
                super().request_stream(
                    messages, norm_settings, model_request_parameters, run_context
                ) as stream,
            ):
                caller_active[0] = True
                try:
                    yield stream
                    caller_active[0] = False
                finally:
                    model_box[0] = str(getattr(stream, "model_name", None) or model_box[0])

    _Impl.__name__ = "_GuardedLlmModel"
    _Impl.__qualname__ = "_GuardedLlmModel"
    _GUARDED_MODEL_CLS = _Impl
    return _GUARDED_MODEL_CLS


def _configured_agent_class() -> type[_Any]:
    global _CONFIGURED_AGENT_CLS
    if _CONFIGURED_AGENT_CLS is not None:
        return _CONFIGURED_AGENT_CLS
    pydantic_ai = _require_optional("pydantic_ai", extra="llm")

    @_dataclasses.dataclass(init=False)
    class _ConfiguredAgent(pydantic_ai.Agent):  # type: ignore[misc]
        _default_usage_limits: _Any = _dataclasses.field(default=None, init=False, repr=False)

        def __init__(self, *args: _Any, **kwargs: _Any) -> None:
            limits = kwargs.pop("_default_usage_limits", None)
            super().__init__(*args, **kwargs)
            self._default_usage_limits = limits

        def iter(self, *args: _Any, usage_limits: _Any | None = None, **kwargs: _Any) -> _Any:
            eff_limits = self._default_usage_limits if usage_limits is None else usage_limits
            return super().iter(*args, usage_limits=eff_limits, **kwargs)

    _ConfiguredAgent.__name__ = "_ConfiguredAgent"
    _ConfiguredAgent.__qualname__ = "_ConfiguredAgent"
    _CONFIGURED_AGENT_CLS = _ConfiguredAgent
    return _CONFIGURED_AGENT_CLS


def create_llm_agent(
    call_site: str,
    *,
    role: _Literal["large", "small", "multimodal"] = "small",
    settings: LlmSettings | None = None,
    model: _Any | None = None,
    decoding: DecodingSpec | None = None,
    usage_limits: _Any | None = None,
    max_attempts: int = 3,
    model_settings: _Mapping[str, _Any] | None = None,
    capabilities: _Sequence[_Any] = (),
    **agent_kwargs: _Any,
) -> _Any:
    """Build a guarded ``pydantic_ai.Agent`` from canonical ``LlmSettings`` and OTel defaults."""
    pydantic_ai = _require_optional("pydantic_ai", extra="llm")
    pydantic_ai.BANNER_ENABLED = False
    validated_site = _validate_call_site(call_site)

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
        return guarded_cls(base, call_site=validated_site, decoding_version=eff_dec)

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
        cap_mod.RetryOnModelErrors(
            max_attempts=max_attempts,
            initial_delay=0.5,
            max_delay=8.0,
            retry_on=_is_retryable_llm_error,
        ),
    ]
    caps.extend(capabilities)

    kw = dict(agent_kwargs)
    kw.setdefault("name", validated_site)
    if merged is not None and "model_settings" not in kw:
        kw["model_settings"] = merged
    if usage_limits is not None:
        agent_cls = _configured_agent_class()
        kw["_default_usage_limits"] = usage_limits
    else:
        agent_cls = pydantic_ai.Agent
    return agent_cls(guarded_primary, capabilities=caps, **kw)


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
    pa_exc = _sys.modules.get("pydantic_ai.exceptions")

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
        except Exception as exc:  # noqa: BLE001
            out_exc = exc if _is_passthrough_exception(exc, pa_exc) else _redact_llm_error(exc)
            await queue.put(("error", out_exc))
        except BaseException as exc:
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
    "LlmSettings",
    "create_llm_agent",
    "stream_text",
)
