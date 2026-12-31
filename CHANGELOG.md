# Changelog

Versions follow the [README Versions](README.md#versions) rule. Release steps are in [CONTRIBUTING.md](CONTRIBUTING.md).

## [4.19.14] - 2026-12-31

### Changed
- `canary/todo/check.py`: in deployed tiers, exclude components that cannot run or have no reader in that tier (`record and replay`, unconfigured `social sign-in` / `account mails` / `notification` / `product event` / `browser trace and event`) instead of emitting `NOT CHECKED` lines so `preview` and public-link `staging` stay green (#675, #485).
- `canary/todo/app.py`, `canary/todo/check.py`: add read-only `GET /api/canary/scheduled` so public-link acceptance checks scheduled reminder-sweep runs without direct Prefect API access (#675, #485).
- `canary/todo/journey.py`: treat HTTP 404 on `oauth_login` / `verify_email` / `reset_password` as `CANNOT TELL` when no stand-in URL is set, and add `skip_steps` (#675, #485).
- `canary/todo/components.py`, `canary/todo/canary_settings.py`, `canary/todo/reminders.py`: drop unused `LLM_LARGE_MODEL` from `model call` and default `REMINDER_SWEEP_CRON` to `* * * * *` (#675, #485).

### Fixed
- `docs/{telemetry,http,jobs,testkit}.md`, `starter/README.md`, `starter/.devcontainer/`, `devenv.Dockerfile`: clarify `telemetry.force_flush` instance method, `redis.asyncio.Redis` for Redis rate limiting, `Jobs.enqueue` flow-run ID return value, internal stand-in ports, and optional profile startup; forward port `8000`, preset `TESTKIT_*_URL` reader endpoints in `devenv.Dockerfile`, and preset `JOBS_QUEUE` and `NOTIFY_URLS` in `starter/.devcontainer/compose.yaml` (#697, #562).

## [4.19.13] - 2026-12-31

### Fixed
- `canary/todo/check.py`: stop overriding `ENVIRONMENT=local_test` when spawning `infra2_sdk.llm replay`, and report `NOT CHECKED` for `record and replay` in deployed tiers (`preview`, `staging`, `production`, `prod`, `branch-*`) without starting a replay subprocess (#688).

## [4.19.12] - 2026-12-31

### Added
- `infra2_sdk.analytics`: add `OPENPANEL_CLIENT_SECRET` (`sensitive: true`, `source: service`) to `RuntimeEnvKey`, `shared_env.yaml`, and `canary/todo/env.manifest.json`, and send `openpanel-client-secret` on server-side `track_event()` calls when configured (#691).

### Changed
- `canary/todo/ui.py`: derive browser OpenPanel `apiUrl` from any external `OPENPANEL_SCRIPT_URL` origin instead of only when `OPENPANEL_API_URL` uses hostname `openpanel`, keeping internal URLs and client secrets out of HTML (#691).
- `scripts/starter_pinned_check.sh`: re-export the temporary copy's `env.manifest.json` with the pinned release when `src/infra2_sdk/data/shared_env.yaml` has unreleased changes since the pinned tag (#691).

## [4.19.11] - 2026-12-31

### Added
- `starter/sandbox.yml`: workflow template calling `.github/workflows/sandbox.yml@v4.19.10` (#676).

### Changed
- `infra2_sdk.config`: `EnvironmentManifest.validate_offline()` now rejects fields missing `source` when `sensitive`, `required_in`, or without a default, and `from_model()` always populates `source` from `shared_env.yaml` when unset (#680).
- `starter/settings.py`, `starter/env.manifest.json`, `starter/ci.yml`: trim `starter/settings.py` to App-specific fields and overrides (`WEBHOOK_SECRET` with `source: external`), load `env.manifest.json` in `starter/app.py`, and export/check all shared groups with `source` (#680).

## [4.19.10] - 2026-12-31

### Added
- `infra2_sdk.config`: optional `source` attribute (`platform` | `generated` | `service` | `external`) on `_EnvironmentField` and `shared_env.yaml`; `--include-shared-env` now includes sensitive shared variables as `empty_ok: true` with their `source`, and `canary/todo/env.manifest.json` declares all shared groups with `source` (#680).
- `infra2_sdk.testkit sandbox`: whole-stack default when `compose.yaml` is present, `--ref`/`--prepare`/`SANDBOX_COMMIT`, container `APP_PUBLIC_URL`/`OAUTH_PUBLIC_ENDPOINT` injection, non-loopback digest-pinned Caddy TLS proxy (`tls internal`, `host-gateway` for hostname `--public-host`), `sandbox check` (runs `/app/check.py --summary` with loopback stand-in forwarders and Caddy CA trust, or `/health` + `/api/health` when absent), and digest-pinned `docker:28-cli` auto-expiry reaper container (#676).
- `.github/workflows/sandbox.yml`: `workflow_dispatch` / `workflow_call` workflow running `sandbox up --ref`, `/health` commit check, `sandbox check`, and `sandbox down` (#676).
- `starter/compose.prod.yaml`: plain-server deploy Compose file with real PostgreSQL and Redis volumes, no default passwords, optional digest-pinned Caddy TLS front (`--profile tls`), and `web/compose.yaml` overlay support (#677).
- `starter/app.py`, `starter/schema.py`, `starter/migrations/versions/0002_users.py`: mount `infra2_sdk.auth` at `/api/auth`, add authenticated `POST /api/items`, and include `redis` in health checks (#677).

### Fixed
- `scripts/app_release_tag.py`: when evaluating an in-progress caller CI run via sibling jobs, keep the verdict pending until every declared non-self job from the workflow YAML at `<sha>` appears in `/actions/runs/{run_id}/jobs`, preventing premature tagging while a `needs`-gated job is still queued (#677, 664-12).
- `starter/settings.py`, `starter/env.manifest.json`: declare `ENVIRONMENT`, `REDIS_URL`, `AUTH_TOKEN_SECRET`, `APP_PUBLIC_URL`, `NOTIFY_URLS`, `PORT`, and `FORWARDED_ALLOW_IPS` so a copy boots from manifest variables alone (#677).
- `scripts/starter_pinned_check.sh`: keep `starter/web/`, execute every `run:` step of `jobs.checks` from `starter/ci.yml`, and run `app_images.py plan` with `compose.yaml:web/compose.yaml` against the pinned release (#677).

### Changed
- `scripts/starter_web_check.sh`: remove the temporary auth/migration patching block now that `starter/` ships accounts and `POST /api/items`, keeping one OpenAPI drift counter-example (#677).
- `starter/README.md`, `starter/web/README.md`: document plain-server deployment commands, remove outdated "no Redis" claims, and convert cross-repo links to absolute GitHub URLs (#677).

### Changed

- **Canary Todo**: `canary/todo/components.py` is the single list of 17 components (steps,
  read-backs, and variables) read by `journey.py`, `check.py`, and `/api/health` verdicts (#675).
  `check.py` verifies account mails, scheduled jobs, LLM record/replay, and browser traces/events,
  prints 17 component summary lines, and exits 3 (`CANNOT TELL`) when a reader is absent.
  `/api/canary/status` drops the dead `signoz` and `authentik` entries and checks `openpanel` by
  sending one synchronous event via `track_event(..., background=False)`.
- **`testkit`**: CORS defaults on the OTLP and OpenPanel stand-ins allow `http://app:*` and
  `https://127.0.0.1:*` / `https://localhost:*` origins (#675).

## [4.19.9] - 2026-12-31

### Added

- **`testkit`**: `python -m infra2_sdk.testkit fragment --network NAME <stand-ins>` and
  `fragment-env <stand-ins>` give a platform that has only the image of an App the stand-ins of
  `testkit.yaml` (no host ports) and the variables that point at them (#675). What only the App
  knows is one env file, `/app/testkit.env`. The reader of the OTLP stand-in also serves
  `GET /records`, and the check of the App template gets `TESTKIT_OPENPANEL_URL`.
- **Canary Todo**: `python check.py <base_url>`, in the image, runs the journey and reads back what
  it left, from the stand-ins or a SigNoz-compatible query API, with one line for each thing: PASS,
  FAIL, CANNOT TELL or NOT CHECKED; `stack_check.py` calls it (#675). The journey says NOT CHECKED
  where it cannot take Google sign-in (not configured, or the real Google), and `JOURNEY_ADDRESS`
  gives the form of its account addresses.
- **`llm`, `testkit`**: record and replay of model answers is back as it was before #513 removed
  it (#674): `python -m infra2_sdk.llm replay --recordings DIR [--upstream URL] [--rewrite]
  [--ignore-field KEY] [--ignore-pattern REGEX]`; `LlmStandIn(recordings, upstream_url=...,
  upstream_api_key=..., rewrite=..., ignore_fields=..., ignore_patterns=...)` with `served`,
  `recorded` and `unused()`, all also in `GET /stats`; a miss that names the closest recording;
  a streamed answer relayed part by part while it is recorded; `testkit serve llm --recordings`
  and `TESTKIT_LLM_RECORDINGS`, also for `testkit up llm` and `testkit sandbox up`. The class name is `LlmStandIn`, the
  error types are `standin_*`.
- **`jobs`, `notify`**: `client()` returns the native Prefect client of `Jobs`, or a fresh
  `apprise.Apprise` with the channels of `Notify`.
- **`delivery`**: `python -m infra2_sdk.delivery check-tasks <file>` validates the task
  declaration file of an App.
- **`auth`**: an entry of `oauth_provider_urls` may be `(internal_url, public_url)`.
- **`auth`**: `Auth.metadata` holds the account tables, for an App's migration.

### Fixed

- **`service`**: behind a TLS proxy `serve()` reads the scheme and the client again, takes an
  import string and honours `proxy_headers`; uvicorn handles the headers (#671).
- **`service`**: the 413 of a mounted sub-app is no longer recorded as an error.
- **`testkit`**: the health check of the Prefect stand-in asks less often, to ease the SQLite
  contention behind its 503 (#664; the cause is not proven).

### Incompatible

- **`delivery.redact_value`** takes no `environ`; pass such values in `extra_secrets`.
- **`delivery.ContractModel`** is gone from that module.

## [4.19.8] - 2026-12-30

### Added

- **`config` / `testkit` / `docs`**: added `EnvironmentTier.SANDBOX` (`ENVIRONMENT=sandbox`, treated
  alongside `local_dev` and `local_test` for local CORS, code defaults, and non-deployed clamping)
  and `python -m infra2_sdk.testkit sandbox {up|down|env|list|reap}` with isolated dynamic host
  ports, isolated Compose project names (`infra2-sandbox-<id>`), and a 2-hour TTL reaper (#649, #653).

### Fixed

- **`storage` / `docs`**: `Postgres` now sets native `libpq` client-side dead-peer detection
  defaults (`tcp_user_timeout=10s`, `keepalives=1`, `keepalives_idle=5`, `keepalives_interval=2`,
  `keepalives_count=3`) across sync pools/connections, `probe()`, and SQLAlchemy async engines
  while honoring explicit `Postgres(...)` overrides and non-blank `DATABASE_URL` query parameters
  (#648, #659).
- **`service` / `docs`**: deleted the outer Starlette `RequestBodyLimitMiddleware` wrapper in
  `init_service` and defaulted FastAPI's built-in `app.max_body_size` to `1 MiB` (inside
  `ExceptionTelemetryMiddleware`, outside user middleware) so refused `413` responses no longer
  export `_RequestBodyLimitResponseSent` at `ERROR` (#647, #656).
- **`service` / `delivery` / `docs`**: shared `failing_critical_verdicts()` across
  `HealthResponse.critical_failures()`, `init_service` (`/health` and `/api/health` now mark
  `status` as `"degraded"` with `verdict <name>: failed` when a `critical=True` verdict has
  `ok=False` or `ok=None`, while leaving `critical=False` verdicts healthy), and `delivery`
  (`poll` and `surface` now fail on failing critical verdicts) (#454, #660).
- **`delivery`**: resolved unqualified SQLAlchemy `Enum` types to `default_schema` unless
  `inherit_schema=True` (#645, #658); delegated non-builtin SQLAlchemy literal compilation
  (`JSONB`, `JSON`, `ARRAY`) in `_pg_dialect()` to `psycopg.adapt.Transformer().as_literal(...)`
  (without bypassing failing `TypeDecorator.process_bind_param` errors) while failing closed with
  `predicate not compared` on unrenderable index predicates (#646, #661); and removed unused
  internal schema-gate shims to keep `_schema_gate.py` below `2,066` lines (#489, #658).
- **Incompatible**: `assert_env` and `python -m infra2_sdk.config assert` now enforce
  `shared_env.yaml` co-required variable rules (`requires` and `requires_when`) whenever any
  variable in an optional shared group is set (#634, #657). Apps setting `LLM_API_KEY` (or
  `LLM_BASE_URL` / `LLM_*_MODEL`) must also bind `LLM_PROVIDER` (and `LLM_BASE_URL` when
  `LLM_PROVIDER=openai-compatible`); apps setting `OPENPANEL_CLIENT_ID` must also set
  `OPENPANEL_API_URL`; and partial `GOOGLE_OAUTH_CLIENT_*` / `GITHUB_OAUTH_CLIENT_*` configs fail
  `assert_env` (while `Auth.from_env` logs a `WARNING`). Completely unset optional groups still
  boot normally.
- **`config` / `llm` / `auth` / `docs`**: declared co-required shared variable rules (`requires`
  and `requires_when`) once in `shared_env.yaml` and enforced them from a single evaluator across
  `assert_env` and `LlmSettings.from_env` (with a startup warning in `Auth.from_env` on incomplete
  OAuth variables), while keeping completely unset optional groups valid (#634, #657).
- **`analytics`**: `_post_openpanel_event` now logs a rate-limited `WARNING` (first failure and
  at most once per 300 s) with only the HTTP status or error type and zero event properties (#644,
  #655).

## [4.19.7] - 2026-12-30

### Fixed

- **`delivery` / `ci`**: fixed the `v4.19.6` rollback schema-gate regression where `start-schema`
  falsely refused older images whose declared expression or partial unique indexes matched the
  database (`desc()`, `cast()`, `!=`, `IN`, `NOT IN`, `AND`, `BETWEEN`, `LIKE`, and `||`). Removed
  regex SQL rewriting from `_normalize_sql_expr` and canonicalized declared unique indexes via
  PostgreSQL `pg_temp` inside rolled-back savepoints, while passing `live_unique_names` into
  `_diffs_from_compare_metadata` to avoid duplicate SQLAlchemy-vs-PG `remove_index` false
  positives. Added live PostgreSQL 16 coverage for 34 unique index shapes (plus counter-examples)
  and enforced zero-skip execution of `test_schema_gate_live_postgres_16` in `canary-todo` CI
  (#641, #489, #642).

## [4.19.6] - 2026-12-30

### Fixed

- **`config` / `analytics` / `docs`**: temporarily restored `branch-<slug>` and `branch_<slug>`
  preview slot resolution to `EnvironmentTier.PREVIEW` in `resolve_tier()` (while keeping
  `canary`, `commit-*`, `tag-v*`, `preview/*`, and `pr-*` rejected) and aligned
  `docs/contract.md`, `docs/analytics.md`, and `docs/config.md` (`environment_name()` returns
  `"preview"`) (#514, #636).
- **`service`**: `init_service`'s store error handler now checks App exception handlers along
  `type(exc).__mro__` below `Exception` before `unavailable_store(exc)` (whether registered before
  or after `init_service`), and delegates 503 outage responses through App `503` status-code and
  `HTTPException` handlers so App error envelopes (such as `{error_id, detail, request_id}`) are
  preserved without generic `Exception` catch-alls turning outages into 500 (#521, #635).
- **`auth`**: closed the concurrency race between `POST /logout-all` (and
  `on_after_reset_password`) and `POST /api-keys` by revoking API keys before and after
  `stored.end_all()` (without holding a PostgreSQL `FOR UPDATE` lock across Redis) and
  re-verifying the caller's session token via `Sessions.is_active_token()` after acquiring the
  `Account` `FOR UPDATE` lock (#502, #638).
- **`jobs` / `tests`**: on configured deadline timeouts in `mode="prefect"` (distinguished via
  `asyncio.timeout` + `deadline.expired()`), the job child process now exits immediately
  (`os._exit(0)`) after `Telemetry.init` flushes and Prefect confirms
  `engine_outcome_is_handled()`, stopping orphaned `asyncio.to_thread` calls from overlapping the
  next scheduled tick or holding runner slots while preserving crash fallback when unhandled;
  handler-raised `TimeoutError` follows normal shutdown; `at_start` exceptions are now redacted;
  and `_TempPrefectServer` now supports Docker (as host `uid:gid`), unskipping live Prefect
  restart/overlap tests in `canary-todo` CI (#600, #637).
- **`delivery`**: fixed `start-schema` rollback gate false blocks (`CHECK` `%` literal
  compilation via `paramstyle="named"`, `btrim`/`TRIM(BOTH FROM ...)` and `include_table=False`
  index expression normalization, `Numeric(p)`/`DECIMAL(p)` `scale=None -> 0`, `Float(p)`
  precision comparison, multi-dimensional `ARRAY` dimensions, `Sequence()` PKs, partitioned tables
  via `relispartition`, and additive `null_on_omit` `UNIQUE`/`CHECK` handling) and closed false
  passes (same-name unique index dropped `WHERE` and plain-to-`UNIQUE`, bare `FetchedValue()`,
  domain-default exclusion `typtype = 'd'`, `k.conkey`-scoped and `pg_catalog`-pinned additive
  `CHECK` probing, and standalone partition-local blocking FKs via `k.conparentid = 0`) (#489,
  #639).

## [4.19.5] - 2026-12-30

### Added

- **`auth` / `testkit` / `canary/todo`**: added Google and GitHub OAuth sign-in (`oauth_accounts`
  table storing zero provider tokens, `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` /
  `GITHUB_OAUTH_CLIENT_ID` / `GITHUB_OAUTH_CLIENT_SECRET` env vars, routes mounted only when
  provider credentials + `APP_PUBLIC_URL` + `AUTH_TOKEN_SECRET` are set, `redirect_uri` built
  strictly from `APP_PUBLIC_URL`, `associate_by_email=False`, verified-email enforcement,
  `registration` policy + `register_limit` + `display_name` population, `302` redirect to landing
  path, passwordless `"!oauth"` guidance on `/me/password` / `DELETE /me` / `POST /api-keys`,
  and `testkit` `oauth` stand-in) (#503).
- **`auth` / `starter/web`**: added password reset and email verification flows backed by
  `APP_PUBLIC_URL`, `AUTH_TOKEN_SECRET`, and a mail channel (`Notify._is_mail_channel`),
  async `await notifier.send(...)` dispatch outside the request, constant-time `202` responses
  before DB lookup, per-account mail rate limiting, single-use `GETDEL` tokens, cross-instance
  verification, `require_verified=True` gating, operator `verify` CLI action, and
  `/reset-password` + `/verify-email` pages in `starter/web/` (#504).

### Removed

- **Incompatible**: `Auth.metadata` and `auth.router`'s startup table check now include
  `oauth_accounts` (alongside `users` and `api_keys`); Apps must add the `oauth_accounts`
  migration (see `canary/todo/migrations/versions/0006_oauth_accounts.py`) before starting (#503).
- **Incompatible**: removed throwaway per-process token secret fallbacks inside `auth`; the
  reset and verification library routes now fail closed with `RuntimeError` when
  `AUTH_TOKEN_SECRET` is unset (#504).

## [4.19.4] - 2026-12-30

### Removed

- **Incompatible**: there is one release line, `main`, and no compatibility promise (README
  "Versions"). The `release/X.Y` maintenance lines and the rule that a removal starts a new minor
  line are gone: an App takes a fix by moving its pin to a new release, and reads the
  `**Incompatible**` lines between its pin and that release (#510).
- **Incompatible**: `EnvironmentManifest.from_dict` / `from_file` take no `strict` argument. An
  App passes none; a manifest with an unknown key is refused.
- **Incompatible**: `app-release-tag.yml` has no input `evidence` (`--evidence` and
  `--ledger-url` of `scripts/app_release_tag.py`): the `delivery-ledger` Preview verdict of
  infra2 is not read. An App deletes the input; its tag is cut on green push CI runs of `main`,
  and its job grants `actions: read`.
- **Incompatible**: `app-release-tag.yml` has no input `app` (`--app` of
  `scripts/app_release_tag.py`). An App deletes the input.
- `validate_offline()` and `assert_env` no longer refuse the variable names `APP_ENV`,
  `IMAGE_TAG` and `SERVICE_NAME`. An App changes nothing.
- **Incompatible**: `create_http_client`, `create_async_http_client` and `request_with_retry` take
  no `around_attempt` and no `should_retry_response`; an App that passed one wraps its own call
  (#511).
- **Incompatible**: `analytics.flush_analytics` is no longer public. Queued events are still sent
  at FastAPI shutdown and at process exit; a job or a script that must have an event sent before it
  goes on passes `track_event(..., background=False)` (#511).
- **Incompatible**: `Postgres.read_connection` is removed; use `Postgres.connection()` (a
  transaction) or `Postgres.connect(autocommit=True)` (#505).
- **Incompatible**: `Notify.send` is a coroutine and `Notify.asend` is removed: call
  `await notify.send(...)`, or `asyncio.run(notify.send(...))` where no event loop runs. A call
  without `await`, also through `asyncio.to_thread(notify.send, ...)`, sends nothing (#500).
- **Incompatible**: `analytics.track_event` no longer drops a property by itself because its name
  holds `amount`, `balance`, `account_number`, `acct`, `iban`, `card_number`, `ssn` or `phone`, nor
  a string value or a `profile_id` of 8 or more digits. An App passes its own names in
  `sensitive_keys=(...)`; only case is ignored, so it names `account_number` and `accountNumber`
  both (#512).
- **Incompatible**: `llm` and `jobs` policy/name removals (see #513, #559, #589, #600):
  - `llm`: provider base URLs removed (`zai` uses `pydantic_ai` default unless `LLM_BASE_URL` or
    `base_url` is set), 60 s request timeout removed, `create_llm_agent` `max_attempts` default
    changed from `3` to `1`, record/replay removed (`LlmReplayServer` -> `LlmStandIn`,
    `standin_*` errors, `python -m infra2_sdk.llm replay` and `TESTKIT_LLM_RECORDINGS` removed)
    (#513); `stream_text` rejects structured `output_type` and validator retries (#559).
  - `jobs`: non-`async def` handlers raise `TypeError` at start (use `await asyncio.to_thread(...)`
    for blocking work, noting timeouts do not preempt threads holding the slot);
    `Jobs.queue_deployment_name` and `Jobs.schedule_deployment_name` removed (#589, #600).
- **Incompatible**: `HealthResponse.critical_failures()` no longer reads an extra
  `nightly_verdicts` field of the health body; an App that wants such an entry counted puts it in
  `verdicts` (`name`, `ok`, `critical`) (#454).
- **Incompatible**: `resolve_tier()` removes preview slot aliases (e.g. `branch-x` now raises
  `ValueError`), and `shared_env.yaml` splits `browser_telemetry` from `telemetry` (#514).
- **Incompatible**: `Auth` removes the `api_keys=` constructor switch and checks on startup that
  both `users` and `api_keys` tables exist when a database is configured (#612); API key creation
  replaces caller-supplied `expires_at` with server-computed `expires_in_days` (`1..365`) (#613).

`delivery` holds no stage of a platform (#509). An App runs its checks as plain steps of its CI.

- **Incompatible**: `delivery run <cell>` is removed. Run each check as a CI step.
- **Incompatible**: `delivery doctor` is removed. Run
  `config check <module>:<Settings> --json env.manifest.json`.
- **Incompatible**: `delivery check-hooks` is removed. Nothing replaces it.
- **Incompatible**: `data/stages.yaml` is removed from the wheel. A runner keeps its own table.
- **Incompatible**: `delivery.CELL_POLICIES` is removed. A runner keeps its own table.
- **Incompatible**: `delivery.STAGE_METADATA` is removed. A runner keeps its own table.
- **Incompatible**: `delivery.TRAIN_SLOT_CELLS` is removed. A runner keeps its own table.
- **Incompatible**: `delivery.CellPolicy` is removed. A runner keeps its own model.
- **Incompatible**: `delivery.CheckRow` is removed. Write a CI step.
- **Incompatible**: `delivery.RuntimeHooksManifest` is removed. A reader of
  `runtime-hooks.manifest.json` parses it itself.
- **Incompatible**: `delivery.Step` is removed. A runner keeps its own model.
- **Incompatible**: `delivery.StepResult` is removed. A runner keeps its own model.
- **Incompatible**: `delivery.run_checks` is removed. A runner runs its own processes.
- **Incompatible**: `delivery.run_hook_process` is removed. A runner runs its own processes.
- **Incompatible**: of a hooks manifest the SDK reads only `schema_check` (`check-schema` and
  `start-schema --manifest`). It no longer reads or checks `schema_version`, `service`,
  `artifacts_dir`, `required_env`, `optional_env`, `inherit` or `checks`. An App that infra2 runs
  keeps the file: infra2 reads it.
- **Incompatible**: `delivery` removes `--write-snapshot`, `--against`, and `CatalogSnapshot`
  from schema checks (#515). Structural comparison now delegates to
  `alembic.autogenerate.compare_metadata` with custom type-narrowing and schema-scoping checks
  (#489).

### Added

- **`storage` / `service` / `auth`**: map unreachable store errors to HTTP `503` with redacted
  logs while preserving parent handlers and scoping `ClientError` handling to S3 operations (#521).
- **`auth`**: added bearer token login/logout backend and per-account login rate limit (#501),
  personal API keys (`POST/GET/DELETE /api-keys`, `current_api_key`) (#502), `Auth.metadata`
  (class and instance descriptor exposing `users` and `api_keys`), `Auth.from_env()`, and redacted
  `Auth.probe()`; deleted duplicated DDL/schema definitions from docs, `canary/todo/canary_schema.py`,
  and `scripts/starter_web_check.sh` (#501, #502).
- **`llm`**: added `LlmStandIn.on_request` script hooks (originally added on `LlmReplayServer`)
  with hardened error handling and body copy (#507).
- **`starter` / `devenv`**: wired official OpenTelemetry web and `@openpanel/nextjs` packages into
  `starter/web/` with CSP, telemetry URL validation, and testkit CORS hardening (#508); switched
  `starter/Dockerfile` `CMD` to `start-schema` and updated `check-schema` default (#489); baked
  stand-in ENV defaults into `devenv` and ran starter migrations on create (#497).
- **`docs` / `canary`**: added `docs/contract.md` covering `runtime_identity`, manifest keys, and
  critical health verdicts without platform-specific names (#524), and updated `canary/todo` to
  emit a `critical=True` `HealthVerdict` (`todo_store_contract`) (#454).

### Fixed

- **`storage`**: disposed async engines on event-loop close, preserved URL timeout options,
  preserved S3 keys, and rejected bare `404` responses as unavailable (#578, #579, #592, #520).
- **`jobs`**: redacted handler exceptions, recovered scheduled runs after `SIGKILL` with paginated
  startup recovery and missing-poller warning, and restored server-side concurrency limit with
  filesystem-persisted leases (#599, #600).
- **`auth` / `canary`**: guarded `>72`-byte bcrypt passwords and unusable hashes (#502, #561);
  serialized API key creation with revocation and hid errors (#502); isolated `confirm_account`
  limits, tightened disable-lock handling, and asserted cross-origin `/bearer/login` returns `403`
  (#611, #612, #613).
- **`delivery`**: failed closed on write-refusing live-DB drift in `start-schema`, hardened
  expression/index/`CHECK` constraint normalization (including rolled-back `pg_temp` savepoint
  canonicalization), checked new foreign keys and dropped `NOT NULL` defaults (#489, #587, #605),
  and replaced hand-rolled structural comparison with `alembic.autogenerate.compare_metadata` plus
  `_custom_compare_type`, `_is_safe_type_widening`, `_array_dims_and_base`, and `include_name`
  schema scoping (#587).
- **`ci` / `starter`**: resolved gate/starter/testkit compose override, host presign URL, live S3
  stand-in test, and `Postgres`/guard polish items (#580, #581, #582, #583, #590, #505).

## [4.19.3] - 2026-12-30

### Added

- **`http` / `auth`**: added `http.KeyedRateLimiter` (bounded LRU memory mode with zero
  `limits`/`httpx` dependency, lazy Redis mode backed by `limits`) and reused it in
  `infra2_sdk.auth` (#506).
- **`delivery`**: added `delivery start-schema` to run `alembic upgrade head` when revision is
  known/empty, verify schema compatibility when an unknown revision is present (failing closed on
  empty metadata), and forward `SIGTERM`/`SIGHUP` with POSIX exit codes. Defaulted
  `target_supports_start_schema` to `False` so `check-schema` emits exit 0 with
  `ROLLBACK_CLASS: C` when a pending migration would move past an older release lacking
  `start-schema` (#489).
- **`jobs`**: added `infra2_sdk.jobs` (`Jobs`, `JobSchedule`) on optional extra `jobs`
  (`prefect-client==3.9.9`), with two-deployment isolation preserving schedules across `enqueue()`,
  bounded concurrent enqueue semaphore (`Semaphore(4)`), `DO_NOT_TRACK=1`, `_cron_interval_seconds`
  period calculation, concurrent `SIGTERM` cancellation, `jobs` shared env group, and live Prefect
  CI coverage (#499).
- **`starter` / `ci`**: added optional `starter/web/` Next.js 16.5.3 frontend with
  `openapi-typescript` drift check, `X-Forwarded-For`-stripping proxy (with `204`/`205`/`304`
  null-body handling), login/register pages, and `starter-web` CI job verifying Playwright E2E,
  OpenAPI drift counter-example, and forged `X-Forwarded-For` HTTP 429 enforcement (#522).
- **`notify` / `testkit`**: added `infra2_sdk.notify` (`Notify`) on optional extra `notify`
  (`apprise==2.4.0`) with single-recipient and SMTP server verification (preserving `+` in query
  values and stripping `%2BBcc`/`%2BCc` header injection), `notify` shared env group
  (`NOTIFY_URLS`), stdlib `testkit` `mail` stand-in sink (`TESTKIT_MAIL_URL`), and end-to-end
  reminder email verification in `canary/todo` (#500).

### Fixed

- **`ci`**: added `scripts/starter_pinned_check.sh` to the `starter-copy` job so CI verifies
  `starter/` builds and serves `GET /api/items` (200) against its pinned release (`v4.19.2`),
  while keeping release PRs working with the run's wheel when the pinned tag does not exist yet
  (#560).
- **`testkit`**: bound `psycopg.connect` at `test_database` entry so monkeypatching
  `psycopg.connect` inside a `with test_database(...)` block still drops the temporary database
  `WITH (FORCE)` on exit (#564).
- **`starter`**: removed unauthenticated `POST /api/items` from `starter/app.py` (keeping
  `GET /api/items` and DB write+read test coverage via `Postgres.async_session()`), synced
  `starter/web/` to read-only by default, verified `POST /api/items` returns 405 in
  `starter_pinned_check.sh`, and guarded `POST /api/items` with `Depends(auth.current_user)` in
  `starter_web_check.sh` (#573).

## [4.19.2] - 2026-12-29

### Added

- **`storage` / `auth`**: added `Postgres.async_engine()`, `Postgres.thread_async_engine()`,
  `Postgres.async_session_factory()`, `Postgres.async_session()`, and `Postgres.aclose_engines()`
  (driver `postgresql+psycopg://`, defaulting to `statement_timeout=30s`, `lock_timeout=15s`,
  `idle_in_transaction_session_timeout=60s`, `pool_size=15`, `max_overflow=0`,
  `hide_parameters=True`), and switched `infra2_sdk.auth` to reuse `Postgres` instead of building
  its own SQLAlchemy engine with a hardcoded 5 s timeout. Capped SQLAlchemy to `<2.1` in `postgres`,
  `auth`, `all`, `dev`, and `starter/pyproject.toml`, and updated `starter/app.py` to read items
  through `Postgres.async_session()` (#505).
- **`service`**: added optional `critical: bool = False` on `CheckDetail`, exported
  `CheckDetail` and `HealthResponse` (with `critical_failures()`), and added optional
  `critical_checks` to `init_service` so Apps can mark health verdicts critical while old health
  bodies without `critical` keep parsing as `critical=False`; `canary/todo` marks `postgres`
  critical (#454).

### Changed

- **`app-images` / `starter`**: `scripts/app_images.py build` now resolves `oci://` Compose
  includes via `docker compose -f <file> config --no-interpolate --no-normalize` into a temporary
  file before invoking `docker buildx bake`, without modifying the Compose file, and passes
  `args.GIT_COMMIT_SHA=<sha>` for each built service (#523). `starter/ci.yml` now calls
  `app-images-verify.yml`, `app-images-publish.yml`, and `app-release-tag.yml` at the pinned SDK
  tag (kept in sync by `scripts/bump_version.sh`), with the inline `publish-image` registry script
  removed (#523).
- **`testkit`**: documented in `docs/testkit.md` that the `database` / `migrated_database` fixtures require the `postgres` extra (`infra2-sdk[postgres]`) and that a stopped optional stand-in started by service name (without `COMPOSE_PROFILES`) reads `skip <name>: not started` while one enabled in `COMPOSE_PROFILES` fails the check (#563).

### Fixed

- **`service`**: added `HealthVerdict` and `HealthResponse.verdicts` (default empty list), and
  updated `HealthResponse.critical_failures()` to include failing critical entries from `verdicts`
  and extra `nightly_verdicts` (treating `ok: null` as a failure, not a pass, and validating
  non-list `nightly_verdicts` such as `"unknown"` cleanly) (#454).
- **`app-release-tag`**: verify that `.github/workflows` on a candidate commit actually differs
  from `origin/<branch>` (`git diff --quiet <sha> origin/<branch> -- .github/workflows`) before
  skipping on HTTP 403 or advancing the version, because GitHub sends
  `X-Accepted-Github-Permissions: contents=write; contents=write,workflows=write` on every
  `POST /repos/{repo}/git/refs` 403 (#455). Non-resumed commits with differing workflows are
  skipped before `promote()` so no orphan GHCR `vX.Y.Z` image tags are created; HTTP 403 when
  workflows do not differ now fails immediately with exit code 1.
- **`auth` / `canary/todo` / `starter`**: `Auth` now accepts an optional `postgres=` adapter or
  factory (taking precedence over `database_url=`, which is now optional; passing neither raises
  `ValueError`) so `auth` shares the App's single pooled SQLAlchemy engine and inherits custom
  pool/timeout limits instead of creating a second default engine; `canary/todo` passes
  `postgres=_auth_postgres` to `Auth` and reads avatar keys asynchronously via
  `Postgres.async_session()`; `starter/app.py` adds `POST /api/items` using `Postgres.async_session()`
  and `starter/tests/test_app.py` adds a stand-in PostgreSQL migration/write/read test (#505).
- **`devenv`**: installed `libatomic1` (required by Playwright's bundled driver) and Chromium
  system libraries via `npx --yes playwright@1.66.1 install-deps chromium` as `root` in
  `devenv.Dockerfile` without baking browser binaries into the image, and added a `CI/devenv`
  step that installs Playwright + Chromium as `dev` and asserts a headless Chromium launch (#497).
- **`llm`**: `stream_text()` now streams through `agent.run_stream_events()` so text emitted
  before a tool call does not end the stream before the follow-up answer, and adds optional
  `part_separator: str = ""` to separate consecutive text parts (#559).
- **`storage`**: only a missing object key on `S3.get_bytes` / `S3.aget_bytes` (`NoSuchKey`, or
  HTTP `404` with code `404` or `NotFound`) raises `S3NotFoundError`. A missing bucket
  (`NoSuchBucket`) and every caught error on `S3.put_bytes` / `S3.aput_bytes` now raise redacted
  `S3UnavailableError` so a wrong `S3_BUCKET` returns HTTP `503` `s3_unavailable` instead of `500`
  on upload or `404` on read; `S3.ensure_bucket()` keeps checking missing buckets with
  `_is_s3_bucket_missing` (#520).
- **`testkit`**: pass `TESTKIT_LLM_RECORDINGS` through `data/testkit.yaml` (without adding a host
  bind mount, preserving `docker compose publish`) and have `python -m infra2_sdk.testkit up llm`
  bind-mount the resolved directory read-only at `/recordings` via a temporary Compose override
  (cleaned up after `compose up`, exiting 2 without invoking Compose when the directory does not
  exist) so recordings mode reaches the container instead of falling back to `TESTKIT_LLM_ANSWER`
  (#507).

## [4.19.1] - 2026-12-29

### Added

- **`storage`**: added `S3.put_bytes`, `S3.get_bytes`, `S3.aput_bytes`, and `S3.aget_bytes` plus
  `S3NotFoundError` (`LookupError`) and `S3UnavailableError` (`RuntimeError`) with credential
  redaction so Apps and `canary/todo` can store and read bytes from sync or async code without
  per-App `boto3` wrappers (#520).
- **`devenv`**: added `devenv.Dockerfile` (multi-arch `linux/amd64` + `linux/arm64` image
  `ghcr.io/wangzitian0/infra2-devenv:vX.Y.Z` with Python 3.12, `uv`, Node 22/`npm`, `bun`,
  `ruff`, `actionlint`, `gitleaks`, and Docker CLI/Compose), `starter/.devcontainer/`, and
  `canary/todo/.devcontainer/`; CI job `devenv` builds and verifies both devcontainers, and
  `scripts/release_testkit.sh` promotes the multi-arch tag on release (#497).
- **`testkit`**: added `testkit.standin_env` and `testkit.test_database` plus the auto-loaded
  `pytest11` plugin `infra2_testkit` (`testkit_env`, `testkit_migration_command`,
  `migrated_database`, `database`) so Apps get per-test isolated, migrated PostgreSQL databases
  cloned from one session template, refusing non-testkit URLs unless
  `TESTKIT_ALLOW_EXTERNAL_DB=1` is set (#519).

### Changed

- **`llm` / `testkit`**: unified the duplicate HTTP fake model servers into
  `infra2_sdk._llm_replay` (`LlmReplayServer`), supporting three modes — fixed answer
  (`answer=` / `TESTKIT_LLM_ANSWER`), recordings directory (`recordings=` /
  `TESTKIT_LLM_RECORDINGS`, returning HTTP 400 on unmatched requests), and scripted replies
  (`says`, `hold`, `release`, `received` / `requests` with extracted `prompt` and `pictures`,
  and `reset`, available both in Python and over HTTP `/control/*` endpoints). Kept top-level
  imports in `_llm_replay` stdlib-only so `testkit` runs without the `llm` extra. Added a
  runnable `TestModel` unit-test example to `docs/llm.md` (#507).

### Fixed

- **`auth`**: check `Sec-Fetch-Site` (`same-origin` or `none` allowed; any other value refused
  with 403) before falling back to `Origin` vs `Host` on write requests, matching Go's
  `http.CrossOriginProtection`, so a reverse proxy that rewrites `Host` does not break the App's
  own writes; `X-Forwarded-Host` is not trusted (#532).
- **`app-release-tag`**: when creating a tag fails with HTTP 403 whose
  `X-Accepted-Github-Permissions` header asks for `workflows` (because `.github/workflows` on an
  older commit differs from `main` tip), skip that commit and leave its existing `vX.Y.Z` image
  tags untouched, advance to the next free patch version (`vX.Y.(Z+1)`), and try remaining eligible
  commits newest-first (#455). Every skipped version and commit is named in stdout JSON, a
  `::warning::` annotation, and `GITHUB_STEP_SUMMARY`. If no eligible commit can be tagged, exit
  `0` with `action: none` and the reason. Any other HTTP 403 still fails non-zero immediately.
- **`redact` / `delivery run`**: pattern rules and secret values are now hidden by the union of
  their raw-text spans (sharing the regexes in `_core`, with no 512-character limit), and
  `redact_url` preserves original host case and leaves unmodified query strings untouched (#438).
  In `delivery run`, up to 2,000 trailing characters of a long line immediately before the
  8,000-character window are also read as rule context. Still shown: a value printed in another
  form (encoded, escaped, or another case), or in `delivery run` a value named only by a key more
  than 2,000 characters before the window.
- **`redact`**: e-mail redaction runs in linear time on long unbroken runs of `[\w.%+-]` while
  masking consecutive addresses separated by `.`, `-`, `+`, or `%` (#517, #533).
- **`redact`**: enclosing-URL lookup in pattern redaction uses binary search so values holding
  thousands of URLs stay linear (#535).
- **`testkit` App template**: a plain `compose up` now starts `postgres`, `redis`, `s3` and `otlp`
  only; `openpanel`, `llm` and `prefect` each live in a Compose profile of their own name
  (`COMPOSE_PROFILES=...`), and `check` checks optional stand-ins requested by
  `COMPOSE_PROFILES`, running on the Compose network, or given an explicit URL — with no
  persistent marker volume that could block a later start after a profile is turned off
  (#498, #543, #548).
- **`testkit` App template**: the local Compose `app` healthcheck parses `/health` JSON and
  requires `status == "healthy"` instead of accepting any HTTP 200 response (#528).
- **`testkit`**: removed spaces from the App template `python -c` health check and qualified
  Docker Hub images with `docker.io/`; documented Docker with Compose on Linux (as in CI) and
  Podman with `docker-compose` as a macOS-only fallback in `docs/testkit.md` (#518, #544).

## [4.19.0] - 2026-12-29

- **New module `auth`** (extra `auth`): accounts with an email and a password, by FastAPI Users on
  the App's Postgres and Redis. Public names `auth.Auth` and `auth.AuthUser` (`docs/auth.md`):
  register, sign in, change the password, sign out here or everywhere, delete the account (with
  the password); limits on attempts, a sign-up policy, hooks, and `python -m infra2_sdk.auth` for the operator. The
  extra needs SQLAlchemy 2.0.
- **Incompatible**: an App with `init_service` refuses a request body over 1 MiB (413). Set
  `FastAPI(max_body_size=...)` or a route's `max_body_size` for larger uploads. The extras
  `fastapi` and `auth` need `fastapi>=0.164`.
- **Incompatible**: the extras `redis`, `auth` and `all` need `redis>=5.2`, which the limits on
  attempts need.
- **Canary Todo**: change the password and sign out everywhere on the page. `journey.py` takes
  both and sends wrong passwords until one is refused with 429.
- **Incompatible for a caller of the Canary Todo**: a request that writes, the weekly report
  included, needs a signed-in user; only the author changes a todo. The list stays readable
  without signing in.
- **Canary Todo**: register and sign in on the page; tabs "All" (newest first, with each author)
  and "Mine"; the list comes from a Redis feed. An avatar replaces the text attachment: the
  `/api/attachments` routes and `attachment_key` are gone (the column stays). Migration
  `0004_users` adds `users` and `todos.owner_id`; a todo from before it has no author, and nobody
  can change it. One account holds at most 200 todos.
- **Incompatible**: a check that writes to the Canary Todo without signing in now gets 401;
  register and sign in first, as `journey.py` does. To go back to 4.18.7 to 4.18.10, run
  `alembic downgrade 0003_todo_dates_reminders` with the new image before the old one starts; an
  older image needs its own newest revision.
- **Canary Todo** `journey.py` registers two throwaway accounts, checks that one cannot change the
  other's todo, and deletes both. `--seed` needs `JOURNEY_EMAIL` and `JOURNEY_PASSWORD`.
- **Canary Todo**: a title is one line of at most 200 characters (400 otherwise). A validation
  error names the field and no longer sends the input or a server path back.
- **Canary Todo**: the weekly report takes 5 requests a minute from one account.
- **Canary Todo** row `sso`: reads the platform's login wall on `POST /api/users/register` too.
- **Fixed, Canary Todo**: the script that reports a page load from the browser had one brace too
  many and never ran.
- **`testkit` receivers run the published image**: `llm`, `openpanel` and `otlp-signals` run
  `ghcr.io/wangzitian0/infra2-testkit:vX.Y.Z` of the SDK's version, as the App template does,
  and mount no file of the host, so they also start where the Docker daemon does not see the
  files of the client. `up`, and an App that includes the compose file, pull that image from
  ghcr.io; `TESTKIT_IMAGE` names another one.

## [4.18.10] - 2026-12-29

- **`starter/` and `canary/todo` use the `testkit` App template**: `starter/compose.yaml` includes
  the published template; the Canary includes its two files and runs the SDK's check in its
  stack, with `app` for the service `todo` and the second image `infra2-testkit`. The `python -c`
  health checks of the testkit have no space, as podman 4.9 split their arguments there.

## [4.18.9] - 2026-12-28

- **`testkit` App template**: a new App gets its whole local environment from three lines of
  `compose.yaml` that include `oci://ghcr.io/wangzitian0/infra2-testkit-app:vX.Y.Z`: the seven
  stand-ins, one check of each, and the App built from `.`. Each release publishes the template
  and its image `ghcr.io/wangzitian0/infra2-testkit` (`docs/testkit.md`).
- **`testkit`**: `up`, `up`, `down` leaves no volume. The data of PostgreSQL, Redis and S3 is in
  named volumes; the first `up` after this release starts them empty. A `docker compose down`
  without `--volumes` now keeps that data for the next `up`.

## [4.18.8] - 2026-12-28

A patch of 4.18.7: the Canary Todo can be checked through a public link behind an access gate. It
removes, renames and narrows no public Python name or parameter.

### Changed

- **Canary Todo** returns an upload itself (`GET /api/attachments/download`), and its page
  downloads through that route: a presigned URL points at the object store, which a user outside
  the network cannot reach.
- **The journey** (`journey.py`) sends the headers of `JOURNEY_HEADERS` to the App for an access
  gate, downloads through the App, opens the signed URL in the `presign` step, and has
  `--no-presigned-fetch` for a place that cannot reach the store.
- **Canary Todo**: `stack_check.py` no longer stops and starts Redis, S3 and PostgreSQL. It proves
  the stack with its checks only.

## [4.18.7] - 2026-12-28

A patch of 4.18.6: the Canary Todo uses each component of the SDK and shows it in monitoring. It removes, renames and narrows no public Python name, parameter, option or manifest key.

### Added

- **Canary Todo** uses each component of the SDK (#468): tasks have a due date and a project; a
  session on Redis keeps the chosen view (`/api/session`); a file can be attached to a task; the
  summary is a weekly report (done in the last 7 days, overdue, due next); a reminder runs as a
  Prefect flow (`POST /api/todos/{id}/remind`, served by `python /app/reminders.py`); a demo of 38
  tasks. Each action of a user records a metric, a log line and a product event with one name.
  Migration `0003_todo_dates_reminders` adds nullable columns only.

### Changed

- **Canary Todo**: a slot needs a Prefect server (`PREFECT_API_URL`) and the reminder process.
  Without them the app runs, `remind` answers 503, and `journey.py` fails at `remind`.
- **Canary Todo**: `journey.py` takes more steps and has `--seed`. The summary has the decoding
  version `todo.summary.v2`. `stack_check.py` runs the whole journey and finds each action in the
  stand-ins. The `canary` dependency group holds `prefect-client`, which moves `fastapi` to 0.165
  in `uv.lock`.

## [4.18.6] - 2026-12-28

A patch of 4.18.5: it gives the Canary Todo a text upload and one traced user journey. It removes, renames and narrows no public Python name, parameter, option or manifest key.

### Added

- **Canary Todo**: `journey.py <base_url> [--read-only] [--summary]`, in the image: one journey (health, todo create/update/delete, upload, presigned download, cleanup) under one W3C trace id, with one JSON line of results. New routes `PUT /api/attachments/{name}` (`text/plain`, at most 64 KiB) and `DELETE /api/attachments?key=...` (under `uploads/` only). `compose.yaml` sets `S3_PUBLIC_ENDPOINT` to the S3 port of the host. No public Python name.

## [4.18.5] - 2026-12-27

A patch of 4.18.4: it adds the `testkit` stand-ins and moves the Canary Todo onto them. It removes, renames and narrows no public Python name, parameter, option or manifest key.

### Added

- **`testkit`**: stand-ins for the services that an App talks to, so that an App does not write its own. `python -m infra2_sdk.testkit up postgres redis s3 otlp openpanel llm prefect` starts the named ones, `down` removes them, and `compose-file` prints the file that an App includes in its compose file. PostgreSQL and Redis are their own images; S3 is the Versity gateway; OTLP is an OpenTelemetry Collector that writes to a file, read back by service name and signal type; the OpenPanel and model receivers refuse a wrong or missing credential and a malformed body; Prefect is a server on SQLite, started only when named. The host ports are not the standard ones (PostgreSQL 25432, Redis 26379). No public Python name. See `docs/testkit.md`.

### Changed

- **Canary Todo**: `canary/todo/compose.yaml` includes the testkit, with no inline stub script; its S3 store is the Versity gateway (before: RustFS); `stack_check.py` asserts on what the stand-ins received. The passwords of the local stack are those of the testkit, the database is `testkit`, and the OTLP service is `otlp` (before: `otlp-stub`; the model stand-in was `llm-stub`).

## [4.18.4] - 2026-12-24

A patch of 4.18.3: it adds optional workflow inputs, relaxes `app` in `app-release-tag.yml` to optional (default `""`), and keeps all public Python names, parameters, options, and manifest keys unchanged.

### Added

- **CI**: `.github/workflows/auto-release.yml` automatically promotes the verified `infra2-canary-todo:<sha7>` image to `vX.Y.Z`, tags `pyproject.toml`'s version on `main`/`release/**`, and publishes the GitHub Release after post-merge `CI` succeeds (`#462`).
- **CI**: `scripts/app_release_tag.py` and `.github/workflows/app-release-tag.yml` default to `--evidence ci` (green post-merge `push` workflow runs on `main` via GitHub Actions API, with optional `--ci-workflow`), decoupling autonomous App `vX.Y.Z` tagging from `wangzitian0/infra2`'s `delivery-ledger` while keeping `--evidence ledger` backward-compatible (`#462`).
- **Canary Todo**: `/api/auth/me` and `/` recognize Cloudflare Access headers (`Cf-Access-Authenticated-User-Email`, `Cf-Access-Client-Id`, `Cf-Access-Jwt-Assertion`) alongside `X-authentik-*` (`#462`).

### Changed

- **Canary Todo**: `canary/todo/compose.yaml` parameterizes `CANARY_TODO_IMAGE`, `CANARY_PULL_POLICY`, `S3_BUCKET` (default `canary-todo`), `ENVIRONMENT` (default `staging`), and `SERVICE_VERSION` (default `local-standalone`) so one compose file runs local builds, CI stacks, and published GHCR release tags (`#462`).

## [4.18.3] - 2026-12-24

A patch of 4.18.2: it changes no public name, parameter, option or manifest key, and rejects no input that 4.18.2 accepted (README Versions: a patch).

### Changed

- **`delivery`**: the budget of `staging.post` is 1050 s, not 600 s, so that an App can gate Staging with its browser journeys and a real-model flow check, one after the other.

### Added

- **CI**: the reusable workflows `.github/workflows/app-images-verify.yml` and `app-images-publish.yml` and `scripts/app_images.py`. An App builds the images of its compose file, runs its journey command against them, and publishes `<repository>:<sha7>` only for the verified images, only after its own verdict job passed, never over a tag; the job that runs the App's code holds no registry write permission. They add no public Python name. See `docs/app-images.md`.

### Fixed

- **`llm`**: `LlmReplayServer` with an upstream relays an event stream to the client part by part. It read the whole answer before it sent the first byte, so a client with a per-part timeout gave up on a long answer that a direct call completed. The answer was still recorded when the recorder stayed up until the upstream ended; a run that stopped the recorder before that left no recording. The recording is written when the answer is whole, before the client gets the end mark, and also when the client has left. A stream that ends early is now a closed connection with no end of body, not a 502 (the 200 is sent already); `missed` counts it and the reason is on standard error. A JSON answer, replay and the recording format are unchanged.

## [4.18.2] - 2026-12-22

A patch of 4.18.1: it adds one public name and one optional manifest key, removes and renames nothing, and rejects no input that 4.18.1 accepted (README Versions: a patch).

### Added

- **`llm`**: `llm.LlmReplayServer` and `python -m infra2_sdk.llm replay`, a local stand-in for an OpenAI-compatible provider. It serves recorded answers, records the missing ones with `--upstream`, answers a request that has no recording with 400, and does not start in a deployed tier.
- **`delivery`**: `CheckRow.report_only`, with a `reason` (and optional `issue`, `expires_at`) like `off`. In a cell that blocks, such a check runs after the others and its failure is reported, not counted: the row, `report_failures` of `--json` and the line `(report only)` say so. A check that lacks a required variable is not run and counts as such a failure. A blocking cell whose checks are all report-only is red, and `check-hooks --strict-train` reports it. Only `delivery run` honours the key: a platform runner that reads a manifest itself (infra2 does, with `strict=False`) counts the check until it is changed to honour it.

### Changed

- **`delivery`**: `real_llm` is a capability of `preview.post` again, for a small report on the running App (`#409` removed it while no App declared one). A check that needs `real_llm` and names no `cells` is placed in `preview.post` by default too.

## [4.18.1] - 2026-12-21

A patch of 4.18.0: it changes no public name, parameter, option or manifest key, and rejects no input that 4.18.0 accepted (README Versions: a patch). The public-API check of the release (`scripts/check_minor_bump.py`) finds no incompatible change since `v4.18.0`.

### Added

- **CI**: `scripts/check_minor_bump.py` refuses a new minor or major line when the public API has no removal, rename or incompatible signature change since the previous release tag, and names the patch version to use. It runs in the `package` job and in `release.yml` before the tag is published (`#413`). Replay: `v4.16.10` to `v4.17.0` and `v4.17.3` to `v4.18.0` are allowed (each removes a command-line option or a parameter).

### Changed

- **`delivery run`, `run_checks`, redaction**: One rule says which environment variable holds a secret (`_core.is_secret_env_name`; `#413`, S9b). The runner took any word of the name (`REDIS_KEY_PREFIX`, `KEY_ID`, `TOKEN_FILE`, and `PWD`, the working directory of a shell) and missed `*_WEBHOOK_URL`, `*_DSN` and `*_AUTH`; the redaction of logs and spans took the last word only and missed `*_PASS`, `*_PWD`, `*_APIKEY`, `*_CREDENTIALS`, `*_PASSPHRASE`, `*_JWT`, `*_BEARER` and `*_SECRET_ID`. Both now use the secret word: `SECRET`, `SECRET_ID`, `TOKEN`, `PASSWORD`, `PASSWD`, `PASS`, `PWD`, `PASSPHRASE`, `KEY`, `APIKEY`, `AUTH`, `CREDENTIAL(S)`, `COOKIE`, `WEBHOOK`, `DSN`, `BEARER` or `JWT`, with an optional `_URL` (so far as before). A variable is secret when it has one of these words and its last word does not say that the value is something else: `PREFIX`, `TTL`, `ID`, `FILE`, `PATH`, `NAME`, `LENGTH`, `URL`, `HASH`, `DEBUG`, `SECURE` and the like. Any other word after the secret word keeps it secret (`SECRET_KEY_BASE`, `TOKEN_VALUE`, `API_KEY_1`, `GOOGLE_CREDENTIALS_JSON`, `SECRET_FILE_CONTENT`: the runner hid these before). A missing secret is a leak and an extra one is noise; `PWD` counts only as the end of a longer name (`DB_PWD`). On the 3,958 names that the four repositories use, the runner stops hiding the value of 53 (nearly all constants such as `REDIS_KEY_PREFIX`; also `AWS_ACCESS_KEY_ID` and `SSH_KEY_VALUE`, whose values the token-prefix and the PEM rules still hide) and starts hiding 5 (`*_WEBHOOK_URL`, `*_DSN`, `REDISCLI_AUTH`); the redaction hides the value of 4 more (`PG_PASS`, `SECRET_ID`, `VAULT_SECRET_ID`). An App whose run output printed the value of a variable with a `KEY`, `TOKEN` or `SECRET` word inside its name sees the value now.
- **Internal** (`#413`, S9e): a literal that two modules spelled has one definition in `_core` (`/health` and `/api/health`, the request-id header, the environment-name pattern, the redaction mark pattern); `delivery`'s default GET of a health URL is `_default_http_request` with one caller more. No behavior change.

### Fixed

- **`app-release-tag`**: a 403 from the creation of the tag (`HTTP 403 Resource not accessible by integration`, which GitHub gives when the commit lies after a commit that edits `.github/workflows` and the token of an Actions run lacks the `workflows` permission) fails the run with one message: it names the version, the commit, the `workflows` permission and the recovery (a person with write access creates the tag at that commit; the images already carry it, and the next run continues). It was the bare `HTTP 403` of every scheduled run until a person tagged by hand. `docs/app-release-tag.md` has a row for it (#445).
- **`S3.from_env`**: A blank `S3_USE_PATH_STYLE` (`S3_USE_PATH_STYLE=`, or only spaces) is the default `true`, as an unset one and as a blank `S3_REGION` are. It raised `ValueError: S3_USE_PATH_STYLE must be a boolean (true/false), got ''` (`#413`, S9d). The words are the same as before (`1`, `true`, `yes`, `0`, `false`, `no`, in any case); any other word still raises. `GITHUB_ACTIONS` uses the same `true` words and now reads them from the same place.

## [4.18.0] - 2026-12-18

Upgrading from 4.17: the changes that an App can see, each described below.

- **Removed**: `init_service(..., include_api_health=...)` (a `TypeError` for an App that passes it).
- **Breaking**: `delivery check-schema` compares catalog snapshots; `--sql-migrations-dir` is gone (argparse exit 2).
- **Changed**: `deployment_environment` of an OpenPanel event is the slot name in a preview and `github_ci` in CI; log and trace names are `github_ci` (not `local_test`) with `GITHUB_ACTIONS=1` or `yes`; the message of an HTTP URL with a bad port.
- **Fixed**: a Redis URL with port `0` is refused; the redaction hides PEM private-key blocks, random 40-to-128-character base64 values (so a base64 SHA-256 `profile_id` is dropped from `analytics`) and the key names `jwt`, `bearer`, `passphrase` and `webhook_url`.
- **Added**: `delivery.run_checks`, `Step` and `StepResult` are public.

### Added

- **`delivery`**: `delivery.run_checks`, `delivery.Step` and `delivery.StepResult` are public: the runner of `delivery run`, which infra2 now calls for the cells after a deploy. `run_checks` takes `stall_seconds` (the stall detail prints the limit used, not the default), a bootstrap entry as a shell line or an argv, `secrets` (more values to redact), `describe` (the caller gives the detail of a failed process; it reads the redacted end of each output, and when it raises the run goes on) and `on_result` (each row when the runner has it). `StepResult.timeout_kind` says whether the runner stopped the process, and `StepResult.ran` is false for a check that the runner did not try to start after a stop. A bootstrap that ran gives a first row `bootstrap` with its seconds, also when it passed, so `delivery run` prints one more row for a cell with a bootstrap, and each row of `delivery run --json` has the two new keys (#418).

### Changed

- **`delivery check-schema`** (breaking, `#413` S8, `#428`): a migration is judged by the catalog before and after it, not by its SQL text. `--write-snapshot <file>` writes the catalog of `DATABASE_URL` (tables, views and materialized views with their columns, `CHECK` constraints, grants per role on schemas, tables and views); `--against <file>` names what the release of the snapshot loses on the database: a table, view or column that is gone, a column type that changed, a `NOT NULL` column without a default on an existing table, a schema grant that is gone (class `C`, `catalog_changes` in the `--json` output; `catalog_review` lists a new or changed `CHECK`, a column that now needs a value, and a table or view grant that is gone, and does not block). The text scan is deleted: `--sql-migrations-dir` (argparse exit 2 now), the 8 patterns, the statement splitter and the git-diff file selection. Measured on the 25 newest commits of `truealpha` that change `db/migrations` (PostgreSQL 16, snapshot of the parent chain, then the chain of the commit): the text scan found nothing in all 25 and gave class `A` to the two commits that break the previous release (`a165afab`, `41b75669`); the catalog comparison flags those two and none of the other 23. Upgrade: an App with raw `.sql` migrations (truealpha CI; the infra2 pre-deploy gate, which passes `--sql-migrations-dir` to the image) runs `--write-snapshot` after the chain of the base branch and `--against` after the chain of the commit, and drops `--sql-migrations-dir`. A snapshot file that lacks a key, or a database or snapshot with no table or view, is refused with exit 3 (`--write-snapshot` also takes no `--metadata`, `--alembic-config`, `--manifest` or `--import`: exit 2). The text output lists `catalog_review` as `REVIEW:` lines. Not seen: `TRUNCATE`, a table dropped and created again with the same shape, and privileges on sequences, columns and functions. The field `schema_check.sql_migrations_dir` of the hooks manifest stays valid and is not read by `check-schema`; it goes with manifest version 4 (`#409`).
- **`analytics` / `telemetry`**: One function names the environment for the logs, the traces and the events (`#413`, S9). `deployment_environment` of an OpenPanel event now equals `deployment.environment.name` of the logs: in a preview slot it is the canonical slot name (`branch-feat-x`, `canary`, `commit-abcdef1`, `tag-v1-2-3`; `preview/` and the underscore spellings are folded in) and not `preview`; with `GITHUB_ACTIONS` true (`true`, `1` or `yes`), `test`, `testing`, `ci` and `local_ci` are `github_ci` and not `local_test`. `GITHUB_ACTIONS=1` or `yes` now also counts in the logs and traces (it was `true` only): with it, `test`, `testing`, `ci`, `local_ci` and `local_test` are `github_ci` there, and were `local_test`. An unset or blank `ENVIRONMENT` is still `local_dev` in the logs and no property in the event. `OPENPANEL_ENVIRONMENT` and `OTEL_RESOURCE_ATTRIBUTES` still win in their sinks. **A dashboard or filter on `deployment_environment == "preview"` filters by the tier instead (`ENVIRONMENT` starts with `preview/`, or is `canary`, `branch-*`, `commit-*` or `tag-v*`), and one on `local_test` in CI filters `github_ci`.** Otherwise the names in the logs and traces do not change.
- **`S3`, `LlmSettings`, `analytics`, `delivery surface`**: The message of an HTTP URL with a port that is not a number or is above 65535 is `<label> port must be between 1 and 65535`. It was `<label> must be a valid HTTP URL`. The same URLs are refused (`#413`, S9c).

### Fixed

- **`delivery run`**: a secret value goes from each detail and tail as its mark where the process prints it whole (`[REDACTED:<NAME>]` for a variable, as `redact_value` writes; values that overlap or touch print one mark), and so do the password of a URL value printed alone, what a pattern rule leaves of a URL value (its host and path) and its form in a URL query. The pattern rules read the raw output first, so a value never hides from them a key or a scheme that they need. Where a rule's match ends inside a value (`password=Xy7;kP2` stops at `;`), the rest of a value of at most 512 characters goes too when it is at least 2 characters and sits right before or after the rule's `[REDACTED…]` mark. Any other part of a value that a rule's match leaves can still show, as before this release (#438), and so can a value printed in another form (JSON-escaped, another case). New in this release: the rules read only the window (below), so a key outside it, on an earlier line or on a line of more than 2,000 characters just before it, is not read; a value that only such a key names can show in what `describe` reads and returns (#418).
- **`delivery run`**: the pattern rules of the redaction read the last 8,000 characters of an output, from the start of a line (and the line before when it is at most 2,000 characters), not all of it; a longer line before the window is not in the tail. One unbroken token of 40 kB took them 8 s after the check had ended, outside the timeout and the budget. A window never starts inside a value; an output whose last 8,000 characters hold no line break before its last gives `[cut: no line break in the last 8000 characters]`. The seconds of a failed bootstrap row count all its entries (#418).
- **`delivery run`**: a bootstrap that printed nothing for the stall limit says `bootstrap stalled with no output for N s`; a bootstrap that reached its cap says `bootstrap timed out after N s (bootstrap cap)` (#418).
- **`redact` / logs / spans / events** (`#413`): The value filter hides what it passed. (1) A PEM private-key block (`-----BEGIN ... PRIVATE KEY-----` to its `END` line, escaped newlines too) prints `[REDACTED]`; a block that is cut off goes to the end of the text, so a `BEGIN` marker hides the rest of that string. (2) A random token of 40 to 128 base64 characters prints `[REDACTED]` (an AWS secret access key has 40): it needs an upper-case letter, a lower-case letter and a digit, at most two `/` and 4.5 bits of entropy for each character, and no `/ _ . = -` may touch it (a path, a name, a URL, a number and `key=<token>` stay). Hex never has 4.5 bits, so a commit or a digest stays. It is a heuristic: about 96% of random 40-character values are hidden, about 68% of 128-character ones (the cap of two `/`); `AWS_SECRET_ACCESS_KEY=<40 characters>` is not hidden, because `=` touches the value. A value of 129 or more characters stays. It also hides what looks like a token: a base64 SHA-256 digest (44 characters), a certificate body line (about 90% of 64-character lines), an alphabet constant with all three kinds of character, so `analytics` now drops a profile id of the first kind. It runs after the other passes: a declared secret keeps its `[REDACTED:<NAME>]`, and the value of a `key=value` pair goes whole. (3) The key names `webhook_url`, `passphrase`, `bearer` and `jwt` (also as the end of a name: `slack_webhook_url`, `key_passphrase`) are secret keys in logs, spans, metrics and `analytics` events, and in `key=value` text. In query parameters and header names only `passphrase`, `bearer` and `jwt` are new; `webhook_url` there stays visible. (4) The `key=value` pass took time that grew with the square of an unbroken run of word characters (40,000 `a` after `http://`: 8.6 s in `refresh_redaction` and in `redact_value`; now 0.07 s and 0.01 s). That pass gives the same text as before on 200,000 generated strings and on every file of the repository. The e-mail pass is still quadratic (a 20,000-character run of `ab-` takes 0.3 s in `redact_value`, 80,000 take 4.4 s). An App that logs a field named `jwt`, `bearer`, `passphrase` or `webhook_url`, or a 40-to-128-character base64 value, sees `[REDACTED]` there now.
- **`Redis`**: A Redis URL with port `0` (`redis://host:0/0`) is refused when the `Redis` is built, as a Postgres DSN and an HTTP URL already were (`#413`, S9c). `redis-py` drops a port `0` from the URL and dials `6379`, so the client reached the default port and not the one in the URL. An App that has `:0` in its Redis URL and relied on `6379` must remove the `:0`.

### Removed

- **`service`**: `init_service(..., include_api_health=...)` is gone (`#413`, S9). `/api/health` is always mounted next to `/health`, unless the App has a route at that path. An App that passes the argument, even `include_api_health=True`, fails with `TypeError` and drops it (truealpha `apps/llm-service/src/llm_service/main.py` passes `True`; no other App or `canary/todo` passes it).

## [4.17.3] - 2026-12-18

### Fixed

- **`analytics.track_event`**: An event property whose name is a secret key name is not sent to OpenPanel. The filter had its own list of names and passed `private_key`, `auth`, `dsn`, `webhook`, `signature`, `sig` and `prompt` (in every release since `track_event` exists, `v4.15.6`). It now also drops each name that `is_sensitive_log_key` treats as secret, one rule for the logs and for the events: those names and their prefix and suffix forms (`is_auth`, `x_sig`, `db_dsn`, `raw_prompt`, `response_body`), and the keys that the manifest or `refresh_redaction(extra_sensitive_keys=...)` registers as secret (`prompt` has been a secret key name in the logs since `v4.16.6`). An App that sent such a property, for example `auth`, `sig` or `prompt`, loses it from the event. `webhook_url`, `passphrase`, `bearer` and `jwt` stay (the shared rule does not name them; `#413`, S9).
- **Telemetry**: An OTLP endpoint that `urlsplit` rejects (`OTEL_EXPORTER_OTLP_ENDPOINT=http://[::1`) is a warning and no export, as for every other wrong endpoint. It raised `ValueError: Invalid IPv6 URL` out of `Telemetry.init` and `init_service` (every release since `v4.15.5` at least).

## [4.17.2] - 2026-12-18

### Changed

- **`canary/todo`**: The Canary is a plain App for its health (`#413`, S5). It passes no `include_api_health=False`, serves no `/api/health` of its own, keeps no second status cache (`STATUS_CACHE_TTL_SECONDS` and `cache_seconds=0` are gone) and has no `db-init` service (the image runs `alembic upgrade head` before the app, as `starter/` does, under `USER 65532:65532`). Each gating dependency is one entry of `checks=`. `/health` and `/api/health` are the routes of `init_service`: HTTP 200 with `status` `healthy` or `degraded`, and `checks` and `reasons`. The body has no `ok` and no `canary` object, and `service` is the telemetry name; the service key is `infra_service_id`. `/api/canary/status` keeps its shape (503 on a failed or unconfigured gating dependency) and has no `age_seconds`; it runs the probes on each request, and requests that arrive together share the run in flight (nothing is kept after it). The gate reads `/api/health` once and has no `--cold-start-seconds`, no `--max-verdict-age` and no `--sso`: the check `health` of the SDK (`delivery poll`), which runs before it in each cell, does the waiting, and the new row `sso` (`delivery surface --expect-status`, in `staging.post`, `prod.post` and `scheduled_audit`) reads the login wall of the LLM route and tries again until its deadline. `stack_check.py` stops Redis, S3 and PostgreSQL in turn and expects `degraded` for each. Upgrade for a reader of the Canary (infra2): read `status` (and `checks`) of `/api/health`, not `ok` and `canary.ok` (`common/deploy/promotion_guard.py` and `verify_canary` of `common/observability/canary_verify.py` read them); the service key is `infra_service_id`, not `service`; the row of the new line has no `STATUS_CACHE_TTL_SECONDS`; `HEAD /api/health` answers 405.

## [4.17.1] - 2026-12-18

Use 4.17.1 and not 4.17.0 (see the note at the top of 4.17.0).

### Fixed

- **`telemetry`**: `redact(..., extra_secrets=...)` hides the extra values one after the other, the longest first, as 4.16 did and as the declared secrets do. One regex over all of them took the leftmost match and left part of an overlapping value (`redact("abcde", extra_secrets=("abc", "bcde", "a"))` printed `[REDACTED]de`; it prints `[REDACTED][REDACTED]` again) (`#413`, S2 review).
- **`telemetry`**: A token after a JSON unicode escape is hidden. `\u003cghp_...` (a JSON encoder writes `<` so) and `\u0020ghp_...` leaked from 4.16.10 on, because the last hex digit of the escape counted as a letter of the token. A letter, a digit, `_` or `-` before the prefix still keeps the word whole (`risk_free_rate`) (`#413`).

## [4.17.0] - 2026-12-18

**Do not adopt 4.17.0; use 4.17.1.** `redact(..., extra_secrets=...)` of 4.17.0 hides less than 4.16.10 when two extra values overlap: `redact("abcde", extra_secrets=("abc", "bcde", "a"))` prints `[REDACTED]de` (4.16.10 and 4.17.1: `[REDACTED][REDACTED]`). Callers pass URLs and DSNs as extra values. The tag stays; no App or infra2 pins 4.17.0.

### Added

- **CI**: the reusable workflow `.github/workflows/app-release-tag.yml` and `scripts/app_release_tag.py` cut the release tag of an App on the newest `main` commit whose own Preview check passed (read from the `delivery-ledger` branch of `infra2`), and give the images of that commit the tag in the same run (`#423`, T1). It adds no public Python name. See `docs/app-release-tag.md`.
- **`delivery`**: `delivery.TRAIN_SLOT_CELLS`, a read-only map from each slot that the release train runs (`preview_gate`, `smoke`, `staging_gate`, `prod_gate`, `scheduled_audit`) to its cells. It is derived from `stages.yaml`, and `check-hooks --strict-train` and `doctor` read it in place of a literal list of cells. The `doctor` detail of `hooks_train_slots` is now `each train cell has a check` (#418).

### Changed

- **`delivery` / `config`**: `RuntimeHooksManifest.from_dict` / `from_file` and `EnvironmentManifest.from_dict` / `from_file` default to `strict=True` (`#413`, S3). An unknown key or a retired cell (`write` for `writes`) fails `delivery run`, `check-schema --manifest`, `delivery doctor`, `assert_env` of a path and the Canary reads, and the error names the key; the tolerant read dropped it silently. Upgrade: a reader of a manifest that another repository wrote with another SDK version passes `strict=False` (infra2: `common/deploy/stage_hooks.py`, two reads, and `common/deploy/schema_gate.py`). An App that reads its own manifest changes nothing: the committed manifests of truealpha and finance_report at `main` pass strict.
- **`config` / `telemetry` / `service` / `storage` / `llm`**: A log shows the key of a declared variable, not its value (`#413`, S2). `assert_env`, `Telemetry.init(manifest=...)` and `init_service(manifest=...)` register every variable of the manifest; `redact()` prints `[REDACTED:<NAME>]` for the value of a declared variable (a hit by pattern stays `[REDACTED]`). A secret value is hidden everywhere as before, now with its key; the value of another variable (8 characters or more, not one plain word or number, not an identity value) is hidden as a whole token in log text and exception bodies, not in spans, metrics or analytics events. A URL value is also hidden without its credentials. `model_dump()` and `model_dump_json()` of each model with a `repr=False` field (`Postgres`, `Redis`, `S3`, `LlmSettings`) give `[REDACTED]` for that field; `model_dump(context={"reveal_secrets": True})` gives the value, and `model_validate` of a masked dump raises instead of loading the placeholder as a credential. Upgrade: a log search or alert that matches the value of a declared variable, or the text `[REDACTED]` for a secret value, matches the key placeholder `[REDACTED:<NAME>]` now; code that reads a secret through `model_dump()` reads `to_dict(reveal_secrets=True)` or the attribute instead.
- **`delivery`**: The need token `recorded_llm` is removed, and `real_llm` is no longer a capability of `preview.post` (`#409`). No check of finance_report, truealpha or `canary/todo` at `main` declares either token with a `preview.post` cell: the five `real_llm` checks of finance_report name `scheduled_audit` only. Upgrade: a manifest that lists `recorded_llm` in `needs`, or that places a `real_llm` check in `preview.post` through `cells` or `cells.add`, fails the read in both modes (`strict=True` and `strict=False`); use `code` or `running_service`. A check that needs `real_llm` and names no `cells` is no longer placed in `preview.post` by default; it still runs in `staging.post`, `prod.post` and `scheduled_audit`, and if that leaves it no cell, the read fails. Measured over every tag of finance_report and truealpha (`strict=False`): 7 finance_report tags (`v0.2.92` to `v0.2.98`, the check `preview_minimum_e2e`) parsed before and do not parse now; no v0.3.x tag of finance_report and no tag of truealpha changes. A copy of such a manifest in a consumer test (infra2 `common/tests/test_reconcile_iac_inputs.py`, `_REAL_FR_HOOKS_MANIFEST_JSON`) must drop `real_llm` from the needs of `preview_minimum_e2e` before the consumer adopts this release.
- **`delivery`**: `real_llm` is no longer a capability of `prod.post` (`#409`; infra2#2181: a production deploy makes no real model call). `real_llm` stays a capability of `staging.post` and `scheduled_audit`. Upgrade: a manifest that lists a `real_llm` check in `cells.add` of `prod.post` fails the read in both modes (`strict=True` and `strict=False`); a check that needs `real_llm` and names no `cells` is no longer placed in `prod.post` by default, and if that leaves it no cell, the read fails. Measured over every tag of finance_report and truealpha (`strict=False`): no tag resolves to different cells.

### Removed

- **`delivery`**: `delivery surface --sha-field` is removed (`#413`, S4). It compared a second SHA field of a health payload. No App, Canary or starter passes it (truealpha and finance_report at `main`: no hit). Upgrade: a `surface` call that still passes it exits 2, because argparse refuses the option; drop it. There is no replacement: a second SHA is checked by exposing it as `git_sha` of a `--component` health URL. The private `_probe_surface` and `_evaluate_surface_health` lose their `sha_fields` parameter; `surface` with no `--sha-field` returns the same result as before on 25920 payload and expectation combinations.

## [4.16.10] - 2026-12-18

### Fixed

- **`starter`**: `migrations/script.py.mako` is added, so `alembic revision` works in a copy of the starter. The CI job `starter-copy` copies `starter/` out, locks it against the wheel of the run, builds and starts it with PostgreSQL, reads `/health` and `/api/health`, and adds a revision (`#413`).
- **`telemetry` / `config`**: `redact()` no longer cuts a plain word that contains a token prefix (`risk_free_rate` was `ri[REDACTED]`): a prefix (`sk-`, `op_`, `ops_`, `ghp_`, `github_pat_`, `AKIA`, `eyJ`) needs a character before it that is not a letter, digit, `_` or `-`, except after an escape (`\n`, `\t`, `\x22`, `%22`). A token glued to an identifier (`auth_sk-...`) is no longer masked by this pattern. A later `assert_env(manifest, environ=...)` or `Telemetry.init` no longer drops the secret values that an earlier call registered; the registered values only grow.
- **`service`**: `/health` encodes the `health_extra` result with FastAPI `jsonable_encoder` (a `datetime` is an ISO string, not HTTP 500). An object of a type that is not JSON data, a value that cannot be encoded, and a `NaN`, infinite number or lone surrogate make the answer HTTP 200 with `status: degraded`; the public body never shows the attributes of an object.
- **`delivery`**: `check-schema --sql-migrations-dir` on a directory with no `.sql` file exits 3 (not evaluated) instead of 0 with `checked: ["sql_migrations"]`; with a database, `sql_migrations` is not in `checked` for such a directory.
- **`http`**: `request_with_retry` sends one attempt through a client from `create_http_client` or `create_async_http_client` with `max_attempts > 1`, so `max_attempts=3` on both sends 3 requests, not 9. The retry keywords of the call (`max_attempts`, `retry_statuses`, `retry_non_idempotent`, `sleep`, the backoff) are ignored for such a client; its own settings decide. A client with `max_attempts=1` keeps the retries of the function.

## [4.16.9] - 2026-12-16

### Added

- **`storage`**: Add `Postgres.read_connection()` yielding a pooled autocommit (non-transactional) connection with monkeypatch-safe direct fallback (`#407`).
- **`delivery`**: Default `delivery surface` `--url`, `--expected-version`, and `--expected-sha` from `APP_URL`, `APP_VERSION_REF`, and `APP_COMMIT_SHA` when omitted (explicit CLI flags win; fails closed when both `--url` and `APP_URL` are unset) (`#407`).
- **`canary/todo`**: Add idempotent Class-A additive Alembic migration `0002_todo_worker_check_idx` (`ix_todos_completed_created_at`) and run `worker` by default in `canary/todo/compose.yaml` (`#407`).

### Changed

- **`_core` / `http` / `delivery`**: Extract stdlib-only `Retry-After` parsing and exponential backoff into `_core`, wire `httpx` retry transports and mounts via public constructor arguments without post-init private attribute mutation, and deduplicate retry loops (`#407`).
- **`storage` / `telemetry` / `service` / `llm`**: Replace brittle `psycopg.connect` identity check and remove unnecessary private-attribute monkeypatches and helpers (`#407`).
- **`canary/todo`**: Switch `stack_check.py` post-recovery check to `delivery surface`, move browser-only `NEXT_PUBLIC_*`/`OPENPANEL_*` env reads out of `CanarySettings` into `ui.py` (regenerating `env.manifest.json`), and replace VCR cassettes with an in-process Z.AI HTTP stub (`#407`).

### Removed

- **Bloat cleanup**: Remove `pytest-recording` / `vcrpy` and `canary/todo/tests/cassettes/`, unused `_TimedCoroutine` / `_SyncProbeHandle` CPU profilers in `canary/todo/app.py`, duplicate `additive_not_null_no_default` parameter in `_schema_gate.classify_rollback`, dead `#338` public-name census links, and custom AST/doc-prose regex guards in `tests/test_architecture_guards.py` (`#407`).

## [4.16.8] - 2026-12-16

### Fixed

- **`delivery`**: Enforce exact equality against `--expected-version` for `--sha-field` values in `delivery surface` when `--expected-sha` is omitted (`#403`).

## [4.16.7] - 2026-12-16

### Changed

- **`canary/todo`**: Reuse module-level pooled `Postgres` (`pooled=True`) and `Redis` (`pooled=True`) singletons across checks and todo queries, closing them cleanly on FastAPI lifespan shutdown; isolate concurrent async coroutine `cpu_ms` measurement and preserve thread CPU time on probe timeouts and exceptions (`#374`).

### Removed

- **Census cleanup**: Remove redundant `scripts/public_name_census.py`, `.github/workflows/public-name-census.yml`, and `tests/test_public_name_census.py` now superseded by `tests/test_contract_freeze.py` (`#403`).

## [4.16.6] - 2026-12-16

### Added

- **`config`**: Support `exclude_envs` on `assert_env(...)` and repeatable `--exclude-env VAR` on `python -m infra2_sdk.config assert` for multi-role worker containers (failing closed if an excluded env name is unknown to the manifest) (`#406`).
- **`storage`**: Support `Redis.probe(..., pooled=True)` (`pooled=False` closes single-use connections immediately in `finally`) (`#406`).

### Changed

- **`analytics` & `telemetry`**: Sanitize `profile_id` in `analytics.track_event` against PII/registered secrets; extend log key redaction (`cookies`, `prompt`, `provider_body`, `provider_response`) and `sk_` secret token prefixes; scrub `resource.attributes`, `scope.attributes`, and exemplar attributes in metric export (`#406`).
- **`storage`**: Unify `?options=...` merging in `merge_postgres_options` across `Postgres._connect_target`, `Postgres.probe(pooled=False)`, and `_schema_gate`; add `weakref.finalize` cleanup and running-loop keying to `Redis`, and `boto3.client` factory-identity invalidation + `weakref.finalize` to `S3` (`#406`).
- **`delivery`**: Support direct `.json` component version endpoints (e.g. `/frontend-version.json`) and forward `http_get` across all targets in `delivery surface`; compare live PostgreSQL column types in `check-schema --sql-migrations-dir` so already-applied historical `ALTER COLUMN TYPE` migrations clear cleanly; enforce fail-closed rejection of retired cells in both list and dict `cells` under `strict=True` (while preserving `strict=False` rollback stripping) (`#406`).
- **Surface SSOT & docs cleanup**: Merge `tests/public_surface.json` and `tests/test_contract_coverage.py` into `tests/contract_freeze_baseline.json` + `tests/test_contract_freeze.py`, share identity CLI flags between `poll` and `surface`, and fix stale 7-module/7-cell documentation references across `CONTRIBUTING.md`, `README.md`, `docs/`, and `canary/todo/README.md` (`#406`).

## [4.16.5] - 2026-12-16

### Added

- **`http`**: Add `http.request_with_retry` supporting sync and async `httpx` clients, `around_attempt`, `should_retry_response`, `sleep` override, `Retry-After` capping, and explicit option validation (`#404`).

### Changed

- **`http`**: Pre-read transport responses (`resp.read()` / `await resp.aread()`) before `around_attempt` or `should_retry_response` inspect response content (`#404`).
- **`llm`**: Extract nested `error.code` / `error.type` into `provider_error_code` / `provider_error_type` and compute `response_sha256` + `response_byte_length` onto `ModelAPIError` before scrubbing raw provider text (`#404`).
- **`canary/todo`**: Wire `request_with_retry` in `canary/todo/worker.py` (`#404`).

## [4.16.4] - 2026-12-15

Final, zero-dead-symbol consolidation of the `4.16` contract across all 8 MECE modules (31 public symbols) verified across the 4-repository consumer set (`infra2-sdk`, `infra2`, `finance_report`, `truealpha`) (#398).

### Added

- **`analytics` (new stdlib-only module)**: Split product analytics out of `telemetry` into `infra2_sdk.analytics` exporting `track_event` and `flush_analytics`, backed by a lazily started bounded queue (`maxsize=1024`), `atexit` drain, and `groups.analytics` in `shared_env.yaml`.
- **`config`**: Add `python -m infra2_sdk.config check-manifest <manifest_json> [--against <other.json>...]` for strict handwritten manifest validation and cross-manifest attribute parity.
- **`delivery`**: Export `run_hook_process` with session-isolated `pgid` cleanup; add `--expected-digest` and repeatable `--expect-status METHOD:/path=CODE[,CODE2]` to `delivery surface`; add live-catalog and offline git-diff `sql_migrations_dir` scanning in `delivery check-schema`.
- **`service`**: Add optional `image_digest: str | None = None` to `_HealthResponse` OpenAPI schema (`canary/todo/app.py` forwards `image_digest` on `/api/health`) and flush analytics alongside OTLP on FastAPI shutdown.

### Changed

- **`delivery`**: Unify `poll` and `surface` onto one engine enforcing exact `==` `--expected-version` and hex-only `--expected-sha`. Refactor `stages.yaml` to strictly 5 linear `stages` (`0..4`) plus top-level `operational_flows.staging.provider_regression` and 10 active `cells` (`preview.pre` and `preview.operation` moved to `_RETIRED_CELLS` and stripped on `strict=False` rollback reads).
- **`config`**: Make `assert_env(..., tier=None)` fail closed on unrecognized `ENVIRONMENT` values or unset `ENVIRONMENT` when `required_in` constraints exist; strip legacy `preview_exclude` on `strict=False` rollback reads via internal `_EnvironmentField` (removed from `__all__`).
- **`telemetry`**: Single-pass `LogRecord` scrubbing shared between JSON stdout and OTLP logs while preserving native `exc_info` (`exception.type`/`message`/`stacktrace`); add sensitive metric attribute redaction on OTLP metric export.
- **`http` & `storage`**: Default `propagate_trace=False` in `create_http_client` / `create_async_http_client`; lazily cache reusable clients on `Redis` with `.close()` and context-manager cleanup.
- **`starter/` & `canary/todo/`**: Bake and verify 40-hex `GIT_COMMIT_SHA` in Dockerfiles and `starter/ci.yml`, reuse pooled `Postgres` in `starter/app.py`, and add multi-repo `--consumer-repo` + `--require-zero-unused` AST verification to `scripts/public_name_census.py`.

### Removed

Verified zero external callers before direct removal (`v4.16.4` is final on `4.16.Z`):

- **`config`**: `config.EnvironmentField` (now private `_EnvironmentField`; construct manifests via `EnvironmentManifest.from_model` or `EnvironmentManifest.from_dict`) and `preview_exclude` attribute.
- **`telemetry`**: `telemetry.track_event` (moved to `analytics.track_event`), `telemetry.openpanel_script_snippet` & `telemetry.browser_otel_script_snippet` (application SSR UI), and `Telemetry.set_log_context` / `Telemetry.get_log_context` / `Telemetry.clear_log_context` (use `bind_log_context`).
- **`delivery`**: `delivery.BOARD_METRICS`, `delivery.BoardMetric`, `src/infra2_sdk/data/board.yaml`, `--check-mcp-unauth` (use `--expect-status POST:/api/mcp/=401`), and retired preview aliases (`"pr"`, `pr-N`, `pr_N`) in `_core` / `docs/frontend.md`.

## [4.16.3] - 2026-12-15

### Fixed

- **`delivery`**: Reject `"unknown"` sentinel values (case-insensitive) in `delivery surface --sha-field` presence and expected-SHA checks (`#397`).

## [4.16.2] - 2026-12-15

Addressed config CLI ergonomics (`--include-shared-env`, `assert --deployed`), `Postgres` connection pooling (`psycopg-pool`), the standalone `starter/` template, and Canary daemon-thread probe/cold-start hardening; zero breaking changes.

### Added

- **`config`**: Expose `--include-shared-env <group>...` on `python -m infra2_sdk.config {export|check}` (forwarding to `EnvironmentManifest.from_model(..., include_shared_env=...)`), and add `python -m infra2_sdk.config assert <manifest_json> [--tier <tier>] [--deployed]` for fail-closed container startup checks without inline Python wrappers.
- **`storage`**: Bundle `psycopg-pool>=3.2,<4` in `[postgres]` / `[all]` and add thread-safe connection pooling on `Postgres` (`pool_min_size`, `pool_max_size`, `pool_timeout`, `.pool()`, `.connection()`, `.close()`, `Postgres.close_pools()`, context-manager cleanup, monkeypatch-safe direct fallback, and `.probe(..., pooled=False)`).

### Changed

- **`starter/` (#392)**: Split a standalone minimal new-App skeleton (`starter/`, exact target filenames, default `/api/health`, `required_in`, built-in `delivery surface`) out of `canary/todo/`, removing `canary/todo/{Dockerfile.starter,starter-ci.yml,tests/test_starter_templates.py}` and testing `starter/` directly via `delivery doctor` and `delivery run local.pre`.
- **`canary/todo`** (#390): The Canary follows the 4.16 App pattern.
  - `runtime-hooks.manifest.json` declares `schema_check`; `stack_check.py` runs `check-schema --manifest`.
  - `Dockerfile.starter` copies both manifests and names the dependencies and file renames of an App.
  - `starter-ci.yml` builds the image on a pull request without a push, does not cancel push runs, checks that a tag is on `main` with a full clone, sets `provenance: false` and `sbom: false`, and keeps `ci-pre.json`.
  - A blocked sync probe no longer holds `run_all_checks()` past `CHECK_DEADLINE_SECONDS`: each probe runs in a daemon thread instead of the default executor that `asyncio.run()` joins (#374).
  - `gate.py --cold-start-seconds N` polls through 502/503/504 and connection errors for up to N s instead of stopping after 3 tries.
  - `README.md` and `docs/delivery.md` drop stale text (`ci.post`, `4.15.x`, the `DATABASE_URL` start claim) and give the exact `--cwd`, `--json` and `--source` options.
  - The Canary tests pass without `uv run` (`test_gate.py` puts the interpreter of the test first on `PATH`), and new tests cover the hung probe, the cold-start 503 window, `validate_startup_environment`, `worker.py --validate-env` and the Starter templates.

## [4.16.1] - 2026-12-11

### Changed

- **`canary/todo`**: Split `canary/todo/Dockerfile` with a `deps-export` stage (`uv export --locked --no-dev --no-emit-project ...`) so the 272 MB third-party dependency layer stays cached across routine SDK version bumps.

## [4.16.0] - 2026-12-11

Freezes the `4.16` minor line public contract (`#386`, `#382`), removes `ci.post` leaving the 12 MECE cells in `stages.yaml`, adds `delivery surface`, per-cell aggregate budget validation in `delivery doctor`, `EnvironmentField.required_in`, `init_service(..., include_api_health=True)` default, tolerant runtime reads (`strict=False`), `--manifest` / `--hooks-manifest` aliasing on `check-schema`, and CI contract freeze guards.

### Added

- **`config`**: Add `EnvironmentField.required_in: tuple[EnvironmentTier, ...] = ()` and enforce `required_in` in `assert_env(..., tier=None)`; add `strict: bool = False` tolerant read / strict author separation on `EnvironmentManifest.from_dict()` / `from_file()` (strict in `config check` and `delivery doctor`).
- **`delivery`**: Add `python -m infra2_sdk.delivery surface` CLI (`--url`, `--component name=url`, `--expected-sha`, `--expected-version`, `--sha-field`, `--check-mcp-unauth`, retry heartbeats, `--json`).
- **`delivery`**: Add per-cell aggregate budget validation in `delivery doctor`, add `strict: bool = False` on `RuntimeHooksManifest.from_dict()` / `from_file()` (strict in `delivery doctor` and `check-hooks`), and accept `--manifest` alongside `--hooks-manifest` on `delivery check-schema`.
- **`service`**: Default `include_api_health: bool = True` in `init_service(...)` so both `/health` and `/api/health` (`include_in_schema=False`) mount unless disabled or already registered on `app.routes`.
- **Tests**: Add `tests/contract_freeze_baseline.json` and `tests/test_contract_freeze.py` enforcing the `4.16.Z` contract freeze and Invariant 5 boundary.

### Changed & Removed

- **`delivery`**: Remove `ci.post` from `stages.yaml` (retaining the 12 MECE cells); strip all 4 retired phantom cells (`local.operation`, `local.post`, `ci.operation`, `ci.post`) in `_CellOverrides`.
- **`canary/todo`**: Tune `local.pre`/`ci.pre` check budgets, wire `delivery surface` in `canary/todo/stack_check.py`, pass `include_api_health=False` in `canary/todo/app.py`, and re-export `canary/todo/env.manifest.json`.

## 4.15.16 - 2026-12-11

Freezes the `v4.15.16` contract baseline across all 7 modules cleanly without breaking `v4.15.x` consumers: prunes 3 phantom cells in `stages.yaml`, adds explicit `CheckRow.cells` lists, closes the N-1 `NOT NULL` schema gate gap and adds `--hooks-manifest` to `check-schema`, adds opt-in `include_shared_env` and tier-aware `assert_env`, retains deprecated `preview_exclude` on `EnvironmentField` for `v4.15.15` manifest compatibility, and adds `Telemetry.*_log_context`, optional `S3.endpoint_url`, and `init_service(..., include_api_health=...)` (#386).

### Added

- **`config`**: Opt-in `include_shared_env: Sequence[str] = ()` on `EnvironmentManifest.from_model()` to include non-sensitive (`sensitive: false`) keys from requested `shared_env.yaml` groups, support for `json_schema_extra={"required": True}` alongside code defaults (`has_default=True`), and tier-aware `assert_env(manifest, environ=None, *, tier=None)` allowing `required=True` + `has_default=True` fallback in `local_dev` and `local_test` (respecting `GITHUB_ACTIONS=true` as `github_ci`).
- **`delivery`**: Explicit `cells: [...]` list support on `CheckRow` (validating ownership, `writes` in `prod`, and capabilities directly without `needs` broadcasting), `--hooks-manifest` option on `delivery check-schema` pulling defaults from `manifest.schema_check`, and `ROLLBACK_CLASS_C` blocking when a pending migration adds a `NOT NULL` column without `server_default` or `identity` to an existing table.
- **`telemetry`**: Static context helpers `Telemetry.set_log_context(**fields)`, `Telemetry.get_log_context()`, and `Telemetry.clear_log_context()`.
- **`service`**: Opt-in `include_api_health: bool = False` on `init_service(...)` mounting `GET /api/health` (`include_in_schema=False`) alongside `/health`.

### Changed

- **`config`**: Deprecate `preview_exclude` on `EnvironmentField` (retained as `False` by default on the `4.15` line so `v4.15.15` manifests keep loading cleanly; removal deferred to `4.16.0`).
- **`delivery`**: Remove the 3 phantom cells (`local.operation`, `local.post`, `ci.operation`) from `stages.yaml` (leaving 13 real cells including `ci.post`), align stage enforcement descriptions and `pr_ci_p90_minutes` (`ci.pre`), strip deprecated phantom cell names from `CheckRow.cells` during migration, prepend the active Python venv `bin/` directory to `PATH` in `_runner.hook_env()`, and mark `board.yaml` (`BOARD_METRICS` / `BoardMetric`) deprecated in `docs/delivery.md`.
- **`storage`**: Allow `S3.endpoint_url: str | None = None` in direct construction (mapping `None` or `""` to `None` for standard AWS S3) while `S3.from_env()` still requires `S3_ENDPOINT`.
- **`canary/todo`**: Switch `canary/todo/runtime-hooks.manifest.json` to explicit `cells: [...]` lists (`0` `cells.remove` entries).

---

Earlier releases (`<= 4.15.15`) live in [GitHub Releases](https://github.com/wangzitian0/infra2-sdk/releases) and git tags.
