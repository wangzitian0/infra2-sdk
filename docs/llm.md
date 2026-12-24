# `infra2_sdk.llm`

An App calls an LLM through a standard `pydantic_ai.Agent` that has call-site telemetry,
retries, and provider errors without provider text. Install the `llm` extra.

**Not here:** calls to services that are not LLM providers (`http`), the setup of logs and OTLP (`telemetry`).

## Public names

| Name | What it gives |
|---|---|
| `LlmSettings` | `provider`, `api_key`, `base_url`, `large_model`, `small_model`, `multimodal_model`; `from_env()` reads `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_LARGE_MODEL`, `LLM_SMALL_MODEL`, `LLM_MULTIMODAL_MODEL` |
| `DecodingSpec` | `decoding_version`, `thinking`, `temperature`, `top_p`, `seed`, `max_tokens`, `timeout` |
| `create_llm_agent(call_site, *, role="small", settings=None, model=None, decoding=None, max_attempts=3, model_settings=None, capabilities=(), **agent_kwargs)` | A `pydantic_ai.Agent` |
| `LlmReplayServer(recordings, *, upstream_url=None, upstream_api_key=None, rewrite=False, ignore_fields=(), ignore_patterns=(), host="127.0.0.1", port=0, environ=None)` | A local provider that replays recorded answers: `base_url`, `served`, `recorded`, `missed`, `unused()`, `start()`, `serve_forever()`, `close()` |
| `stream_text(agent, prompt, *, usage_limits=None, usage_out=None, **run_kwargs)` | An async iterator of each text delta when it arrives |

## Settings

- `provider` is `openai`, `openai-compatible`, `openrouter` or `zai`. `zai` and `openrouter`
  have a default `base_url`; `openai-compatible` needs one.
- `api_key` must be printable ASCII with no space; `repr()`, `to_dict()`, `model_dump()` and
  `model_dump_json()` hide it (`to_dict(reveal_secrets=True)` shows it).
- `role_model("small")` gives the model of a role and names the missing variable when it is
  blank.

## The agent

- `call_site` (for example `orders.summary`) matches `^[a-z][a-z0-9_.-]{1,63}$`. It names the
  agent, the `invoke_agent` span, and the `infra.llm.call_site` attribute on spans, logs and
  the metric `gen_ai.client.operation.duration`. `decoding.decoding_version` goes on them too.
- Spans hold no prompt and no answer.
- A request waits 60 s by default; `DecodingSpec.timeout` changes it. Z.AI gets only
  `max_tokens`.
- `pydantic_ai` tries a transient error again, `max_attempts` times in total, with a backoff
  from 0.5 s to 8 s. A provider wait of up to 8 s is used; a longer wait raises the error at
  once. `isinstance(error, pydantic_ai.capabilities.TRANSIENT_MODEL_ERRORS)` tells which errors
  are transient; an error event in a stream is not.
- Use one agent for each call site, in one event loop: its requests share connections. Use
  `async with agent:` for an agent that lives for one call.
- `FallbackModel` is refused, because it keeps provider text where the SDK cannot remove it.
  Use the `ModelFallback` capability.
- Pass `usage_limits` to `agent.run()` or to `stream_text()`.

## Errors

- A failed request raises the provider error class of `pydantic_ai` (`ModelAPIError` and its
  subclasses). Before scrubbing raw provider text, the SDK extracts structured metadata onto
  the exception (`provider_error_code`, `provider_error_type`, `response_sha256`,
  `response_byte_length`); the message is the class name, the HTTP status and the provider code,
  for example `ModelHTTPError (http=500, provider_code=redacted)`.
- Each other exception passes unchanged, also through `stream_text()`: `UsageLimitExceeded`,
  `UnexpectedModelBehavior`, a `ValidationError` of a malformed answer, an exception of the App
  or of a tool. It can hold text of the model or of the provider, and `telemetry.redact()`
  does not remove that text: show its class name only.

## Streams

`stream_text()` gives each delta when it arrives; one task owns the run, so another task can
read or close the iterator. Pass it to `service.sse_response()`: a failure before the first
delta is an HTTP 503 answer with no stream.

## Replay recorded answers

Set `LLM_BASE_URL` of the App to `LlmReplayServer.base_url`. The App runs unchanged, with its
own HTTP client, request shaping and response parsing. The SDK gives the mechanism; the App
chooses the recordings and what varies.

```bash
# Replay (CI, local, compose): no key, no network.
python -m infra2_sdk.llm replay --recordings tests/recordings --port 8081
# Record what is missing (LLM_API_KEY holds the provider key).
python -m infra2_sdk.llm replay --recordings tests/recordings --upstream https://api.z.ai/api/paas/v4
```

- A recording is one JSON file, named by a digest of the request path and body. The request
  headers are never stored, and the provider key is masked in a body.
- The match is exact. `--ignore-field` drops a top-level key of the body and `--ignore-pattern`
  masks a regular expression in each string: name only what changes from run to run. A changed
  prompt is a miss until it is recorded again (`--rewrite` records existing ones again).
- A miss answers 400 and says which recording is closest and where it differs first. An App can
  catch a provider error and go on, so a test also asserts `missed == 0`: it counts each request
  that got no answer of the model, also an unreadable recording and a failed upstream
  (`GET /stats` gives `served`, `recorded`, `missed` and `unused`).
- While it records, an event stream (`text/event-stream`) reaches the client part by part, as
  the upstream sends it, so the per-part timeout of a client does not end a long answer. The
  end mark is sent when the recording is written. A client that leaves does not stop the
  recording: the upstream is still read to its end.
- The query of a request is part of the match. An answer that ends early is not recorded. A
  JSON answer is then a 502; a stream that has started is a closed connection with no end of
  body, and the reason is on the standard error of the server.
- It does not start when `ENVIRONMENT` is a deployed tier (`preview`, `staging`, `production`).
- An upstream error passes through and is not recorded.
