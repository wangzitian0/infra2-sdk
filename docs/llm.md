# `infra2_sdk.llm`

An App calls an LLM through a standard `pydantic_ai.Agent` that has call-site telemetry,
retries, and provider errors without provider text. Install the `llm` extra.

**Not here:** calls to services that are not LLM providers (`http`), the setup of logs and OTLP (`telemetry`).

## Public names

| Name | What it gives |
|---|---|
| `LlmSettings` | `provider`, `api_key`, `base_url`, `large_model`, `small_model`, `multimodal_model`; `from_env()` reads `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_LARGE_MODEL`, `LLM_SMALL_MODEL`, `LLM_MULTIMODAL_MODEL` |
| `DecodingSpec` | `decoding_version`, `thinking`, `temperature`, `top_p`, `seed`, `max_tokens`, `timeout` |
| `create_llm_agent(call_site, *, role="small", settings=None, model=None, decoding=None, max_attempts=1, model_settings=None, capabilities=(), **agent_kwargs)` | A `pydantic_ai.Agent` |
| `LlmStandIn(recordings=None, *, upstream_url=None, upstream_api_key=None, rewrite=False, ignore_fields=(), ignore_patterns=(), answer=None, api_key=None, host="127.0.0.1", port=0, environ=None)` | One local OpenAI-compatible stand-in with three modes (fixed answer, recordings, scripted replies): `base_url`, `port`, `served`, `recorded`, `missed`, `held`, `received`, `requests`, `checks`, `unused()`, `says(...)`, `on_request(...)`, `clear_replies()`, `StreamBreak`, `Reply`, `hold(count=1)`, `release()`, `reset()`, `start()`, `serve_forever()`, `close()` |
| `stream_text(agent, prompt, *, usage_limits=None, usage_out=None, part_separator="", **run_kwargs)` | An async iterator of each text delta when it arrives, across tool calls |

## Settings

- `provider` is `openai`, `openai-compatible`, `openrouter` or `zai`. The SDK holds no URL of
  a provider: with no `base_url` (`LLM_BASE_URL`), the provider of `pydantic_ai` uses its own,
  and `openai-compatible` needs one. That of `zai` is the general API
  `https://api.z.ai/api/paas/v4`: an App on the GLM Coding Plan sets
  `https://api.z.ai/api/coding/paas/v4`.
- `api_key` must be printable ASCII with no space; `repr()`, `to_dict()`, `model_dump()` and
  `model_dump_json()` hide it (`to_dict(reveal_secrets=True)` shows it).
- `role_model("small")` gives the model of a role and names the missing variable when it is
  blank.

## The agent

- `call_site` (for example `orders.summary`) matches `^[a-z][a-z0-9_.-]{1,63}$`. It names the
  agent, the `invoke_agent` span, and the `infra.llm.call_site` attribute on spans, logs and
  the metric `gen_ai.client.operation.duration`. `decoding.decoding_version` goes on them too.
- Spans hold no prompt and no answer.
- The App sets the timeout of a request, with `DecodingSpec.timeout` or
  `model_settings={"timeout": ...}`; with none, that of `pydantic_ai` applies (600 s to read).
  Z.AI gets only `max_tokens`.
- A request is sent once. With `max_attempts` above 1, `pydantic_ai` tries a transient error
  again, `max_attempts` times in total, with a backoff from 0.5 s to 8 s. A provider wait of up
  to 8 s is used; a longer wait raises the error at once.
  `isinstance(error, pydantic_ai.capabilities.TRANSIENT_MODEL_ERRORS)` tells which errors are
  transient; an error event in a stream is not.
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

`stream_text()` streams each text delta through `agent.run_stream_events()` when it arrives,
including text emitted before and after multi-turn tool calls. Structured `output_type` values
(non-text output schemas) raise `UserError` instead of yielding an empty reply. If an output
validator or `TextOutput` processor rejects streamed text (`ModelRetry`, `ToolRetryError`, or
`ValidationError`), `stream_text()` raises `UnexpectedModelBehavior` rather than retrying and
appending the replacement text onto the rejected deltas. Pass `part_separator` (default `""`)
to insert a separator before the first non-empty text of each subsequent text part (for
example `"\n\n"`). One task owns the run, so another task can read or close the iterator. Pass
it to `service.sse_response()`: a failure before the first delta is an HTTP 503 answer with no
stream.

## Unit tests without HTTP (`TestModel`)

For unit tests that do not need to exercise HTTP serialization or client retries, pass
`pydantic_ai.models.test.TestModel` directly to `create_llm_agent`:

```python
from pydantic import BaseModel
from pydantic_ai.models.test import TestModel

from infra2_sdk.llm import create_llm_agent


class Summary(BaseModel):
    headline: str


agent = create_llm_agent(
    "orders.summary",
    model=TestModel(custom_output_args={"headline": "ok"}),
    output_type=Summary,
)
result = agent.run_sync("summarize order 1")
assert result.output == Summary(headline="ok")
```

## Fake model server (fixed, replay, scripted)

`LlmStandIn` is the single HTTP model stand-in shared by `infra2_sdk.llm` and
`infra2_sdk.testkit` (`python -m infra2_sdk.testkit serve llm`). Set `LLM_BASE_URL` of the App
to `LlmStandIn.base_url`. The App runs unchanged, with its own HTTP client, request
shaping and response parsing. It supports three modes:

1. **Fixed answer** (`answer=...` / `TESTKIT_LLM_ANSWER`): answers every valid request with the
   given text (or, when the request offers tools, as the arguments of the first tool call).
2. **Recordings directory** (`recordings=...` / `TESTKIT_LLM_RECORDINGS`): serves recorded
   answers (and records missing ones when `upstream_url` is given). A request with no matching
   recording answers HTTP 400 (`standin_miss`), never a made-up answer
   ([Record and replay](#record-and-replay)).
3. **Scripted replies** (Python methods and HTTP `/control/*` endpoints): tests register
   substring rules with `says(text_in_the_prompt, reply, tool_calls=..., once=False)` (text and
   JSON replies always stay assistant text content even when the request offers `tools`, unlike
   fixed `answer=`; pass `once=True` to consume a rule on its first match; pass
   `LlmStandIn.StreamBreak(text="", error="...")` as `reply` to emit a partial SSE delta
   and an error event without `[DONE]`). For dynamic routing, register
   `on_request(handler)` receiving `(prompt, pictures, body)` where `pictures` holds decoded
   `bytes` from `image_url` data URLs and `body` is a deep copy; return `None` to fall through
   to `says()` rules, recordings, or `answer=`, a string/JSON value for text,
   `LlmStandIn.Reply(text=..., tool_calls=..., status=..., error=...)` for tool calls or
   non-2xx HTTP errors, or `LlmStandIn.StreamBreak(...)` for a mid-stream SSE error.
   Handler exceptions or invalid returns answer HTTP 500 (`standin_handler_error`) and increment
   `missed`. Use `clear_replies()` to clear `says()` rules and the `on_request` handler without
   wiping request logs, `hold(count=1)` / `release()` for in-flight holds, `received` /
   `requests` to inspect requests (including extracted `prompt` and `pictures`), and `reset()`
   to clear everything.

With neither `answer=` nor `recordings=`, a request that no rule and no handler answers gets
HTTP 400 (`standin_miss`).
A client can catch that error and go on, so a test also asserts `missed == 0`: it counts each
request that got an error status.
It does not start when `ENVIRONMENT` is a deployed tier (`preview`, `staging`, `production`).

Requests matching `model == "testkit-check"` bypass holds and are isolated under `GET /checks`
so template health checks never pollute test assertions. When `api_key=...` is set (as in
`testkit` via `TESTKIT_LLM_API_KEY`), requests must send `Authorization: Bearer <api_key>`, a
path ending in `/chat/completions`, a `model`, and a non-empty `messages` list; refused requests
are logged under `received["refused"]`.

### HTTP inspection and control endpoints

| Request | What it does |
|---|---|
| `GET /stats` | `{"served", "recorded", "missed", "unused"}` |
| `GET /received` | `{"accepted": [{"path", "body", "prompt", "pictures"}], "refused": [{"path", "why"}]}` |
| `GET /requests` | `{"requests": [...], "held": <int>, "hold_remaining": <int>}` |
| `GET /checks` | Isolated `testkit-check` requests |
| `POST /control/says` | Body: `{"match": "<substring>", "reply": <str\|obj\|list>, "once": false}` or `{"match": "...", "tool_calls": [{"name": "...", "arguments": ...}], "once": false}` |
| `POST /control/clear_replies` | Clears scripted rules and the `on_request` handler while keeping request logs |
| `POST /control/hold` | Body: `{"count": 1}` — holds the next `count` non-check requests until release |
| `POST /control/release` | Releases all held requests and clears remaining hold count |
| `POST /control/reset` | Clears scripted rules, request logs, checks, holds, and counters |

## Record and replay

A model answer is recorded once with a provider and replayed with none. Point `LLM_BASE_URL` of
the App at the server (`http://127.0.0.1:8081/v1`) and use the App once; then start the replay
and use it again. The first command reads the provider key from `LLM_API_KEY`.

```bash
# Record what is missing.
python -m infra2_sdk.llm replay --recordings tests/recordings --upstream https://api.z.ai/api/paas/v4
# Replay (CI, local): no key and no provider.
python -m infra2_sdk.llm replay --recordings tests/recordings
```

The server listens on `127.0.0.1:8081`; `--host` and `--port` change it. For an App in a
container, use `--host 0.0.0.0` on a network that you trust: a recording server spends the
provider key on each request that reaches it.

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

Where no platform and no Python package exist, the image of the testkit replays a directory of
recordings: `TESTKIT_LLM_RECORDINGS=tests/recordings python -m infra2_sdk.testkit up llm`
([testkit.md](testkit.md)).
