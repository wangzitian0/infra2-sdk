"""PydanticAI agent factory: settings, call-site telemetry, safe provider errors, text streams."""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import json
import math
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any, Literal
from weakref import WeakKeyDictionary

from opentelemetry import metrics, trace
from pydantic import Field, field_validator, model_validator

from infra2_sdk._core import (
    ContractModel,
    merged_log_context,
    require_optional,
    sanitize_headers,
    shared_env_contract,
    validate_http_url,
    validate_positive_float,
)
from infra2_sdk._llm_replay import LlmReplayServer
from infra2_sdk.telemetry import bind_log_context

_PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "zai": "https://api.z.ai/api/coding/paas/v4",
    "openrouter": "https://openrouter.ai/api/v1",
}
_ROLES = ("large", "small", "multimodal")
_REQUEST_TIMEOUT_SECONDS = 60.0

_CALL_SITE_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_HEADER_TOKEN_RE = re.compile(r"^[\x21-\x7e]+$")
#: The attributes of a provider error that hold a short code and no free text.
_CODE_ATTRIBUTES = frozenset(
    {"provider_error_code", "provider_error_type", "phase", "setting", "response_sha256"}
)

_HIST_LOCK = threading.Lock()
_DURATION_HISTOGRAMS: WeakKeyDictionary[Any, Any] = WeakKeyDictionary()


class LlmSettings(ContractModel):
    """Typed LLM provider, credentials, and model names derived from ``shared_env.yaml``."""

    provider: str
    api_key: str = Field(repr=False)
    base_url: str | None = None
    large_model: str = ""
    small_model: str = ""
    multimodal_model: str = ""

    @model_validator(mode="after")
    def _validate_settings(self) -> LlmSettings:
        prov = self.provider.strip().lower()
        if not prov:
            raise ValueError("LLM provider must be non-empty")
        if prov not in {"openai", "openai-compatible", "openrouter", "zai"}:
            raise ValueError(f"unsupported LLM provider: {prov!r}")
        object.__setattr__(self, "provider", prov)
        if not self.api_key.strip():
            raise ValueError(f"LlmSettings.api_key is required for provider {prov!r}")
        # The error of a header that cannot be encoded holds the header, with the key in it.
        if not _HEADER_TOKEN_RE.fullmatch(self.api_key):
            raise ValueError("LLM api_key must be printable ASCII with no space")
        resolved_base = (
            self.base_url.strip()
            if isinstance(self.base_url, str) and self.base_url.strip()
            else _PROVIDER_DEFAULT_BASE_URLS.get(prov)
        )
        if prov == "openai-compatible" and resolved_base is None:
            raise ValueError("LLM_BASE_URL is required for provider 'openai-compatible'")
        if resolved_base is not None:
            validate_http_url(resolved_base, label="base_url")
        object.__setattr__(self, "base_url", resolved_base)
        for role in _ROLES:
            rf = f"{role}_model"
            object.__setattr__(self, rf, str(getattr(self, rf) or "").strip())
        return self

    def role_model(self, role: Literal["large", "small", "multimodal"]) -> str:
        """Return configured model identifier for ``role``, failing fast if blank."""
        if role not in _ROLES:
            raise ValueError(f"unknown model role: {role!r}")
        chosen = str(getattr(self, f"{role}_model") or "").strip()
        if not chosen:
            raise ValueError(f"LLM_{role.upper()}_MODEL is required for role {role!r}")
        return chosen

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **overrides: Any) -> LlmSettings:
        """Build ``LlmSettings`` strictly from canonical ``shared_env.yaml`` LLM variables."""
        env = os.environ if environ is None else environ
        llm_keys = {str(e["name"]) for e in shared_env_contract()["groups"]["llm"]}
        attr_to_key = {k.removeprefix("LLM_").lower(): k for k in llm_keys}
        if "provider" in attr_to_key and not (
            overrides.get("provider") or (env.get(attr_to_key["provider"]) or "").strip()
        ):
            raise ValueError(f"{attr_to_key['provider']} is required")
        if "api_key" in attr_to_key and not (
            overrides.get("api_key") or (env.get(attr_to_key["api_key"]) or "").strip()
        ):
            raise ValueError(f"{attr_to_key['api_key']} is required")
        values: dict[str, Any] = {}
        for attr, key in attr_to_key.items():
            if attr in overrides and overrides[attr] is not None:
                continue
            raw = env.get(key)
            if isinstance(raw, str) and raw.strip():
                values[attr] = raw.strip()
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)


class DecodingSpec(ContractModel):
    """Versioned decoding parameters mapped onto PydanticAI ModelSettings."""

    decoding_version: str = "v1"
    thinking: bool | Literal["minimal", "low", "medium", "high", "xhigh"] | None = None
    temperature: float | None = Field(default=None, ge=0.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    seed: int | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    timeout: float | None = Field(default=None, gt=0.0)

    @field_validator("seed", "max_tokens", "temperature", "top_p", "timeout", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("boolean values are not valid numeric decoding settings")
        return value

    @model_validator(mode="after")
    def _validate_decoding(self) -> DecodingSpec:
        if not self.decoding_version.strip():
            raise ValueError("decoding_version must be non-empty")
        if (self.max_tokens is not None and type(self.max_tokens) is not int) or (
            self.seed is not None and type(self.seed) is not int
        ):
            raise ValueError("seed and max_tokens must be integers")
        for label in ("temperature", "top_p", "timeout"):
            val = getattr(self, label)
            if val is not None and not math.isfinite(float(val)):
                raise ValueError(f"{label} must be finite")
        return self


def _decoding_model_settings(decoding: DecodingSpec) -> dict[str, Any]:
    keys = ("thinking", "temperature", "top_p", "seed", "max_tokens", "timeout")
    return {k: v for k in keys if (v := getattr(decoding, k)) is not None}


def _safe_code(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    return text if _SAFE_CODE_RE.fullmatch(text) else "redacted"


def _canonical_body_bytes(raw_body: Any) -> bytes | None:
    if isinstance(raw_body, bytes):
        return raw_body
    if isinstance(raw_body, str):
        return raw_body.encode("utf-8")
    if isinstance(raw_body, Mapping | list):
        return json.dumps(raw_body, ensure_ascii=False).encode("utf-8")
    return None


def _extract_body_error_codes(raw_body: Any) -> tuple[Any, Any]:
    parsed: Any = raw_body
    if isinstance(raw_body, bytes | str):
        text = (
            raw_body.decode("utf-8", errors="ignore") if isinstance(raw_body, bytes) else raw_body
        )
        try:
            parsed = json.loads(text)
        except ValueError:
            return None, None
    if not isinstance(parsed, Mapping):
        return None, None
    err = parsed.get("error")
    if isinstance(err, Mapping):
        return err.get("code", parsed.get("code")), err.get("type", parsed.get("type"))
    return parsed.get("code"), parsed.get("type")


def _scrub_provider_error(error: Any) -> None:
    """Remove the text of the provider from a pydantic_ai provider error, in place.

    The message of a provider error holds the response body, and a body can repeat the
    prompt. The error keeps its class, so the retry and the fallback of pydantic_ai select
    it as before. Numbers, the model name, short error codes, and non-secret response
    digest/length metadata stay, and headers lose each credential. The message becomes a safe
    message. Each other value becomes None.
    """
    status = getattr(error, "status_code", None)
    raw_body = getattr(error, "body", None)
    raw_bytes = _canonical_body_bytes(raw_body)
    body_code, body_type = _extract_body_error_codes(raw_body)
    code = _safe_code(getattr(error, "provider_error_code", None)) or _safe_code(body_code)
    err_type = _safe_code(getattr(error, "provider_error_type", None)) or _safe_code(body_type)
    response_sha256 = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes is not None else None
    response_byte_length = len(raw_bytes) if raw_bytes is not None else None
    message = (
        f"{type(error).__name__} (http={'none' if status is None else status}, "
        f"provider_code={code or 'none'})"
    )
    for name, value in list(vars(error).items()):
        if value is None or isinstance(value, int | float) or name == "model_name":
            continue
        if name in _CODE_ATTRIBUTES:
            safe: Any = _safe_code(value)
        elif name == "headers" and isinstance(value, Mapping):
            safe = sanitize_headers(value)
        else:
            safe = message if name == "message" else None
        setattr(error, name, safe)
    if code is not None or hasattr(error, "provider_error_code"):
        error.provider_error_code = code
    if err_type is not None or hasattr(error, "provider_error_type"):
        error.provider_error_type = err_type
    if response_sha256 is not None:
        error.response_sha256 = response_sha256
    if response_byte_length is not None:
        error.response_byte_length = response_byte_length
    if hasattr(error, "__notes__"):
        del error.__notes__
    error.args = (message,)
    # The exception of the HTTP library holds the same body.
    error.__cause__ = error.__context__ = None


def _llm_context_attrs(call_site: str, decoding_version: str) -> dict[str, Any]:
    ctx_extras = {
        k: v
        for k, v in merged_log_context().items()
        if k.startswith(("infra.llm.", "code.")) and isinstance(v, (str, int, float, bool))
    }
    return {
        **ctx_extras,
        "infra.llm.call_site": call_site,
        "infra.llm.decoding_version": decoding_version,
    }


def _stamp_current_span(attrs: Mapping[str, Any], *, agent_call_site: str | None = None) -> None:
    span = trace.get_current_span()
    if span is not None and span.is_recording():
        span.set_attributes(dict(attrs))
        if agent_call_site and getattr(span, "name", "").startswith("invoke_agent"):
            span.update_name(f"invoke_agent {agent_call_site}")


def _record_llm_duration(duration_seconds: float, attrs: Mapping[str, str]) -> None:
    provider = metrics.get_meter_provider()
    with _HIST_LOCK:
        hist = _DURATION_HISTOGRAMS.get(provider)
        if hist is None:
            hist = metrics.get_meter("infra2_sdk.llm").create_histogram(
                "gen_ai.client.operation.duration",
                unit="s",
                description="Duration of LLM client operations",
            )
            with suppress(TypeError):
                _DURATION_HISTOGRAMS[provider] = hist
    hist.record(duration_seconds, attributes=dict(attrs))


def _build_provider_model(cfg: LlmSettings, model_name: str, settings: Mapping[str, Any]) -> Any:
    """Build the pydantic_ai model. Its provider owns the HTTP client."""
    account: dict[str, Any] = {"api_key": cfg.api_key, "base_url": cfg.base_url}
    request: Any = {"timeout": _REQUEST_TIMEOUT_SECONDS, **settings}
    if cfg.provider == "zai":
        from pydantic_ai.models.zai import ZaiModel
        from pydantic_ai.providers.zai import ZaiProvider

        # Z.AI reads `max_tokens`, not the `max_completion_tokens` of OpenAI.
        profile: Any = {"openai_chat_supports_max_completion_tokens": False}
        return ZaiModel(
            model_name, provider=ZaiProvider(**account), profile=profile, settings=request
        )
    if cfg.provider == "openrouter":
        from pydantic_ai.models.openrouter import OpenRouterModel
        from pydantic_ai.providers.openrouter import OpenRouterProvider

        return OpenRouterModel(model_name, provider=OpenRouterProvider(**account), settings=request)
    from pydantic_ai.models.openai import OpenAIChatModel

    if cfg.provider == "openai":
        from pydantic_ai.providers.openai import OpenAIProvider

        provider: Any = OpenAIProvider(**account)
    else:
        from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider(cfg.provider, **account)
    return OpenAIChatModel(model_name, provider=provider, settings=request)


@functools.cache
def _call_site_model_class() -> type[Any]:
    """The wrapper around the model of one request attempt. It needs the ``llm`` extra."""
    import pydantic_ai
    from pydantic_ai.exceptions import ModelAPIError
    from pydantic_ai.models.fallback import FallbackModel
    from pydantic_ai.models.wrapper import WrapperModel

    pydantic_ai.BANNER_ENABLED = False

    def _refuse_fallback_model(model: Any) -> None:
        while isinstance(model, WrapperModel):
            model = model.wrapped
        if isinstance(model, FallbackModel):
            # It records the error of each of its models, with the provider text, out of reach.
            raise ValueError("use the pydantic_ai ModelFallback capability, not FallbackModel")

    class _CallSiteModel(WrapperModel):
        def __init__(self, wrapped: Any, *, call_site: str, decoding_version: str) -> None:
            _refuse_fallback_model(wrapped)
            super().__init__(wrapped)
            self._call_site = call_site
            self._decoding_version = decoding_version

        @contextmanager
        def _attempt(self) -> Iterator[dict[str, str]]:
            """Record one attempt, and remove the provider text from a provider error."""
            request_model = str(self.wrapped.model_name)
            metric = {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": str(self.wrapped.system),
                "gen_ai.request.model": request_model,
                "gen_ai.response.model": request_model,
                "infra.llm.call_site": self._call_site,
                "infra.llm.decoding_version": self._decoding_version,
            }
            attrs = _llm_context_attrs(self._call_site, self._decoding_version)
            _stamp_current_span(attrs)
            started = time.perf_counter()
            try:
                with bind_log_context(**attrs):
                    yield metric
            except BaseException as error:
                metric["error.type"] = type(error).__name__
                if isinstance(error, ModelAPIError):
                    _scrub_provider_error(error)
                raise
            finally:
                _record_llm_duration(time.perf_counter() - started, metric)

        async def count_tokens(self, *args: Any, **kwargs: Any) -> Any:
            try:
                return await super().count_tokens(*args, **kwargs)
            except ModelAPIError as error:
                _scrub_provider_error(error)
                raise

        async def request(self, *args: Any, **kwargs: Any) -> Any:
            with self._attempt() as metric:
                response = await super().request(*args, **kwargs)
                if response.model_name:
                    metric["gen_ai.response.model"] = str(response.model_name)
                return response

        @asynccontextmanager
        async def request_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            with self._attempt() as metric:
                async with super().request_stream(*args, **kwargs) as stream:
                    try:
                        yield stream
                    finally:
                        if stream.model_name:
                            metric["gen_ai.response.model"] = str(stream.model_name)

    return _CallSiteModel


def create_llm_agent(
    call_site: str,
    *,
    role: Literal["large", "small", "multimodal"] = "small",
    settings: LlmSettings | None = None,
    model: Any | None = None,
    decoding: DecodingSpec | None = None,
    max_attempts: int = 3,
    model_settings: Mapping[str, Any] | None = None,
    capabilities: Sequence[Any] = (),
    **agent_kwargs: Any,
) -> Any:
    """Build a ``pydantic_ai.Agent`` with call-site telemetry, retries and safe provider errors.

    A failed request raises the error class of pydantic_ai, for example
    ``ModelRateLimitError``, with no text of the provider. Each exception that is not a
    ``ModelAPIError`` passes unchanged. It can hold text of the model or of the provider, for
    example ``UnexpectedModelBehavior``. ``RetryOnModelErrors`` sends a request that failed
    with a transient error again, ``max_attempts`` times in total.

    Build one agent for each call site and use it again in one event loop: its requests share
    connections. To use a second model after a failure, add the ``ModelFallback`` capability.
    For an agent that lives for one call, use ``async with agent:``, which closes them.
    Pass ``usage_limits`` to ``agent.run``.
    """
    pydantic_ai = require_optional("pydantic_ai", extra="llm")
    if not isinstance(call_site, str) or not _CALL_SITE_RE.fullmatch(call_site):
        raise ValueError("call_site must match ^[a-z][a-z0-9_.-]{1,63}$")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be an integer of 1 or more")
    from pydantic_ai import capabilities as native
    from pydantic_ai.models.instrumented import InstrumentationSettings

    decoding_version = decoding.decoding_version if decoding is not None else "default"
    merged = {
        **(_decoding_model_settings(decoding) if decoding is not None else {}),
        **(model_settings or {}),
    }
    if merged.get("timeout") is not None:
        validate_positive_float(merged["timeout"], label="timeout")
    if model is None or isinstance(model, str):
        cfg = settings or LlmSettings.from_env()
        model = _build_provider_model(cfg, model or cfg.role_model(role), merged)
    model_class = _call_site_model_class()

    class _CallSite(native.AbstractCapability):  # type: ignore[misc]
        def get_wrapper_model(self, model: Any) -> Any:
            # pydantic_ai calls this for each attempt, also for `model=` of one run.
            return model_class(model, call_site=call_site, decoding_version=decoding_version)

        async def wrap_run(self, _ctx: Any, *, handler: Any) -> Any:
            attrs = _llm_context_attrs(call_site, decoding_version)
            _stamp_current_span(attrs, agent_call_site=call_site)
            with bind_log_context(**attrs):
                return await handler()

    instrumentation = InstrumentationSettings(
        include_content=False,
        include_binary_content=False,
        include_model_request_parameters=False,
        use_aggregated_usage_attribute_names=True,
    )
    agent_kwargs.setdefault("name", call_site)
    if merged:
        agent_kwargs.setdefault("model_settings", merged)
    return pydantic_ai.Agent(
        model,
        # pydantic_ai puts `Instrumentation` outermost: its spans see the safe error.
        capabilities=[
            native.Instrumentation(instrumentation),
            _CallSite(),
            native.RetryOnModelErrors(max_attempts=max_attempts, initial_delay=0.5, max_delay=8.0),
            *capabilities,
        ],
        **agent_kwargs,
    )


def _require_text_output_schema(agent: Any, run_output_type: Any) -> None:
    from pydantic_ai.exceptions import UserError

    if hasattr(agent, "_prepare_output_schema"):
        schema = agent._prepare_output_schema(run_output_type)
    else:
        from pydantic_ai._output import OutputSchema

        effective = agent.output_type if run_output_type is None else run_output_type
        schema = OutputSchema.build(effective)
    if schema.mode != "text":
        raise UserError("stream_text() can only be used with text responses")


def _stream_output_guard() -> Any:
    from pydantic import ValidationError
    from pydantic_ai import capabilities as native
    from pydantic_ai.exceptions import ModelRetry, ToolRetryError, UnexpectedModelBehavior

    class _StreamOutputGuard(native.AbstractCapability):  # type: ignore[misc]
        async def wrap_output_process(
            self, _ctx: Any, *, output_context: Any, output: Any, handler: Any
        ) -> Any:
            try:
                return await handler(output)
            except (ModelRetry, ToolRetryError, ValidationError) as error:
                raise UnexpectedModelBehavior(
                    "Output validation failed during streaming, and retries are not supported "
                    "in `stream_text()`"
                ) from error

    return _StreamOutputGuard()


async def stream_text(
    agent: Any,
    user_prompt: Any,
    *,
    usage_limits: Any | None = None,
    usage_out: dict[str, int] | None = None,
    part_separator: str = "",
    **run_kwargs: Any,
) -> AsyncIterator[str]:
    """Stream each text delta of an agent across tool calls when it arrives.

    Uses ``agent.run_stream_events`` so text emitted before a tool call does not end the
    stream before the follow-up answer. Only text output schemas are supported: a structured
    ``output_type`` raises ``UserError``. If an output validator or ``TextOutput`` processor
    rejects streamed text, ``UnexpectedModelBehavior`` is raised instead of retrying and
    appending replacement text. When ``part_separator`` is non-empty, it is prepended to the
    first non-empty text of each later text part. One task owns the run, so another task can
    read or close this iterator, as a web framework does. A failure of the run is raised
    unchanged.
    """
    _require_text_output_schema(agent, run_kwargs.get("output_type"))
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1)
    if usage_limits is not None:
        run_kwargs["usage_limits"] = usage_limits
    run_capabilities = run_kwargs.get("capabilities")
    run_kwargs["capabilities"] = (
        (*run_capabilities, _stream_output_guard())
        if run_capabilities is not None
        else (_stream_output_guard(),)
    )

    async def _produce() -> None:
        try:
            from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta
            from pydantic_ai.run import AgentRunResultEvent

            said = False
            apart = False
            async with agent.run_stream_events(user_prompt, **run_kwargs) as events:
                async for event in events:
                    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                        apart = said
                        if event.part.content:
                            chunk = (
                                f"{part_separator}{event.part.content}"
                                if (apart and part_separator)
                                else event.part.content
                            )
                            await queue.put(("delta", chunk))
                            said = True
                            apart = False
                    elif isinstance(event, PartDeltaEvent) and isinstance(
                        event.delta, TextPartDelta
                    ):
                        if event.delta.content_delta:
                            chunk = (
                                f"{part_separator}{event.delta.content_delta}"
                                if (apart and part_separator)
                                else event.delta.content_delta
                            )
                            await queue.put(("delta", chunk))
                            said = True
                            apart = False
                    elif isinstance(event, AgentRunResultEvent) and usage_out is not None:
                        u = event.result.usage
                        usage_out["input_tokens"] = int(u.input_tokens or 0)
                        usage_out["output_tokens"] = int(u.output_tokens or 0)
            await queue.put(("done", None))
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001
            await queue.put(("error", error))

    producer = asyncio.create_task(_produce())
    try:
        while True:
            kind, payload = await queue.get()
            if kind == "delta":
                yield payload
            elif kind == "done":
                return
            else:
                raise payload
    finally:
        producer.cancel()
        with suppress(asyncio.CancelledError):
            await producer


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.llm")
    commands = parser.add_subparsers(dest="command")
    replay = commands.add_parser(
        "replay", help="serve recorded model answers; record the missing ones with --upstream"
    )
    replay.add_argument("--recordings", required=True, help="directory of the recordings")
    replay.add_argument("--host", default="127.0.0.1")
    replay.add_argument("--port", type=int, default=8081)
    replay.add_argument(
        "--upstream", help="provider base URL to record from; the key is read from LLM_API_KEY"
    )
    replay.add_argument("--rewrite", action="store_true", help="record existing ones again")
    replay.add_argument("--ignore-field", action="append", default=[], metavar="KEY")
    replay.add_argument("--ignore-pattern", action="append", default=[], metavar="REGEX")
    args = parser.parse_args(argv)
    if args.command != "replay":
        parser.print_help()
        return 2
    try:
        server = LlmReplayServer(
            args.recordings,
            upstream_url=args.upstream,
            upstream_api_key=os.environ.get("LLM_API_KEY"),
            rewrite=args.rewrite,
            ignore_fields=args.ignore_field,
            ignore_patterns=args.ignore_pattern,
            host=args.host,
            port=args.port,
        )
    except (ValueError, OSError, re.error) as exc:
        parser.error(str(exc))
    mode = "record" if args.upstream else "replay"
    print(f"llm {mode} on {server.base_url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "DecodingSpec",
    "LlmReplayServer",
    "LlmSettings",
    "create_llm_agent",
    "stream_text",
)


if __name__ == "__main__":
    raise SystemExit(_main())
