# Changelog

Versions follow the [README Versions](README.md#versions) rule. Release steps are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Unreleased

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

## 4.15.15 - 2026-12-11

Adds Control-Inversion manifest fields (`schema_check`, `preview_exclude`), `429` `Retry-After` backoff in `delivery poll`, blocking enforcement for `staging.post` and `prod.post`, write-once `:<7-hex>` registry guards with `imagetools create` release promotion, and PR CI matrix slimming (#382).

### Added

- **`config`**: Optional `preview_exclude: bool = False` field attribute on `EnvironmentField` and `EnvironmentManifest.from_model()` (defaults to `False`; existing manifests remain valid).
- **`delivery`**: Optional `schema_check` block (`metadata`, `imports`, `alembic_config`, `ignore_tables`, `image_repository`) on `RuntimeHooksManifest` for App-declared PostgreSQL schema gate metadata.

### Changed

- **`delivery`**: `_poll_until_healthy` / `_default_http_get` now handle HTTP `429` with `Retry-After` header parsing and jittered exponential backoff while preserving 2-tuple and 3-tuple `http_get` caller compatibility.
- **`delivery`**: Flip `enforcement` from `reports` to `blocks` for `staging.post` and `prod.post` in `stages.yaml`.
- **CI & Release**: Extend write-once `:<7-hex>` GHCR push/guard to `main` and `release/*` in `.github/workflows/ci.yml` and `canary/todo/starter-ci.yml`, promote `:<7-hex>` to `vX.Y.Z` via `docker buildx imagetools create` in `.github/workflows/release.yml`, run ruff, coverage, and a doc-only fast path on Python `3.12` in the Python `3.11`–`3.13` CI matrix, and drop `schedule:` cron from `.github/workflows/public-name-census.yml`.

## 4.15.14 - 2026-12-10

Adds SDK default hooks inheritance (`inherit: "sdk"`), lazy-imports `pydantic_ai` in Canary Todo (`-25.8 MiB` RSS), sets `PYTHONDONTWRITEBYTECODE=1`, and removes retired `canary-preview` slot routing (#381, #383).

### Added

- **`delivery`**: `"inherit": "sdk"` in `runtime-hooks.manifest.json` puts two default checks before the checks of the manifest: `smoke` (the three `*.operation` cells; `poll` of `/api/health` until the App serves `APP_VERSION_REF`) and `health` (`preview.post`, `staging.post`, `prod.post`, `scheduled_audit`; `poll` of `/api/health`). A check of the manifest with the same id replaces a default check. A manifest without the line is as before: an empty train cell fails `check-hooks --strict-train`, and its error now names the line. `check-hooks` prints the ids of the default checks in `inherited`. An SDK release without `inherit` refuses a manifest that has it, so the SDK lock of infra2 moves to this release before an App manifest has the line, or in the same pull request as the Canary tag ([docs/delivery.md](docs/delivery.md)).

### Removed

- **`config`**: Remove retired `canary-preview` / `canary_preview` preview alias handling from `resolve_tier` ([#264](https://github.com/wangzitian0/infra2-sdk/issues/264), [#383](https://github.com/wangzitian0/infra2-sdk/pull/383)).

### Canary

- **`canary/todo`**: The hooks manifest inherits the default checks and writes no `smoke` row (8 written rows before, 7 now). Lazy-import `pydantic_ai.exceptions.UserError` inside `_prepare_todo_summary` to avoid loading `pydantic_ai` eagerly on boot, and add `PYTHONDONTWRITEBYTECODE=1` to `Dockerfile` and `Dockerfile.starter` ([#380](https://github.com/wangzitian0/infra2-sdk/issues/380), [#383](https://github.com/wangzitian0/infra2-sdk/pull/383)).

## 4.15.13 - 2026-12-10

Shortens the Canary unhealthy status cache TTL and retries transient 5xx responses on `/api/health` in the runtime gate (#378).

### Canary

- **`canary/todo`**: Cap cached failing `/api/canary/status` & `/api/health` verdicts at `3.0s` (`NEGATIVE_STATUS_CACHE_TTL_SECONDS`) while retaining `30s` caching for healthy verdicts, and retry transient `502`/`503`/`504` responses on `GET /api/health` within the 3-try budget in `canary/todo/gate.py` ([#374](https://github.com/wangzitian0/infra2-sdk/issues/374), [#378](https://github.com/wangzitian0/infra2-sdk/pull/378)).

## 4.15.12 - 2026-12-10

Shares one async HTTP client across Canary probe runs, records Canary thread CPU and event-loop lag stall telemetry, and updates Preview stage definitions to `merge_main` (#375, #376).

### Canary

- **`canary/todo`**: Share one `httpx.AsyncClient` across the three HTTP probes in `run_all_checks()`, record per-check `canary.wall_ms` / `canary.cpu_ms` and run-level `canary.max_loop_lag_ms` / `canary.loop_cpu_ms` span attributes, and log thread CPU/lag diagnostics on probe failures ([#374](https://github.com/wangzitian0/infra2-sdk/issues/374)).

### Changed

- **`delivery`**: Update the three Preview cells in `stages.yaml` to document `trigger: merge_main` for App `main` commit checks (`wangzitian0/infra2#2321`, `#376`).

## 4.15.11 - 2026-12-09

Adds local `delivery doctor` & `check-hooks --strict-train` diagnostics, rejects retired environment variable names in `config`, names missing variables in `S3.from_env()`, and evolves `canary/todo` into the copy-pasteable Starter template (`#372`, `wangzitian0/infra2#2306`).

### Added

- **`delivery`**: Added `python -m infra2_sdk.delivery doctor` to validate `env.manifest.json`, `runtime-hooks.manifest.json`, all 7 release-train slots (including `id="smoke"`), cell budgets, and check script paths locally, plus `check-hooks --strict-train` (`wangzitian0/infra2#2306`).
- **Starter templates**: Added `canary/todo/Dockerfile.starter`, `canary/todo/starter-ci.yml`, `canary/todo/compose.yaml` `worker` profile, business `GET /api/attachments/presign` example in `canary/todo/app.py`, default `INFRA_SERVICE_ID:-todo/app` in `canary/todo/compose.yaml`, and `docs/frontend.md` (`wangzitian0/infra2#2306`).

### Changed

- **`config`**: `validate_offline()` and `assert_env()` now reject retired environment variable names (`APP_ENV`, `IMAGE_TAG`, `SERVICE_NAME`) matching `infra2`, and `docs/config.md` updates the `shared_env.yaml` key count to 39 (`wangzitian0/infra2#2306`).
- **`storage`**: `S3.from_env()` now raises `ValueError` naming exact missing S3 environment variable(s) (`S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`) before Pydantic model validation (`wangzitian0/infra2#2306`).

## 4.15.10 - 2026-12-09

Keeps `/health` at HTTP `200` on liveness with `"degraded"` status and a closed safe `detail` vocabulary, and rejects `"degraded"` in `delivery poll` (#369).

### Changed

- **`service`**: `/health` now returns HTTP `200` when the process answers (liveness) instead of `503` on failing dependency checks, sets `status` to `"degraded"`, restricts public `checks[*].detail` and `reasons` to a closed safe vocabulary (`"ok"`, `"failed"`, `"timeout"`, `"in_progress"`), logs full redacted failure text once per evaluation, and adds `include_details=True` on `app.state.health_report(...)` (#369).
- **`delivery`**: `delivery poll` now explicitly rejects `status="degraded"` (even when `ok=true` is also present) (#369).

### Canary

- Updated `canary/todo/stack_check.py` and `canary/todo/tests/test_canary.py` for `/health` HTTP `200` + `status="degraded"` on Redis outage (#369).
- The release job keeps the image that the registry holds for a tag: a second run of a tag builds nothing and pushes nothing, and the job fails when the registry gives no clear answer (`scripts/registry_tag_digest.sh`, #324 Slice 11).

## 4.15.9 - 2026-12-08

Adds `telemetry.browser_otel_script_snippet` and shared env keys (`INFRA_SERVICE_ID`, `OPENPANEL_SCRIPT_URL`, `NEXT_PUBLIC_*`), fails closed on missing tables in `_schema_gate`, and closes Canary Todo S3 presign GET, worker `SIGTERM`, cold-start gate polling, and `env.manifest.json` gaps (#362); no public SDK name is removed.

### Added

- **`telemetry`**: `telemetry.browser_otel_script_snippet` emits a zero-dependency browser page-load OTLP/HTTP trace span script configured from `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`.
- **`config`**: Added `INFRA_SERVICE_ID`, `OPENPANEL_SCRIPT_URL`, `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`, `NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT`, and `NEXT_PUBLIC_GIT_SHA` to `shared_env.yaml` and `config.RuntimeEnvKey`.

### Fixed

- **`delivery`**: `check_schema` / `classify_rollback` now fail closed (`ROLLBACK_CLASS_A`, exit 1) when declared tables are absent under managed migrations with no pending migration.

### Canary

- `canary/todo/canary_settings.py` and `canary/todo/env.manifest.json` now declare all shared runtime, OTel, OpenPanel, and LLM variables (`GIT_COMMIT_SHA`, `SERVICE_VERSION`, `OTEL_*`, `LLM_*`, `INFRA_SERVICE_ID`, `NEXT_PUBLIC_*`).
- `canary/todo/app.py` executes a real HTTP GET on the presigned S3 object with cleanup; `ui.py` wires `browser_otel_script_snippet`; `worker.py` adds `--interval` loop with clean `SIGTERM` telemetry flush; `gate.py` adds `--cold-start-seconds` polling on startup.

## 4.15.8 - 2026-12-08

Fixes `telemetry.openpanel_script_snippet` queue stub (`[].slice.call(arguments)`) so OpenPanel `op1.js` v1.1.0 executes `setGlobalProperties` without `s.slice is not a function`; no public SDK name is added or removed.

### Fixed

- **`telemetry`**: `telemetry.openpanel_script_snippet` now pushes real arrays (`[].slice.call(arguments)`) into `window.op.q` so `op1.js` v1.1.0 `s.slice(1)` queue replay executes `setGlobalProperties` and initializes `window.op` without throwing `TypeError: s.slice is not a function`.

## 4.15.7 - 2026-12-08

Adds `telemetry.openpanel_script_snippet` for OpenPanel `op1.js` `setGlobalProperties` support, switches Canary Todo to `INFRA_SERVICE_ID`, and removes periodic `canary_probe_completed` heartbeat noise; no public SDK name is removed.

### Added

- **`telemetry`**: `telemetry.openpanel_script_snippet` builds the HTML `<script>` bootstrap for OpenPanel browser `op1.js` using `window.op('init', ...)` and `window.op('setGlobalProperties', ...)` so `service`, `deployment_environment`, and `source` are not dropped by `op1.js` v1.x.

### Canary

- Removed the periodic `canary_probe_completed` event from `canary/todo` `/api/canary/status` to avoid high-frequency noise in OpenPanel (`infra2` `openpanel-roundtrip` owns ingest round-trip checks).
- The Canary reads its service key only from `INFRA_SERVICE_ID`, which infra2 sets in each App container and hook environment (#350, [infra2#2239](https://github.com/wangzitian0/infra2/issues/2239) slice 2). So one image of a line runs as the slot `platform/todo` and as the App `todo_v4_15/app`. `CanarySettings.infra_service_id` is required and has no default: `CanarySettings.from_environ`, `app.py` and `worker.py` stop without it, and the message names the variable and no value. `/api/canary/status` and `/api/health` report it as `service`. The hooks manifest `service` is `todo/app`. The rows `smoke`, `preview_gate`, `staging_gate`, `prod_gate` and `scheduled_audit` require `INFRA_SERVICE_ID`, and the gates pass `--service "${INFRA_SERVICE_ID:?...}"`. `gate.py --service` is required, so a gate always checks the key. This makes the gates stricter. `stack_check.py` sets the key to the manifest `service`. A test fails when the image, a manifest or `compose.yaml` holds `platform/todo` or `CANARY_SERVICE_ID`.
  - Removed: `CANARY_SERVICE_ID` and its default `platform/todo`, with no alias. Replacement: `INFRA_SERVICE_ID`. infra2 sets `CANARY_SERVICE_ID` in `platform/30.todo` today, and must set `INFRA_SERVICE_ID` before it pins this release; finance_report and truealpha do not use the Canary. The wheel does not change.

## 4.15.6 - 2026-12-07

Adds `telemetry.track_event` for non-blocking OpenPanel event tracking, wires OpenPanel end-to-end into Canary Todo, and fixes OpenTelemetry SDK 1.46+ compatibility; no name is removed.

### Added

- **`telemetry`**: `telemetry.track_event` sends non-blocking, PII-safe OpenPanel `/track` events configured via `OPENPANEL_CLIENT_ID`, `OPENPANEL_API_URL`, and `OPENPANEL_ENVIRONMENT` (added to `shared_env.yaml` and `config.RuntimeEnvKey`; [#352](https://github.com/wangzitian0/infra2-sdk/issues/352)).
- **Canary Todo**: emits `canary_probe_completed` and `canary_todo_created` via `telemetry.track_event`, embeds the OpenPanel browser init script in `ui.py` when `OPENPANEL_CLIENT_ID` and `OPENPANEL_API_URL` are set, and proves both in `canary/todo/stack_check.py`.

### Canary

- `canary/todo/env.manifest.json` comes back: the manifest of the 27 fields of `CanarySettings`, from `python -m infra2_sdk.config export`. 4.11.0 deleted it because no check kept it current. Now the check `env_manifest` (`python -m infra2_sdk.config check`) fails on a stale file in each code cell, as each App checks its generated manifest. infra2 does not read this file yet ([infra2#2239](https://github.com/wangzitian0/infra2/issues/2239), slice 4).
- `CanarySettings` declares the 4 shared variables that the Canary code reads: `PORT`, `ENVIRONMENT`, `CONFIGURATION_SHA256` and `LLM_API_KEY` (sensitive). Each takes its name from `validation_alias=RuntimeEnvKey.<name>`, as the settings of truealpha do. `app.py` and `worker.py` read them through `CanarySettings` only. The SDK components read their own shared variables: `LlmSettings.from_env` the LLM provider and models, `Telemetry` the OpenTelemetry variables, `init_service` the release identity.
- `gate.py --expected-version vX.Y.Z` names the infra2-sdk release of the slot: the `version` of `/api/health` equals `vX.Y.Z` and its `sdk_version` (the installed infra2-sdk) equals `X.Y.Z`. A commit, an empty value or `local` fails, and the rows `staging_gate` and `prod_gate` stop when `APP_VERSION_REF` is not set. This makes the gate stricter: it no longer accepts a `git_sha`. It holds the SDK check of the infra2 `probe_health.py --gate` (#247). infra2#2239 slice 3 compares the two gates on the same answers before infra2 deletes its copy.
- The `smoke` row reads `/api/health`, also when the URL ends in `/`: it is the one public route of a deployed slot: behind the platform router `/health` gets an SSO redirect, and the worker does not follow redirects. `stack_check.py` runs the command line of `smoke` against the local stack too, as the platform runs it (`delivery run` refuses an operation cell).
- `stack_check.py` reads the SDK standard as an App does: `RuntimeHooksManifest` and the cells of each `CheckRow` give the gates of `preview.post`, and the time limit of that run is the one of `delivery run` (the sum of the gate timeouts, at most the `CellPolicy` budget of `CELL_POLICIES`), plus 30 s.
- `gate.py` refuses a canary verdict more than 60 s in the future (clock skew slack). This makes the gate stricter.

### Release

- An older minor line gets patch releases from its branch `release/X.Y` (#350). `scripts/check_release_branch.sh` gives the branch of each tag: `main` for the line of `main` and newer lines, `release/X.Y` for an older line `X.Y`. `release.yml` refuses a tag on another commit, for example `v4.15.6` on `release/4.14` or on `release/4.15`, and a number with a leading zero. Only a tag on `main` becomes the latest GitHub release. `ci.yml` runs on a push to `release/X.Y` too, and each push run has the group of its commit, so a newer push does not cancel or replace it. `CONTRIBUTING.md` states the steps.

### Documents and census

- `docs/delivery.md` marks `STAGE_METADATA` (the infra2 runner reads it), `BOARD_METRICS` and `BoardMetric` (for the infra2 watchdog board): an App does not import them. The census of #338 shows such names in the row "for the platform", and fails when the Canary imports a name with that mark. A command is only a `-m infra2_sdk.<module> <command>` line, never an import line.
- `CONTRIBUTING.md`: changes wait in Unreleased; at most one release a day, except the fix of a broken release.

## 4.15.5 - 2026-12-03

Adds the delivery board definition; no name is removed.

### Added

- **`delivery`**: `src/infra2_sdk/data/board.yaml` defines each number of the delivery board: its level (train or App), unit, direction, goal and the source of the goal, window and formula. A number with no source for a goal has no goal: the board reports its trend. `delivery.BOARD_METRICS` loads it by id and `delivery.BoardMetric` is one number; `BoardMetric.meets()` compares a value with the goal. infra2 computes the numbers and its watchdog sends them each day and each week ([infra2#2234](https://github.com/wangzitian0/infra2/issues/2234)). The Staging pass rate goal is 14 green trains of the newest 20.

## 4.15.4 - 2026-12-03

No App pins 4.15 (finance_report and truealpha pin 4.14.4); the removal of `config.SHARED_ENV` changes the 4.15 line in place. The four parts of #324 in this release: the SDK defined one module for each need (MECE), a contract test for each public name and command, the default pipeline of an App (`delivery run`), and the Canary Todo on that pipeline with an image from the wheel.

### Canary pipeline

- The Canary Todo runs the default pipeline of the SDK: `delivery run local.pre` (`unit`) and `delivery run ci.pre` (`unit`, `stack`), and CI calls the second. `scripts/check_canary_standalone.sh` is removed: its checks are in `canary/todo/stack_check.py`, which also runs the gates of the App against the local stack (`delivery run preview.post --app-url ...`).
- One hooks manifest, `canary/todo/runtime-hooks.manifest.json`, service `platform/todo`: the pipeline checks of the repository and the checks after a deploy (`smoke`, `preview_gate`, `staging_gate`, `prod_gate`, `scheduled_audit`). The gates call `canary/todo/gate.py`, which checks what the App owns: `/api/health`, a fresh verdict, the service, the version and SSO on the LLM route. The platform checks its own facts (the image digest, the SDK pin) in its own code.
- The census of #338 reads the SDK commands of the Canary from its stack check, its manifest and the CI workflow.

### Added

- **`delivery`**: `python -m infra2_sdk.delivery run <cell>` runs the checks of one cell of `stages.yaml` from the runtime hooks manifest of the repository: the default pipeline of an App (`run local.pre` in a Git hook, `run ci.pre` in CI, `run preview.post --app-url ...` against a running App). It runs the `hooks` check of the SDK, then the checks of the App in order, inside the budget of the cell, with a clean environment and redacted output. A cell with no check of the App fails. See `docs/delivery.md`. The private module `_runner` holds the runner.

### Breaking & Removed

- **`config`**: `config.SHARED_ENV` is private. It had no user outside the SDK; `validate_offline()` and `assert_env` apply the `group` and `sensitive` flag of each shared variable, and `src/infra2_sdk/data/shared_env.yaml` lists them.

### Canary

- The Canary Todo image installs the built wheel, as an App does, not the source tree (#324 Slice 11). CI builds it from the wheel of the `package` job; a release builds it from the wheel of the GitHub release. `.dockerignore` keeps `src/` out of the build context, and `scripts/check_canary_image_sdk.sh` fails when the SDK in the image does not come from a `.whl`.

### Tests

- `tests/test_contract_coverage.py`: each public name and each command names its contract test; a new name or command without one fails. `tests/public_surface.json` holds the public names of the newest release; a name added or removed since then must be in this section, and the release PR updates the file.
- `test_cell_policies_are_the_stage_table`: each `CellPolicy` in `CELL_POLICIES` equals its cell in `stages.yaml`.

### Documents (MECE, #324)

- The README module table maps each need of an App to one module. Each module document has a "Not here" line that names the module of the next job. `test_each_need_of_an_app_has_one_module_and_each_module_one_need` checks both.

- `README.md` is the one entry: install, quick start (two examples that CI runs, `tests/test_readme_examples.py`), a module index and the version rule. Each module has one document, `docs/<module>.md`, with its public names, behavior and commands. `docs/app-integration-contract.md` and `init.md` are removed; their rules are in the module documents and in `CONTRIBUTING.md`, which also holds the release checklist.
- The guard test checks the README version and extras, a link to each module document, each public name in its module document, and each relative link. The live use of each public name by the Canary is #338, not a copied count.

## 4.15.3 - 2026-12-02

No App pins 4.15. The removals below change the 4.15 line in place, as 4.15.2 did with `/readyz`.

### Breaking & Removed

- **`service`**: `init_service()` mounts one health route, `/health` (200, or 503 when a check fails); `/livez` is removed. A container check that called `/livez` to prove that the process answers calls `/health` and accepts a 503 too, for example `curl -s -o /dev/null --max-time 5 http://127.0.0.1:8000/health`: with `curl -f` or `urlopen`, a failed dependency makes the container unhealthy, and a router can stop sending it traffic. The default `check_timeout_seconds` is 2 s (was 10 s); with `health_extra` an answer takes up to twice that. Give a probe a timeout of its own below it (the storage adapters connect in 5 s by default). `PROBE_PATHS` is `/health` and `/api/health`.
- **`llm` (#331)**: remove `llm.LlmError`, which 4.15.2 exported. A failed model request raises the provider error class of `pydantic_ai` (`ModelAPIError` and its subclasses), with the provider text removed from the object: the message is the class name, the HTTP status and the provider code. Catch the `pydantic_ai` classes.
- **`llm` (#331)**: each exception that is not a `ModelAPIError` passes unchanged, also through `stream_text()`. It can hold text of the model or of the provider: show its class name only.
- **`llm` (#331)**: `create_llm_agent()` refuses a `FallbackModel`; use the `ModelFallback` capability. `LlmSettings` refuses an API key that is not printable ASCII.
- **`telemetry` & `service`**: the standard OpenTelemetry variables configure the export, read by the OpenTelemetry classes. An export needs no infra2 identity, also in production; without an endpoint nothing is exported. Remove `Telemetry.init(environ=..., strict=...)`, `init_service(environ=..., strict_otel=...)`, `Telemetry.shutdown()` and the properties `tracer_provider`, `meter_provider` and `logger_provider`: use the `opentelemetry` API. OpenTelemetry shuts the providers down at process exit.
- **`llm` (#331)**: retries are the `RetryOnModelErrors` rules of `pydantic_ai`. Z.AI code `1312` with HTTP 429 is tried again; HTTP 400 with `1302` or `1305`, and an error event in a stream, are not. A provider wait longer than 8 s raises at once.

### Changed

- **`telemetry` & `service`**: a provider that the application set stays. The exporter of the SDK redacts span names, attributes, event names and attributes, link attributes and status text, as it redacts log records; the counts of dropped attributes, events and links stay. A span processor that the application adds sees the span before the redaction. Metric attributes are not redacted. `init_service()` keeps `auto_configure=False` for FastAPI, so `FASTAPI_OTEL_AUTO_CONFIGURE` adds no second exporter. The SDK shuts its three providers down together at exit and waits 5 s at most (OpenTelemetry waits 30 s for each). A second flush waits for a running one, then flushes again. An OTLP endpoint that is not an http(s) URL gives a warning and no export. `configure_logging` replaces only console handlers: a file handler stays. A flush (`Telemetry.force_flush`, the end of a `with` block, the shutdown of an `init_service` app) waits 5 s at most; the batch processors of OpenTelemetry do not stop at their timeout when no collector answers. `_telemetry_runtime.py` goes from 975 to about 420 lines.
- **`llm` (#331)**: the `pydantic_ai` provider owns the HTTP client (60 s default request timeout); the `llm` extra no longer needs `http`. `stream_text()` gives each delta when it arrives. Z.AI gets only `max_tokens`.

### Security

- **`ContractModel.to_dict()` and `to_json()`**: a field with `repr=False` (`Postgres.url`, `Redis.url`, `S3.access_key_id`, `S3.secret_access_key`, `LlmSettings.api_key`) is `[REDACTED]`. Pass `reveal_secrets=True` to get the value, also for a round trip through `from_dict(to_dict())`: without it, `Postgres` and `Redis` refuse the masked URL, and `S3` and `LlmSettings` accept `[REDACTED]` as the credential. Only the top-level fields are masked; no SDK contract holds another contract with a secret.
- **`http` retries**: only a timeout, a network error (`httpx.NetworkError`, `ConnectionError`) and `httpx.RemoteProtocolError` are tried again. A certificate that does not verify, another `OSError`, a bad URL and a proxy error are not.
- **`EnvironmentManifest.from_model()`**: a settings field with 2 or more environment names (`AliasChoices`) raises `ValueError`. Before, the manifest named only the first one.

### Canary Todo

- **Schema (#334)**: `canary_schema.METADATA` is SQLAlchemy metadata, the one source for the Alembic migrations (`canary/todo/migrations/`) and `delivery check-schema`. Run `alembic -c alembic.ini upgrade head` before the app; the app runs no DDL, and a request without the `todos` table gets HTTP 503. The first revision adopts a table that a platform made, with its rows, and has no downgrade. The dependency group `canary` holds SQLAlchemy and Alembic; the wheel does not depend on them. The standalone check runs `alembic check` and the gate with `--alembic-config`.
- **CORS (#336)**: cross-origin requests are allowed only when `ENVIRONMENT` is `local_dev` or `local_test`.

## 4.15.2 - 2026-12-01

### Breaking & Removed

- **`service` (#327)**: remove the `/readyz` route (`/livez` runs no check; `/health` runs checks with `cache_seconds` default `5.0`, sharing one concurrent evaluation and `app.state.health_report`); change `sse_response()` default unmapped error status to HTTP `503` (removing `UsageLimitExceeded` special-casing; use `on_error` to map custom statuses); drop the 16-thread probe semaphore in favor of refusing a second thread while a sync probe is still running.
- **`llm` (#328)**: remove the `usage_limits` parameter from `create_llm_agent()` (pass `usage_limits` to `agent.run()` or `stream_text()`).
- **`config` (#329)**: remove zero-caller `EnvironmentManifest.merge()` and `_MERGE_KEYS` (and their tests), redundant `as _...` private import aliases across all 7 public modules, pre-4.15 CLI/export tombstone assertions, and the hardcoded `== 31` check in `tests/wheel_smoke.py`.

### Added & Changed

- **`delivery` (#326, #329)**: export lazy immutable `STAGE_METADATA` (`policy_version`, `bootstrap_cap_seconds`, `stages`) from `infra2_sdk.delivery` (`30` -> `31` exports); update `check-schema` to three-state migration-aware decisions (no Alembic config / pending migrations / no pending migrations), add symmetric `--ignore-table` filtering preserving schema/enum scope, skip extension-owned objects, and include `migrations_managed`, `checked`, and `blocking_reason` in reports.
- **`llm` (#328)**: export `llm.LlmError` (`model_name`, `status_code`, `provider_code`, `retryable`, `retry_after`; preserving `pydantic_ai` provider/transport error bases when applicable, stripping original message/cause/context, and supporting pickling) and route retries through `RetryOnModelErrors` on `LlmError.retryable`.
- **`_telemetry_runtime` & `_core` (#329)**: extract OTLP provider/exporter/logging runtime (`OtelSettings`, `TelemetryProviders`, `JsonLogFormatter`, `_RedactingLogRecordProcessor`, `signal_endpoint`, `configure_logging`, `configure_telemetry`, `bootstrap_telemetry`) into `src/infra2_sdk/_telemetry_runtime.py`; update `telemetry` and `service` imports and DAG guards.
- **`canary` & `ci` (#329)**: split `pyproject.toml uv.lock` `uv sync --no-install-project` layer from `README.md`/`src` in `canary/todo/Dockerfile`, decouple `db-init` from `s3-init` in `canary/todo/compose.yaml`, tighten polling intervals in `scripts/check_canary_standalone.sh`, run `--cov` only on Python `3.12`, and parallelize `extras-smoke` in `.github/workflows/ci.yml`.

## 4.15.1 - 2026-12-01

### Fixed & Converged

- **`_core` & `shared_env.yaml`**: add `PORT` to `shared_env.yaml` (`runtime_identity`, 31 keys) and `RuntimeEnvKey`; set `hide_input_in_errors=True` on `ContractModel`; expand secret stem/quoted/delimited/URL-credential redaction (`_SECRET_KV_RE`, `_SECRET_ENV_RE`, `redact_url`); add shared `validate_positive_float()`; make `_GLOBAL_LOCK` an `RLock` for re-entrant provider lifecycle; isolate explicit OTLP exporter headers from ambient `OTEL_EXPORTER_OTLP_HEADERS`; force strict `ENVIRONMENT` when `OTEL_EXPORTER_OTLP_ENDPOINT` is active; preserve active OTLP `LoggingHandler` on root handler clear; guard `_RedactingLogRecordProcessor.on_emit` and `JsonLogFormatter`; reset OTel globals safely on shutdown; populate `release_info` (`CONFIGURATION_SHA256`, `IMAGE_DIGEST`, `RELEASE_ID`).
- **`config` & `telemetry`**: run `validate_offline()` inside `assert_env()`, redact `_main` errors, rebuild `EnvironmentManifest` cleanly under `runpy`, and use process-constant `_PROCESS_INSTANCE_ID` in `Telemetry.init()`.
- **`http` & `service`**: initialize `httpx` transports and proxy `_mounts` before wrapping retry transports; forward `**client_kwargs` and merge `event_hooks` in `create_http_client()` / `create_async_http_client()`; set `app._telemetry["auto_configure"] = False` in `init_service()`; read `PORT` via `serve(..., environ=...)`.
- **`storage`**: add `Redis.async_client()`, forward `S3.client(public=..., **kwargs)` overrides (uncached when `kwargs` provided), merge `Postgres.connect()` URL `?options=` with `statement_timeout`, use `ON COMMIT DROP` in temp probes, and unify `_run_probe()`.
- **`llm`**: wire `OpenAICompatibleProvider` for `provider="openai-compatible"`; manage SDK-owned `AsyncOpenAI` HTTP client close/reopen via `_ClientLease`; single-source `zai` `extra_body["max_tokens"]` normalization and per-run/context `model=` override wrapping via `_GuardedLlmModel` + `_InfraLlmCapability`; simplify `_ConfiguredAgent` to `iter()`.
- **`delivery` & `_schema_gate`**: preserve `schedule`-stage execution for `accepts_scale=False` checks; reject non-`off` checks resolving to zero cells; fail closed on non-JSON or missing health indicators in `delivery poll`; redact `check-schema` CLI errors and strip raw exception chains on `GateNotEvaluated`.
- **`tests` & `canary/todo`**: rewrite tests to black-box public-surface assertions enforced by `test_functional_tests_use_public_surface_only()`; remove shadow `sdk` fields from `CanarySettings`; add `scheduled_audit` hook and `zai_chat_body` VCR matcher; run `llm-stub` + `ENVIRONMENT=staging` in standalone compose (`scripts/check_canary_standalone.sh`).

## 4.15.0 - 2026-11-30

### Changed & Redesigned (60 -> 29 Exports Across 7 MECE Modules, Standard Open-Source Interfaces)

- **Strict module DAG (`7` public modules)**: split outbound HTTP into dedicated `infra2_sdk.http` and enforced one-way layering `_core` -> `_schema_gate`, `config` -> `telemetry` -> `http` / `service`, `storage` -> `_core`, `http` -> `llm`, and `delivery` -> (`_core`, `_schema_gate`) in AST architecture guards with zero lateral or reverse imports.
- **`_core` & data contracts**: moved lightweight `opentelemetry-api>=1.24,<2` into core dependencies so callers use native `opentelemetry.trace` / `opentelemetry.metrics` without SDK wrappers; bumped `shared_env.yaml` to `schema_version: 3` (30 Python SDK keys including sensitive `OTEL_EXPORTER_OTLP_HEADERS`, removing frontend-only keys); cleaned `stages.yaml`; restored 5-attribute issued identity enforcement (`OTEL_SERVICE_NAME`, `deployment.environment.name`, `infra.service.id`, `service.version`, `infra.iac.ref`) for `preview`/`staging`/`production` plus preview-over-staging resolution (`ENVIRONMENT=staging` with preview alias `deployment.environment.name`); bridged loaded `structlog.contextvars` alongside `bind_log_context`; unified init-snapshot + OTLP-header secret redaction; quieted `httpx`/`httpcore`/`botocore.credentials`.
- **`config` (7 exports)**: bumped `EnvironmentManifest.contract_version` to `3` with the pure 8-field `EnvironmentField` schema (removing `x_platform` and `_RETIRED_ENV_NAMES`); expanded `RuntimeEnvKey` (`OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_HEADERS`, plus all `storage`/`llm` keys) to all 30 `shared_env.yaml` keys; exported lazy read-only `SHARED_ENV`; unified `assert_env()` without `require_injected` split.
- **`telemetry` (4 exports: `Telemetry`, `bind_log_context`, `current_request_id`, `redact`)**: collapsed `init_worker`, `worker_run`, and `TelemetryProviders` into unified `Telemetry.init(...)` (supports both top-level init and `with Telemetry.init(...):` `SIGTERM`/flush context); removed custom `_Noop*` classes, `get_tracer()`, and `get_meter()` in favor of native `opentelemetry-api`; unified `request_id` across `bind_log_context` and `current_request_id()`.
- **`http` (3 exports: `RateLimitWindow`, `create_async_http_client`, `create_http_client`)**: extracted outbound HTTP concerns from `service` into `infra2_sdk.http`; moved retry/backoff/idempotency handling natively into `httpx` `BaseTransport`/`AsyncBaseTransport` (`max_attempts`, `retry_statuses`, `backoff_base`, `max_backoff`, `retry_non_idempotent`, `transport`) so callers invoke normal `.get()`/`.post()` directly.
- **`service` (4 exports: `ProbeResult`, `init_service`, `serve`, `sse_response`)**: moved `ProbeResult` from `telemetry` to `service`; removed `Dependency*`, `CallableCheck`, `HttpClientSettings`, and `probe_http()`; consolidated SSE into `service.sse_response()`; wired FastAPI `0.162+` native `app._telemetry` providers and `/livez`/`/readyz`/`/health`/`/api/health` exclusion; wrapped `build_middleware_stack` at the outermost ASGI layer; `serve()` defaults `port` from `PORT`.
- **`storage` (3 exports: `Postgres`, `Redis`, `S3`)**: replaced legacy function/settings helpers and the custom raw-socket Redis parser with three symmetrical standard-package adapters (`psycopg`, `redis` via `[redis]`, `boto3`) exposing `.from_env()`, `.probe(write=...) -> ProbeResult`, `Postgres.connect()`, `Redis.client()`, and `S3.client(public=...)` / `.ensure_bucket()` / `.presign_get()`, removing toy S3 CRUD wrappers (`put`/`get`/`delete`).
- **`llm` (4 exports: `DecodingSpec`, `LlmSettings`, `create_llm_agent`, `stream_text`)**: removed stack-frame walking, `_LLM_CONTEXT`, `_PENDING_SYNC_CALLER`, hardcoded `"glm-5.3-flash"` fallbacks, and FastAPI dependency; wired `http.create_async_http_client(max_attempts=1, propagate_trace=False)` into `AsyncOpenAI(max_retries=0)`; `LlmSettings.from_env()` reads `shared_env.yaml` keys and fails fast on missing `LLM_PROVIDER`/`LLM_API_KEY`; `create_llm_agent(call_site, ...)` requires explicit `call_site` and propagates `infra.llm.*` / `code.*` context from `bind_log_context` and `structlog.contextvars`.
- **`delivery` (4 exports: `CELL_POLICIES`, `CellPolicy`, `CheckRow`, `RuntimeHooksManifest`)**: moved the PostgreSQL schema/enum/Alembic gate from `storage` into private `_schema_gate` exposed via `python -m infra2_sdk.delivery check-schema`; preserved `CheckRow.checkout_lineage`; kept internal override models private; consolidated cell routing onto `CheckRow.resolve_cells()`.

### Removed / Moved -> Replacement

| Removed / Moved in `4.15.0` | Replacement in `4.15.0` |
|---|---|
| `config.RuntimeEnvKey.SERVICE_NAME`, `x_platform`, `require_injected`, `sensitive_env_names` | `config.RuntimeEnvKey.OTEL_SERVICE_NAME`, `config.SHARED_ENV`, pure 8-field `EnvironmentField`, `config.assert_env(manifest)` |
| `telemetry.init_worker`, `worker_run`, `TelemetryProviders`, `get_tracer`, `get_meter`, `ProbeResult`, `redact_text`, `require_issued_identity` | `telemetry.Telemetry.init()`, `opentelemetry.trace.get_tracer()`, `opentelemetry.metrics.get_meter()`, `service.ProbeResult`, `telemetry.redact()` |
| `service.create_*_http_client`, `request_with_retry`, `async_request_with_retry`, `service.RateLimitWindow`, `HttpClientSettings`, `sse_stream_response`, `llm.llm_sse_response` | `http.create_http_client(..., max_attempts=...)`, `http.create_async_http_client(..., max_attempts=...)`, `http.RateLimitWindow`, `service.sse_response()` |
| `service.DependencyCheck`, `DependencySpec`, `DependencyReport`, `CallableCheck`, `probe_http` | `service.init_service(..., checks=...)`, `service.ProbeResult` |
| `storage.PostgresSettings`, `RedisSettings`, `S3Settings`, `S3EndpointSettings`, `probe_*`, `*s3*` CRUD helpers, `check_schema_cli` | `storage.Postgres`, `storage.Redis`, `storage.S3` (`.from_env()`, `.probe()`, `.connect()`, `.client()`, `.ensure_bucket()`, `.presign_get()`), `python -m infra2_sdk.delivery check-schema` |
| `llm.llm_call_context`, `llm.redact_llm_error`, `llm.is_retryable_llm_error`, `llm.schema_sha256`, `DecodingSpec.to_model_settings` | `llm.create_llm_agent(call_site, ...)` + `telemetry.bind_log_context()` |
| `delivery.build_hook_env`, `delivery.run_cell`, `delivery.poll_until_healthy`, `delivery.resolve_check_cells`, `delivery.OverrideReason`, `delivery.CellOverrides` | `python -m infra2_sdk.delivery {check-hooks\|poll\|check-schema}`, `CheckRow.resolve_cells()` |

## 4.14.4 - 2026-11-30

### Removed & Cleaned

- `delivery`: delete superseded `delivery run-cell` CLI subcommand (plus private `_run_cell` runner plumbing) and unused `--follow-redirects` flag on `delivery poll`; promote `CellOverrides` and `OverrideReason` into `delivery.__all__` (`58` -> `60` exports), and reject `200 {"ok": false}` in `_poll_until_healthy()`.
- `config`: delete superseded `config validate` CLI subcommand (`export` and `check` remain; Python services use `assert_env()`).
- `storage`: delete unused `--alembic-script-location` and `--precondition` CLI flags and readonly SQL precondition runner from `check-schema`.
- `telemetry` / `llm` / `__init__.py`: make `TelemetryProviders._closed` non-init/non-repr, add `if _TYPE_CHECKING:` static module/version declarations in `infra2_sdk/__init__.py` with zero runtime import cost, and remove dead `.removeprefix("_HTTP")` calls in `llm.py`.
- `canary` / `docs`: verify `todos` schema + enum cast and S3 `presign_get_url` / `redact_presigned_url` / `is_not_found` invariants in Canary Todo, add `delivery poll` health hook, document SemVer `z`-bump default in `CONTRIBUTING.md`, and make `tests/test_architecture_guards.py` pass in isolation.

## 4.14.3 - 2026-11-30

### Fixed & Improved

- `docs`: revise core documentation (`README.md`, `init.md`, `docs/app-integration-contract.md`, `CONTRIBUTING.md`), restore `README.md#compatibility` (`#315`), and de-project `AGENTS.md` (`#314`, `#316`).
- `storage`: compare enum labels as sets in `_check_enums` so `ALTER TYPE ... ADD VALUE` order differences no longer trigger `ROLLBACK_CLASS: C` (`#304`), validate finite positive `connect_timeout`, add `--timeout` (default `15.0`) to `check-schema`, and exit `3` (`_EXIT_NOT_EVALUATED`) when `psycopg` is missing (`#316`).
- `delivery`: limit `_version_matches` prefix matching to 7–64 char hex SHAs, block `writes=True` `smoke` checks in `prod`, and clamp per-request poll timeouts to remaining deadline (`#316`).
- `service`: make `/livez` async, mark `/health` `status="unhealthy"` with `reasons` when `health_extra` raises, and reject non-finite or boolean limits in `HttpClientSettings` and `RateLimitWindow` (`#316`).
- `telemetry` / `_core`: restore `SIGTERM` and unregister `atexit` in `worker_run` even if `init_worker` fails, and preserve `ENVIRONMENT` when `require_issued_identity=True` without OTLP (`#316`).
- `llm`: preserve `zai` `extra_body["max_tokens"]` across agent-level `model_settings` merges, strip `LLM_API_KEY`, and capture caller frame info before `stream_text` spawns its producer task (`#316`).
- `canary`: remove redundant `canary` dependency group and `--extra http` from `canary/todo/Dockerfile` (`#314`).

## 4.14.2 - 2026-11-27

### Added & Cleaned

- `storage`: export `check_schema_cli()` in `infra2_sdk.storage` (`__all__`) so downstream runners can invoke the schema gate directly without `runpy` or `sys.argv` mutation (`57` -> `58` total exports).
- `ci`: remove redundant `uv sync --frozen` steps immediately before isolated `uv build` in `.github/workflows/ci.yml` and `.github/workflows/release.yml`.

## 4.14.1 - 2026-11-27

### Fixed

- `llm`: include HTTP `500`/`529` and `ModelServerError`/`ModelUnavailableError`/`ModelOverloadedError`/`ModelTimeoutError`/`ModelRateLimitError` in `is_retryable_llm_error()` while preserving terminal provider-code precedence (`1113`/`1310`).

## 4.14.0 - 2026-11-27

### Removed

- `config`: remove public `read_runtime_env()` from `infra2_sdk.config` (internal reads stay in `infra2_sdk._core`; consumers use `RuntimeEnvKey` and typed settings).
- `llm`: remove incompatible public `prompt_sha256()` and `request_sha256()` helpers (`60` -> `57` total exports across the 6 modules).

### Fixed & Improved

- `packaging`: add `uvicorn[standard]>=0.28,<1` to `[fastapi]` and `[all]` extras so `service.serve()` matches documented install requirements.
- `service`: set explicit `ProbeResponse`, `CheckDetail`, and `HealthResponse` OpenAPI titles (fixing underscore-prefixed schema names), add optional `base_url`/`headers`/`verify`/`propagate_trace` args to `create_http_client()`/`create_async_http_client()`, and remove private `_DependencyCheck` from `init_service()` signature.
- `llm`: check terminal Z.AI provider error codes before HTTP 429 in `is_retryable_llm_error()`, wire it as default `retry_on` in `create_llm_agent()`, and replace private `_ModelRole`/`_ThinkingLevel` annotations with public `Literal` types.
- `storage`: use monotonic clock for deadline checks in `probe_redis()`.
- `telemetry`: add `create_observable_gauge` and `create_up_down_counter` to `_NoopMeter`, and drop dead `set_global` parameter from `_core.bootstrap_telemetry()`.
- `hygiene`: alias-privatize all non-`__all__` module imports so `vars(mod)` exposes zero unexported public attributes, and enforce `vars(mod)` / OpenAPI / optional-extra parity in `test_architecture_guards.py`.

## 4.13.2 - 2026-11-27

### Fixed

- `config`: restore `EnvironmentField.aliases: tuple[str, ...] = ()` and duplicate/shared-name validators for `contract_version: 2` wire compatibility with existing serialized manifests.

## 4.13.1 - 2026-11-27

### Fixed & Cleaned

- `delivery`: send explicit `User-Agent` and `Accept: application/json` in `_default_http_get()` to avoid Cloudflare HTTP 403 blocks (#308).
- `service`: use `redact_text(str(exc))` in `sse_stream_response()` fallback error scrubbing instead of invalid `redact_url_credentials(str(exc), "")`.
- `config`: remove dead `EnvironmentField.aliases` field and unused alias checks.
- `canary` / `docs` / `tests`: clean `canary/todo/worker.py` docstring and unused binding, update docs to `v4.13.1`, and drop duplicate v4.12 tombstone loops covered by `test_architecture_guards.py`.

## 4.13.0 - 2026-11-26

### Added

- `llm`: add bounded single-producer `stream_text()`, `is_retryable_llm_error()` (HTTP 429/502/503/504 + ZAI provider codes `1302`/`1305`), automatic ZAI `extra_body["max_tokens"]` injection, JSON body parsing in `_extract_provider_code()`, and mid-stream upstream error redaction inside `_guarded_span()`.
- `service`: add fail-before-headers `sse_stream_response()` (`meta`/`delta`/`done`/`error` SSE frames) and `serve()`.
- `telemetry`: add `worker_run()` lifecycle context manager (unique `service.instance.id`, `SIGTERM` handler restore, forced flush and shutdown) and include `/api/health` in `_core.PROBE_PATHS`.
- `storage`: add optional `S3Settings.public_endpoint_url` (`S3_PUBLIC_ENDPOINT`), `presign_get_url()`, neutral `"sdk:probe:"` / `"sdk/probe/"` probe prefixes, and clearer missing-`alembic` application error messaging.
- `canary`: parameterize service identity, domain, Redis prefix, and S3 prefix on `CanarySettings` for multi-version `todo-vX-Y` slots, wire real SSE streaming on `/api/todos/summary`, and switch to `serve()` + `worker_run()`.

## 4.12.0 - 2026-11-26

### Removed

- Pruned 72 superseded, internal-only, single-repo, and control-plane-only exports across all six modules (`126` -> `54` public submodule exports) and enforced `dir(module) == __all__`:
  - `config`: removed `validate_env`, `EnvironmentValidation`, `EnvironmentConflictError`, `resolve_environment`, `RuntimeEnvironment`, `shared_env_contract`, `check_shared_env`, `is_preview_alias`, `FieldSource`, `MANIFEST_CONTRACT_VERSION`, `PLATFORM_OWNED_TIERS`, `EnvironmentManifest.render_markdown()`, `--markdown`/`--title`, and public `main`.
  - `telemetry`: removed `OtelSettings`, `configure_telemetry`, `configure_logging`, `JsonLogFormatter`, `bind_request_id`, `signal_endpoint`, `PROBE_PATHS`, `SignalKind`, and `REQUIRED_IDENTITY_ATTRIBUTES`; shared telemetry bootstrap lives in `_core.py`.
  - `service`: removed/privatized `run_probes`, `evaluate_health`, `HealthStatus`, `ProbeResponse`, `HealthResponse`, `DependencyCheck`, and `CheckOutcome`.
  - `storage`: privatized `normalize_postgres_dsn` and schema-gate internals (`check_schema`, `enums_from_metadata`, `check_enums`, `classify_rollback`, `EnumSchemaSpec`, `EnumDiscrepancy`, `EnumDiscrepancyKind`, `SchemaDiffReport`, `TableColumn`, `ROLLBACK_CLASS_*`, `EXIT_*`, `GateNotEvaluated`, `main`) behind `python -m infra2_sdk.storage check-schema`.
  - `llm`: deleted `create_llm_model`, `ModelRole`, `ThinkingLevel`, `vcr_llm_config`, `allow_vcr_model_requests`, recursive `FallbackModel` unwrapping, and privatized `_GuardedLlmModel`; `create_llm_agent` is the sole LLM entrypoint.
  - `delivery`: deleted `DeployOperation`, `DeployType`, `DeployRequest`, `record_verdicts`, and `--verdicts-out`, and privatized CLI/runner internals behind `python -m infra2_sdk.delivery {check-hooks|run-cell|poll}`.
- `packaging`: moved `dev` dependencies out of `[project.optional-dependencies]` into `[dependency-groups]`.

### Fixed & Hardened

- `__init__`: resolve `__version__` lazily on attribute access for zero import-time filesystem/metadata reads.
- `_core` / `storage`: prevent password strings such as `"postgres"` from corrupting `postgresql://` scheme prefixes in `redact_url_credentials`, add `--import` back to `python -m infra2_sdk.storage check-schema`, parameterize `probe_postgres(..., probe_table=...)`, align `S3Settings` path-style docstring, and fix `probe_s3` exception URL redaction.
- `config`: restore retired env rejection (`APP_ENV`, `IMAGE_TAG`, `SERVICE_NAME`) inside `EnvironmentManifest.validate_offline()`.
- `delivery`: expose `CELL_POLICIES` in `dir(infra2_sdk.delivery)`.
- `canary`: remove `service.run_probes` and redundant `asyncio.to_thread` wrapper in `canary/todo/app.py`, scrub DB errors on HTTP 503 responses, and exercise `TelemetryProviders`, `bind_log_context`, `create_async_http_client`, and `async_request_with_retry`.

## 4.11.2 - 2026-11-26

### Changed

- `canary`: pin `uvicorn[standard]` in `[dependency-groups].canary`, install dependencies with locked `uv sync` before source copy in `canary/todo/Dockerfile`, and bump version to `4.11.2`.
- `ci`: add branch/tag workflow concurrency controls in `.github/workflows/ci.yml` and `.github/workflows/release.yml`, and make release creation idempotent.

### Fixed

- `delivery`: normalize naive `now` timestamps in `OverrideReason.is_active()` and recompute remaining cumulative `budget_seconds` after `CheckRow.bootstrap` in `run_cell()`.

## 4.11.1 - 2026-11-26

### Fixed

- `config`: allow `sensitive=True` on `source="code"` fields that declare `composed_from` from a declared or Vault-backed secret (`EnvironmentManifest.validate_offline()`).
- `delivery`: return `()` from `resolve_check_cells(check)` while `check.off` is active.

## 4.11.0 - 2026-11-26

Deep repository cleanup, internal helper consolidation, Canary Todo deduplication, and function-level hardening across all six modules.

### Removed / Consolidated

- Merged single-caller internal modules `_schema_gate.py` -> `storage.py` and `_llm_runtime.py` -> `llm.py`, leaving `_core.py` as the sole internal helper module.
- Deleted obsolete scripts/examples (`scripts/render_env_contract.py`, `scripts/render_app_contract.py`, `examples/runtime_check.py`), redundant generated Canary manifests (`canary/todo/env.manifest.json`, `canary/todo/env-reference.generated.md`), duplicated Canary protocol/subprocess tests, and dead SDK symbols (`is_loopback_host`, `BOOTSTRAP_CAP_SECONDS`, `ErrorResponse`, `DependencyStatus.SKIPPED`, `LlmSettings.*_reasoning_effort`).
- Replaced hand-rolled PostgreSQL/S3/OTel/async-loop boilerplate in `canary/todo/app.py` and `worker.py` with direct SDK adapters (`storage.probe_postgres(..., verify_write=True)`, `storage.probe_s3(..., round_trip=True)`, `telemetry.get_tracer`/`get_meter`, `service.run_probes`, `service.create_http_client`).

### Fixed & Hardened

- `config`: real `shared_env.yaml` canonical casing and sensitivity checks in `check_shared_env`, strict `empty_ok` + `alias` handling in `validate_env`/`fingerprint`/`merge`, and shared `load_dotted_symbol` in `_core.py`.
- `telemetry`: precise secret log key filtering (`SECRET_LOG_KEY_RE`, preserving `input_tokens`/`output_tokens`/`s3_key`), OTLP `request_id` injection, `TelemetryProviders.force_flush()`, isolated `shutdown()`, and `get_tracer()`/`get_meter()`.
- `service`: restored FastAPI `0.162+` native telemetry probe exclusion & provider binding, fixed `_run_sync_probe` semaphore/thread leak and native async `CallableCheck` execution, added `async_request_with_retry()` and outbound `X-Request-ID`/`traceparent` injection.
- `storage`: wired `metadata` into `check_schema()` table & `ARRAY`/`TypeDecorator` enum inspection, excluded views/`alembic_version`, fixed enum/migration rollback gate logic and `psycopg` Alembic head check, unquoted percent-encoded Redis credentials, added `statement_timeout` + `verify_write` on `probe_postgres`, and cleaned S3 round-trip objects/clients.
- `llm`: fixed binary `bytes` SHA-256 hashing (`__bytes_sha256__`), preserved PydanticAI control-flow exceptions (`ModelRetry`, `UnexpectedModelBehavior`, etc.) and caller stream exceptions, cached duration histograms, and scrubbed VCR bodies.
- `delivery`: lazy `stages.yaml` loading (`CELL_POLICIES`), full Schema v3 `RuntimeHooksManifest` (`cells.add/remove`, `off`, `bootstrap`, `issue`, `artifacts_dir`), enforced `expires_at` and `writes=True` prod guard, decoded `TimeoutExpired` bytes stdout/stderr, and rolling-deploy `poll_until_healthy` improvements.

## 4.10.2 - 2026-11-26

Restores `CheckRow.bootstrap` execution and `CheckRow.checkout_lineage` on `RuntimeHooksManifest`, retires dead `_core.is_loopback_host` and `config.check_shared_env` unused lookups, enforces `SERVICE_NAME` in `check_shared_env`, and aligns release docs with `v4.10.2`.

## 4.10.1 - 2026-11-25

Hardens delivery cell resolution, hook environment scoping, and empty-permitted environment validation, and speeds up CI and release workflows.

### Fixed (4.10.1)

- `delivery.run_cell` fails closed when a cell matches zero checks and returns a failing `CheckVerdict`.
- `delivery.resolve_check_cells` keeps code-only and recorded-LLM checks in code-only `app` cells unless overrides include post-deploy cells.
- `config.validate_env` accepts an empty string for an `empty_ok=True` injected variable present in the environment.

### Added (4.10.1)

- `delivery.CheckRow` accepts `required_env` and `optional_env`, validated with the manifest env guard and scoped to selected checks in `build_hook_env` and `run_cell`.

### Changed (4.10.1)

- Switched `.github/workflows/ci.yml` and `.github/workflows/release.yml` to `uv` with frozen lockfile sync, single-job extras smoke testing, and Buildx GHA layer caching.
- Added `STATUS_CACHE_TTL_SECONDS` configuration to Canary Todo (`compose.yaml` sets `2` s) and `--no-build` reuse to `scripts/check_canary_standalone.sh`.

## 4.10.0 - 2026-11-25

MECE 6-module architectural consolidation, legacy shim purge, and full end-to-end Canary Todo alignment.

### Added (4.10.0)

- Flat 6-module public package layout (`infra2_sdk.{config,telemetry,service,storage,llm,delivery}`) backed by shared `ContractModel(pydantic.BaseModel)` in `_core.py`, removing `pydantic-settings` from core dependencies.
- `service.RateLimitWindow` wired into `canary/todo` `/api/todos/summary`, plus `telemetry.current_request_id()` correlation in `/api/health` and rate-limit responses.
- Clean 1:1 positive unit tests across all six modules plus Podman PostgreSQL enum/schema catalog coverage (`tests/test_storage_postgres_podman.py`) and architecture guards (`tests/test_architecture_guards.py`).

### Changed (4.10.0)

- Consolidated `runtime.{environment,config_schema}` into `config`, `runtime.otel` into `telemetry`, `fastapi` + `runtime.{health,http}` into `service`, `runtime.{postgres,redis,s3,schema_check}` (single `psycopg` connection, zero `psycopg2`) into `storage`, `runtime.llm` into `llm`, and `manifests` + `deploy` + `ci` into `delivery`.
- Cleaned `data/shared_env.yaml` to canonical schema v2 variables only; regenerated `docs/app-integration-contract.md` and `canary/todo/env.manifest.json`.
- Updated optional extras to `telemetry`, `http`, `fastapi`, `postgres`, `s3`, `llm`, and `all` across `pyproject.toml`, `canary/todo/Dockerfile`, `tests/wheel_smoke.py`, and `.github/workflows/ci.yml`.

### Removed (4.10.0)

- Removed single-consumer `infra2` control-plane modules (`capacity`, `ci`, `observability`, `refs`, `routing`, `rules/*`, `secrets`, `stage_record`, `transport`) and all legacy compatibility aliases/fallback branches/tombstone tests.

## 4.9.1 - 2026-11-25

Patch release: add stdlib RESP Redis probe, harden Phase 1A runtime/rules contracts, and align Canary Todo fail-closed readiness and standalone OTLP/fault verification.

### Added (4.9.1)

- `infra2_sdk.runtime.redis`: `RedisSettings`, `probe_redis` (`AUTH`/`PING` and optional `SETEX`/`GET`/`DEL` write roundtrip), and `redact_redis_error`.
- `data/shared_env.yaml` and `docs/app-integration-contract.md`: register `S3_PUBLIC_ENDPOINT`, `NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT`, and `NEXT_PUBLIC_GIT_SHA`.
- `canary/todo`: add `SERVICE_VERSION`, `IMAGE_DIGEST`, and `RELEASE_ID` to `CanarySettings`, add a local `otlp-stub` service in `compose.yaml`, and upgrade `scripts/check_canary_standalone.sh` to verify OTLP signals, CRUD, worker `/readyz`, fail-closed fault injection (`503 -> 200`), and offline compose/hook gates.

### Changed (4.9.1)

- `canary/todo/app.py`: replace hand-rolled Redis sockets with `infra2_sdk.runtime.redis.probe_redis`, integrate `probe_s3` in `_probe_s3`, wire `CANARY_DEPENDENCY_MANIFEST` multi-dependency checks into `init_service`, cache OTel meter instruments per provider, ensure `canary_todo_capability` enum column on `todos`, and make `/api/health` fail closed (`503` on unhealthy gating checks).
- `canary/todo/canary_settings.py` and `worker.py`: converge Redis config on `REDIS_URL`, default worker probe to `/readyz`, and align `ui.py` capability value with `canary_todo_capability`.
- Harden `rules.compose` (`x-vault: null`, `.fullmatch()`, explicit `browser_otel`), `secrets._render_line` placeholder order, `manifests` schema version & `--run-cell` checks, `runtime.health._SYNC_SEMAPHORES` (`WeakKeyDictionary`), `runtime.schema_check` (`psycopg2` cursor & error redaction), `runtime.config_schema` markdown trailing newline, `refs` PR refs, and cached `ci.load_delivery_stages()`.

## 4.9.0 - 2026-11-25

Minor release: the pre-deploy schema check accepts a pending migration that drops tables and their enum types (finance_report #3227).

### Added (4.9.0)

- `runtime.schema_check.cover_with_dropped_tables`: the contract-step mirror of `cover_with_new_tables` (finance_report #3227). While migrations are pending, a DB-only enum type does not block when the code declares no type of that name, at least one database table uses it, and the code declares none of those tables. The pre-deploy CLI prints `DROPPED_TABLE_COVERS: <type> (<tables>)` for each covered type.
- `runtime.schema_check.fetch_db_enum_tables` reads each enum type and the ordinary or partitioned tables that use it, with one read-only recursive catalog query. A table uses the type through a column of any type built on it: a domain (at any depth), an array, a composite type or table row type, a range or a multirange. Views, materialized views and foreign tables do not count. A query failure covers nothing, so the gate blocks.
- `tests/test_schema_check_enum_tables_postgres.py` runs that query on a real PostgreSQL server (`INFRA2_SDK_TEST_POSTGRES_DSN`, else a podman container on a free port). Without a server, the module is skipped with a reason.

### Changed (4.9.0)

- The CLI computes `ROLLBACK_CLASS` from all discrepancies before coverage. A covered drop exits 0 and prints `ROLLBACK_CLASS: C`, because a drop is not automatically reversible. A covered new type still prints `ROLLBACK_CLASS: A`.

## 4.8.1 - 2026-11-25

Patch release: clean dead Canary code, converge DSN/HTTP helpers, and harden contract guards.

### Changed (4.8.1)

- Align `docs/app-integration-contract.md`, `README.md`, and `CONTRIBUTING.md` with `v4.8.0` sidecar `ENVIRONMENT` and retired aliases (`#288`, `#289`).
- Delegate `runtime.schema_check.libpq_url` to `runtime.postgres._normalize_dsn` across both `postgres+...` and `postgresql+...` driver prefixes.
- Export `reject_unknown` in `_wire.__all__`.
- Add contract and equivalence tests for `docs/app-integration-contract.md` fixed sidecar keys and `manifests._parse_yaml_fallback`.

### Removed (4.8.1)

- Remove unused `extra_keys` manifest path (`#288`) and single-caller `runtime._optional.require_httpx`.
- Remove unused `CANARY_DEPENDENCY_MANIFEST` from `canary/todo/app.py` and dead migrated stubs from `canary/todo/tests/test_canary_depth.py`.

## 4.8.0 - 2026-11-25

Minor release: retire the runtime aliases ENV, APP_ENV and IMAGE_TAG.

### Removed (4.8.0)

- Retire the runtime aliases `ENV`, `APP_ENV` (use `ENVIRONMENT`) and `IMAGE_TAG` (use `SERVICE_VERSION`) (wangzitian0/infra2#1823 N1). `data/shared_env.yaml` moves them from `deprecated_aliases` to `retired`, so `check_shared_env_conformance` still flags them. `resolve_runtime_env`, `environment_from_env`, `OtelSettings.from_env` and `init_service` do not read them. A retired name cannot conflict with `ENVIRONMENT` or `SERVICE_VERSION`. `REMOVED_ENV_NAMES` holds 32 names.
- `render_agent_template` writes `{{- $env := env "ENVIRONMENT" -}}`. Before, it read `ENV` when `ENVIRONMENT` was empty.

### Changed (4.8.0)

- `compile_compose` gives the `x-vault` sidecar `ENVIRONMENT: ${ENV}` in place of `ENV: ${ENV}`. Compose still fills the value from the deploy variable `ENV`.
- In preview mode, the `x-preview` override writes `export ENVIRONMENT="${ENV}"` as Compose text. Before, it was `$$ENV` and needed an `ENV` variable in the container.
- The strict `init_service` error says `set ENVIRONMENT to a known tier` when the contract has no alias of `ENVIRONMENT`.
- `docs/app-integration-contract.md` says that no deprecated alias remains.
- `compile_compose` checks a Vault template `env "X"` read against the new fixed sidecar keys. `ENVIRONMENT` is a fixed key and `ENV` is not, so a template that reads only `env "ENV"` fails the compile. The preamble `{{- $env := env "ENVIRONMENT" -}}` passes, and so does `or (env "ENVIRONMENT") (env "ENV")`.

**Release class:** this change removes public runtime names, but it is a minor release under the README [Compatibility](README.md#compatibility) rule. infra2, finance_report and truealpha are the only consumers, and the census of their production and test code finds no read of `ENV`, `APP_ENV` or `IMAGE_TAG` through the SDK.

**Upgrade order:** a container that has only `ENV` loses its tier with this version, and a Vault Agent renders `secret/data/<project>//<service>`. infra2 must set `ENVIRONMENT` in every container before a consumer locks this version. wangzitian0/infra2#1969 (merged) gives each hand-written service `ENVIRONMENT` next to `ENV`; deploy it first.

## 4.7.0 - 2026-11-25

Minor release: an x-infra2 stack can forward named host values into its Vault Agent sidecar.

### Added (4.7.0)

- `compile_compose` accepts `x-infra2.vault.env`, a list of host variable names. Each name compiles to `NAME: ${NAME}` in the `vault-agent` sidecar environment, after the fixed keys (wangzitian0/infra2#1822).
- `compile_compose` raises when the Vault template reads `env "X"` and the sidecar does not get `X`. An `or (env "A") (env "B")` read needs one branch. A stack without `env` compiles to the same bytes as before.

## 4.6.0 - 2026-11-24

Minor release cleaning legacy shims, tightening contract guards, and upgrading Canary Todo to an App-peer reference consumer.

### Changed (4.6.0)

- Move 9 zero-caller environment aliases (`DATA_ENGINE_IMAGE_DIGEST`, `TRUEALPHA_DATA_ENGINE_IMAGE_DIGEST`, `TRUEALPHA_CONFIGURATION_SHA256`, `RELEASE_MANIFEST_ID`, `TRUEALPHA_RELEASE_MANIFEST_ID`, `CANARY_S3_*`) from `deprecated_aliases` to `retired` in `data/shared_env.yaml`.
- Update `render_agent_template` to read `ENVIRONMENT` before `ENV` fallback; add `Deprecated alias` table to `scripts/render_app_contract.py`; export `stage_record`, `HttpTransport`, `CANARY_SLOT`, `check_health`, `run_probes`, `resolve_runtime_env`, and `BOOTSTRAP_CAP_SECONDS`; update `init_service` docs and `pydantic-ai-slim[extra]` error hints.
- Upgrade `canary/todo` into an App-peer reference consumer: add `worker.py` (`init_worker`, `request_with_retry`), `canary_schema.py` (`schema_check` enum contract + standalone compose `db-init`), Schema-3 `runtime-hooks.manifest.json`, `env-reference.generated.md`, `OPENPANEL_HEALTH_URL`, and `x-capabilities` (`s3`, `otel`, `openpanel`, `browser_otel`) settings/status reporting; expand `scripts/check_canary_standalone.sh` to verify `worker.py` and `schema_check`.
- Expand removal, AST retired-env, export `__all__`, and README/init.md table guards; clear `HELD` in `tests/surface.json` and align consumer/documented metadata.

### Removed (4.6.0)

- Remove dead shims and zero-caller helpers: `arequest_with_retry`, `format_check_grid`, `_validate_evidence_urls`, `deploy-v2-canary` routing alias, `open-only` issue-trail mode, `INSTANCE_ID` fallback read, dead `_coerce_tuple`/`_JSON_FENCE_RE`/provider alias loops in `runtime.llm`, `--base-url` alias in `manifests`, and `_RESERVED_SERVICE_KEYS` in `rules.compose`.

## 4.5.0 - 2026-11-24

Minor release (wangzitian0/truealpha#1843). A slow bootstrap no longer takes time from the checks of a hook cell. No public name changes.

### Changed (4.5.0)

- `run_cell` gives the bootstrap commands of a cell their own cap, `bootstrap_cap_seconds` in `stages.yaml` (120 s), shared by all bootstrap commands of the cell. The check budget (the smaller of the sum of check timeouts and the cell budget) starts after bootstrap ends. Before, bootstrap ran inside that budget, so a slow `playwright install` made the checks time out. A cell is bounded by the bootstrap cap plus the cell budget.
- A bootstrap timeout reads `bootstrap timed out after 120s (bootstrap cap 120s)`; before, it named the cell budget. `HookRunResult` has a new `bootstrap_seconds` field (also in `to_dict()`); it is `0.0` when the cell has no bootstrap.
- `stages.yaml` requires a positive integer `bootstrap_cap_seconds`; a copy without it fails to load.

## 4.4.0 - 2026-11-22

Minor release (wangzitian0/infra2#1823 Step 4.3). `rules.imports` can scan a repository root, so infra2 can replace its own import-boundary walker. No public name changes.

### Changed (4.4.0)

- `rules.imports` skips hidden directories (`.venv`, `.git`) when it scans a tree, and reads `importlib.import_module("a.b")` and `import_module("a.b")` with a literal name as an import edge. A scan from a repository root no longer walks the virtualenv. A relative name or a method of another object named `import_module` is not an edge. The new edges count for `layer_rank`, `cycle` and `deep_import`, so a tree that loads a module through `import_module` to break a cycle can now fail. An import directly in the `else:` branch of `if TYPE_CHECKING:` is now counted; before, it was dropped (wangzitian0/infra2#1823 Step 4.3).

- `init.md` links to the one definition of the code layers (infra2 `docs/ssot/core.harness.md` §5.3) and drops its hand-copied module list and stale release count (wangzitian0/infra2#1823 Step 4.1).

## 4.3.0 - 2026-11-22

Minor release (wangzitian0/infra2#1823 N2). The Canary Todo runs without a platform and has no default host; a store-backed field may compose from its own `store_key`. No public name changes.

### Changed (4.3.0)

- Canary Todo runs without a platform (wangzitian0/infra2#1823 N2). `canary/todo/canary_settings.py` is the one reader of the process environment and generates `canary/todo/env.manifest.json`. `canary/todo/compose.yaml` starts the app with Postgres, Redis and an S3 store; CI requires a green verdict from it (`scripts/check_canary_standalone.sh`).
- Canary Todo has no default host. Without `REDIS_HOST`, `S3_ENDPOINT`, `SIGNOZ_OTEL_COLLECTOR`, `OPENPANEL_API_URL` or `AUTHENTIK_ENDPOINT` the check of that address is `unconfigured`. Before, each defaulted to an infra2 host. A deployment of the Canary image must supply each address; infra2 `platform/30.todo/compose.yaml` supplies all five.
- The Canary manifest drops `ENV_SUFFIX` and `INTERNAL_DOMAIN` (no reader) and the binding `provided_by: platform/redis:password` (a platform fact, not an app fact).
- `validate_manifest_offline` accepts a `composed_from` placeholder that names the field's own `store_key`. One field can then keep a secret part in the store (for example `TODO_POSTGRES_PASSWORD`) and render only the composed value (`DATABASE_URL`) (wangzitian0/infra2#1823 N2).

## 4.2.0 - 2026-11-22

Minor release (wangzitian0/infra2#1822). The `x-vault` sidecar that `compile_compose` injects gains one environment key, `ENV_SUFFIX`. No public name changes.

### Changed (4.2.0)

- The release workflow builds and publishes only. It runs no lint, test or wheel smoke on the tag. It fails unless a `ci.yml` run on `main` passed for the tagged commit (#264).
- `docs/app-integration-contract.md` states that `local.post` is a manual cell for a person (#264).
- `README.md` and `CONTRIBUTING.md` name no full-suite or build command for local use (#264).
- `compile_compose` gives the `x-vault` sidecar `ENV_SUFFIX: ${ENV_SUFFIX:-}`, as the hand-written infra2 sidecars have. infra2 `platform/30.todo/secrets.ctmpl` reads it to build `DATABASE_URL` (#238).

## 4.1.0 - 2026-11-21

Minor release (wangzitian0/infra2#1823 N1). No public name leaves the package. infra2 supplies `DATABASE_URL` to the Canary Todo since infra2 `v3.1.132`.

### Changed (4.1.0)

- `manifests.check` and `python -m infra2_sdk.manifests --check` run `check_shared_env_conformance` on each manifest. A field name or alias that `data/shared_env.yaml` lists as deprecated or retired is a problem (wangzitian0/infra2#1823 N1). Census of 2026-11-21: only truealpha calls `--check`; its manifests have 0 findings. finance_report and infra2 do not call it.
- Canary Todo reads one Postgres login from `DATABASE_URL`. The todo store and the Postgres probe use it. The names `POSTGRES_HOST`, `POSTGRES_PORT`, `TODO_POSTGRES_USER`, `TODO_POSTGRES_PASSWORD`, `TODO_POSTGRES_DATABASE`, `CANARY_POSTGRES_USER`, `CANARY_POSTGRES_PASSWORD` and `CANARY_POSTGRES_DATABASE` leave `canary/todo/env.manifest.json`; the alias `ENV` leaves its `ENVIRONMENT` field. A deployment of the Canary image of this release must supply `DATABASE_URL`. The separate `canary_ro` login is no longer proved: the probe writes its temp table with the store login, which needs the `TEMP` privilege. A malformed `DATABASE_URL` fails the Postgres check with a message that names the fault and no part of the value. `data/shared_env.yaml` retires `TODO_POSTGRES_USER`, `TODO_POSTGRES_PASSWORD` and `TODO_POSTGRES_DATABASE` (use `DATABASE_URL`).

## 4.0.0 - 2026-11-21

Major release (wangzitian0/infra2#1823 Step 1). Each consumer pins an exact wheel; move to 4.0.0 in one change. The census of 2026-11-21 lists the call sites that must change: infra2 `common/deploy/app_contract.py` (`HOOK_SLOTS`, `HookSlotSpec`), finance_report `common/runtime/env_reference.py` (`run_hook_slot`), truealpha `apps/data-engine/src/data_engine/sources/llm.py` (`LlmClient`).

### Removed (breaking, 4.0.0)

- `LlmClient`, `LlmResponse` and the `LlmSettings` fields that only `LlmClient` read (`chat_completions_path`, `json_timeout_seconds`, `json_max_tokens`, `json_disable_thinking`, `json_seed`, `extract_max_attempts`, `encryption_keys`). Use `create_llm_agent` ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236) Release B).
- The LLM environment aliases `AI_PROVIDER`, `AI_BASE_URL`, `AI_API_KEY`, `ZAI_API_KEY`, `LARGE_MODEL`, `SMALL_MODEL`, `MULTIMODAL_MODEL` are no longer read; `check_shared_env_conformance` still flags them (`retired`). `LLM_ENCRYPTION_KEYS` leaves the contract.
- Runtime hooks manifest `schema_version: 2`. `load_hooks_manifest` and `RuntimeHooksManifest` refuse it with an error that names `schema_version` 3 and `run_cell`. `SUPPORTED_HOOKS_SCHEMA_VERSIONS` is `(3,)` ([#1644](https://github.com/wangzitian0/infra2/issues/1644) K6).
- `run_hook_slot`, the `--run-hook` option of `python -m infra2_sdk.manifests`, `HOOK_SLOTS`, `SLOT_MAX_TIMEOUT_SECONDS`, `HookSlotSpec` and `CheckSpec`. Run a cell with `run_cell`; the cell budget comes from `CELL_POLICIES`.
- `RuntimeHooksManifest.slots` (the schema 2 slot view). `build_hook_env` takes `required_env` and `optional_env` instead of a `HookSlotSpec`.
- The hook environment names `DEPLOY_BASE_URL`, `STAGING_BASE_URL`, `TA_BASE_URL` and `EXPECTED_SHA`. Use `APP_URL` and `APP_VERSION_REF`.
- `format_check_grid` no longer renders schema 2 manifests.

### Changed (4.0.0)

- `refs.classify_ref` also returns `pr` for `pr-<N>` and a 1-6 digit PR number, and accepts an `int`. It replaces infra2 `common/deploy/contract.classify_version_ref` (K6, wangzitian0/infra2#1644). Before, those inputs raised `ValueError`.

### Added

- `python -m infra2_sdk.manifests --run-cell CELL --hooks-manifest P --app-url U [--env E] [--version-ref R] [--result-file F]` runs one schema 3 cell through `run_cell` and prints the result JSON; it replaces the removed `--run-hook` (K6).
- `docs/app-integration-contract.md`: what an app does to run on infra2 with the SDK; its tables come from `data/shared_env.yaml` and `data/stages.yaml` (`scripts/render_app_contract.py`, test-locked) ([#241](https://github.com/wangzitian0/infra2-sdk/issues/241)).
- `runtime.merge_manifests(...)` joins the manifests of one stack; a variable declared twice must agree on `source`, `provided_by`, `composed_from`, `store_key`, `empty_ok` and `scope` (moved from infra2 `common/security/registry.merged_manifest`, [#238](https://github.com/wangzitian0/infra2-sdk/issues/238)).
- `runtime.schema_check`: the pre-deploy enum and data precondition check moved from infra2 `tools/pre_deploy_schema_check.py`. The application names its metadata (`EnumSchemaSpec` or `--metadata`, `--import`, `--requires-migration`, `--precondition`); the SDK keeps no table of applications and reads no environment variable (`--db-url` is explicit). The stdout lines `ROLLBACK_CLASS:`, `NEW_TABLE_COVERS:` and `APPLIED_MIGRATION:` keep their format ([#239](https://github.com/wangzitian0/infra2-sdk/issues/239)).
- `runtime.render_env_markdown(manifest)` renders the Markdown reference of an `EnvironmentManifest`. `python -m infra2_sdk.runtime.config_schema module:Settings --json P --markdown P [--check]` writes the manifest JSON and the reference, or exits 1 on a stale file ([#239](https://github.com/wangzitian0/infra2-sdk/issues/239)).
- `compile_compose(..., mode="preview")` applies each service `x-preview` block: `remove` drops the service, `database_url` points `DATABASE_URL` at one added `db` service (`PREVIEW_DB_IMAGE`, `postgres:16-alpine`) and `environment` sets `ENVIRONMENT=$ENV`; both overrides run after `/secrets/.env` is sourced. `mode="deploy"` (the default) drops the blocks ([#238](https://github.com/wangzitian0/infra2-sdk/issues/238)).
- `compile_compose` expands a service `x-capabilities` block (`s3`, `openpanel`, `otel`, `browser_otel`) into the environment block that finance_report and truealpha carry today. A key that the service also sets with another value raises `ComposeCompileError` ([#238](https://github.com/wangzitian0/infra2-sdk/issues/238)).

## 3.35.1 - 2026-11-20

### Changed

- Canary Todo `/api/health` reports `sdk_version`, the installed infra2-sdk. The infra2 staging gate compares it with the Canary image pin, so a tag that names the wrong digest fails the gate (#247).
- Canary Todo tests: the depth tests moved from infra2, `canary_todo` is a known `tests/surface.json` consumer (#250).

## 3.35.0 - 2026-11-20

### Added

- `rules.compile_compose` compiles an `x-infra2` compose: baseline service defaults and `x-vault` sidecar expansion; `inspect_compose` accepts raw and `x-infra2` input; errors raise `ComposeCompileError` ([#238](https://github.com/wangzitian0/infra2-sdk/issues/238), #244).
- Canary Todo service moved into `canary/todo/` from infra2 `platform/30.todo` (#247). CI runs its tests and builds its image; each release tag publishes `ghcr.io/wangzitian0/infra2-canary-todo:<tag>`, and `scripts/check_canary_image_sdk.sh` fails when the image does not run the tagged SDK. The wheel is unchanged.
- `compile_compose` expands a service `x-routes` block into env-suffixed Traefik router, `strip_prefix` and Authentik ForwardAuth `sso` labels ([#238](https://github.com/wangzitian0/infra2-sdk/issues/238)).

## 3.34.1 - 2026-11-20

### Changed

- Restore the 3.33.0 stdout JSON log precedence: structlog and `_LOG_CONTEXT` fields override record extras ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).
- Send only `infra.llm.*`, `code.*`, `request_id`, and SDK-bound `_LOG_CONTEXT` keys from log context to OTLP `LogRecord`. Other structlog keys, such as `user_id`, stay in stdout JSON ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).
- Emit `DeprecationWarning` when `LlmClient` is constructed ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).

## 3.34.0 - 2026-11-20

### Added

- Add `infra2-sdk[pydantic-ai]` extra (`pydantic-ai-slim[zai]>=2.71.0,<3`) with unified `create_llm_agent` / `create_llm_model`, `GuardedLlmModel`, `DecodingSpec`, single-layer `RetryOnModelErrors` with vendor `max_retries=0`, `gen_ai.*` OpenTelemetry instrumentation, and `vcr_llm_config` / `allow_vcr_model_requests` replay helpers ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).
- Add `prompt_sha256`, `schema_sha256`, `request_sha256`, exception-subclass-preserving `redact_llm_error`, `redact_uri`, `sanitize_headers`, and `llm_call_context` in `infra2_sdk.runtime.llm` ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).
- Add stdlib `_LOG_CONTEXT` propagation across stdout JSON logs and OTLP `LogRecord` export without requiring `structlog` ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).

### Changed

- Unify `shared_env.yaml` LLM role variables to `LLM_LARGE_MODEL`, `LLM_SMALL_MODEL`, and `LLM_MULTIMODAL_MODEL` (keeping unprefixed `LARGE_MODEL`, `SMALL_MODEL`, and `MULTIMODAL_MODEL` as deprecated aliases through Release A) and add `infra2` ownership for Canary `platform/30.todo` ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).
- Deprecate `LlmClient` ahead of Release B deletion after downstream consumer migration (`truealpha#1745`, `finance_report#3153`) ([#236](https://github.com/wangzitian0/infra2-sdk/issues/236)).

## 3.33.0 - 2026-11-18

### Added

- Add `policy_version: 1` and `cells:` table in `data/stages.yaml` covering all 15 `{local, ci, preview, staging, prod} x {pre, operation, post}` cells plus `scheduled_audit` (`POLICY_VERSION`, `CELL_POLICIES`, `CellPolicy`) ([#230](https://github.com/wangzitian0/infra2-sdk/pull/230), [wangzitian0/infra2#1644](https://github.com/wangzitian0/infra2/issues/1644)).
- Add manifest `schema_version: 3` (`CheckRow`, `CellOverrides`, `OverrideReason`, `resolve_check_cells`), `run_cell`, and `format_check_grid` in `infra2_sdk.manifests` ([#230](https://github.com/wangzitian0/infra2-sdk/pull/230)).
- Add `skipped: bool = False` and `.status` on `CheckVerdict`, non-retirement tracking of skipped checks in `Trail`, and 0-active-check failure enforcement in `StageRecord` and `run_cell` ([#230](https://github.com/wangzitian0/infra2-sdk/pull/230)).

### Changed

- Derive `HOOK_SLOTS`, `SLOT_MAX_TIMEOUT_SECONDS`, and `STAGE_HOOK_PLANS` from `data/stages.yaml` and raise `CURRENT_HOOKS_SCHEMA_VERSION` to `3` while keeping `schema_version: 2` readable and `run_hook_slot` stop-on-fail compatible ([#230](https://github.com/wangzitian0/infra2-sdk/pull/230)).

### Removed

- Remove runtime hooks `schema_version: 1` support and `LEGACY_V1_HOOK_SLOTS` from `infra2_sdk.manifests` ([#230](https://github.com/wangzitian0/infra2-sdk/pull/230)).

## 3.32.0 - 2026-11-17

### Added

- Add structured JSON stdout logging with `trace_id`, `span_id`, `request_id`, `service.name`, `deployment.environment.name`, and `service.version`, pre-export OTLP and stdout secret/email redaction, `X-Request-ID` ASGI middleware and `current_request_id()`, `process.uptime` observable gauge, and `init_worker()` for non-HTTP workers ([#213](https://github.com/wangzitian0/infra2-sdk/issues/213)).
- Add Pydantic OpenAPI response models (`ProbeResponse`, `CheckDetail`, `HealthResponse`, `ErrorResponse`) on `/livez`, `/readyz`, and `/health`, release identity (`version`, `git_sha`) on `/health`, `app.state.service_release`, and `health_extra` hook on `init_service` ([#213](https://github.com/wangzitian0/infra2-sdk/issues/213)).
- Add `suppress_probe_telemetry=True` on `init_service` using FastAPI `>=0.162` probe exclusion so `/livez`, `/readyz`, and `/health` emit zero traces and metrics ([#213](https://github.com/wangzitian0/infra2-sdk/issues/213)).

### Changed

- Raise the `fastapi` extra lower bound from `0.142` to `0.162` ([#213](https://github.com/wangzitian0/infra2-sdk/issues/213)).

### Removed

- Remove legacy `_LOG_FORMAT` constant from `infra2_sdk.fastapi` ([#213](https://github.com/wangzitian0/infra2-sdk/issues/213)).

## 3.31.0 - 2026-11-17

### Added

- Add `data/shared_env.yaml`, `shared_env_contract()`, and `check_shared_env_conformance()` in `infra2_sdk.runtime.environment` to converge cross-repo naming across `ENVIRONMENT`, Postgres/Redis, S3, LLM, and frontend OpenPanel/OTLP contracts ([#227](https://github.com/wangzitian0/infra2-sdk/issues/227)).
- Add `assert_distinct_release_identity()` in `infra2_sdk.runtime.environment` to reject matching `RELEASE_ID` values across distinct staging and production builds ([#227](https://github.com/wangzitian0/infra2-sdk/issues/227)).
- Add `LlmSettings.from_mapping()` in `infra2_sdk.runtime.llm` to resolve canonical `LLM_*` settings and deprecated `AI_*` / `ZAI_API_KEY` fallbacks from an explicit mapping ([#227](https://github.com/wangzitian0/infra2-sdk/issues/227)).

### Removed

- Remove deprecated `StageHookPlan.deploy_slot` property (`operation_slot` replaces it as scheduled for v3.31.0) ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).

## 3.30.0 - 2026-11-16

### Changed

- `issue_trail_mode` returns `full` or `off`. Only `WATCHDOG_DRY_RUN` and `INFRA2_WATCHDOG_SSH_TARGETS_OVERRIDDEN` select `off`. It no longer reads `GITHUB_EVENT_NAME`, `GITHUB_REF` or the bound-cap variable, so a push, a pull request and a branch dispatch now give `full` ([#212](https://github.com/wangzitian0/infra2-sdk/issues/212)).
- `reconcile_issue_trail` takes the keyword-only parameters `record` (a `StageRecord`), `history` (validated records, oldest first) and `runbooks` (check name to URL). The close loop always runs. A `record` whose `ref` is not `refs/heads/main` or `refs/tags/*` closes no issue. A call without `record` keeps the old behavior. The keyword-only `close` (default `True`) set to `False` keeps every issue open while the call still opens and comments: a caller passes `False` for a drill, a branch dispatch, a pull-request run or a local run ([#212](https://github.com/wangzitian0/infra2-sdk/issues/212)).
- The red issue body adds the lines Env, Subject, Record, Last verdicts (the newest three verdicts of the check) and Runbook. A missing value prints `(none)` ([#212](https://github.com/wangzitian0/infra2-sdk/issues/212)).

### Removed

- Remove the open-only issue-trail mode. `reconcile_issue_trail(mode="open-only")` raises `ValueError`; a later release removes that check ([#212](https://github.com/wangzitian0/infra2-sdk/issues/212)).
- Remove `infra2_sdk.scaffold` (`main`, `scaffold_service`): the service scaffolder relocated verbatim to infra2 `tools/scaffold.py` (wangzitian0/infra2#1683); the onboarding SOP and the truealpha start-period standard read it there ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).

## 3.29.0 - 2026-11-13

### Added

- Add `StageRecord` (`infra2_sdk.stage_record`), `CheckSpec`, `HookSlotSpec.checks`, `HookRunResult.checks`, `CheckVerdict.seconds`, `StageHookPlan.pre_checks` and `operation_slot`. `run_hook_slot` runs each check, times it and writes the verdicts to `<artifacts_dir>/checks.jsonl` ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).
- Add `StageHookPlan.stage_id`, a keyword-only field that maps each stage to its delivery stage: `preview` to `preview.runtime`, `staging` to `staging.release_validation`, `prod` to `prod.release_integrity`, and `schedule` to `staging.provider_regression` ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).
- The new fields `CheckVerdict.seconds` and `HookRunResult.checks` are keyword-only ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).

### Changed

- `StageHookPlan.deploy_slot` is a read-only alias of `operation_slot` that warns; v3.31.0 removes it. `HookSlotSpec.run` is optional when `checks` is set ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).
- Behavior change: the checks of a slot and its bootstrap share one `timeout_seconds` budget. For `run` slots with a bootstrap, the bootstrap time now counts against that budget ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).

### Removed

- Remove `HOOK_PHASES`, `SLOT_PHASE`, and the `phase`, `batch_policy` and `wall_clock_budget_seconds` fields of `data/stages.yaml` that no code read ([#210](https://github.com/wangzitian0/infra2-sdk/issues/210)).

## 3.28.0 - 2026-11-11

### Added

- Upgrade `RuntimeHooksManifest` to `schema_version: 2` (`CURRENT_HOOKS_SCHEMA_VERSION = 2`) with 5 slots (`smoke`, `preview_gate`, `staging_gate`, `prod_gate`, `scheduled_audit`), per-slot timeout ceilings (`SLOT_MAX_TIMEOUT_SECONDS`), zero-bootstrap enforcement on inline `smoke`, and historical `schema_version: 1` read compatibility (`prod_gate` synthesized from `smoke`) ([#201](https://github.com/wangzitian0/infra2-sdk/issues/201)).
- Add `StageHookPlan`, `STAGE_HOOK_PLANS`, and `stage_hook_plan(stage)` in `infra2_sdk.manifests` (`deploy_slot` vs `post_slot` per stage) and enforce `schema_version == 2` in `manifests.main(['--check-hooks', ...])` unless `--allow-legacy-schema` is passed ([#201](https://github.com/wangzitian0/infra2-sdk/issues/201)).
- Enrich `data/stages.yaml` (`version: 2`) with `phase`, `batch_policy`, and `wall_clock_budget_seconds` across all delivery stages ([#201](https://github.com/wangzitian0/infra2-sdk/issues/201)).

## 3.27.0 - 2026-11-11

### Added

- Extend `infra2_sdk.fastapi.init_service` with `checks`, `manifest`, and `suppress_probe_telemetry` (filtering `/livez`, `/readyz`, and `/health` spans via `OtelSettings.suppress_probe_telemetry` and `PROBE_PATHS`, plus `uvicorn.access` probe log suppression) ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).
- Add `LlmClient` and `LlmResponse` in `infra2_sdk.runtime.llm` (`chat`, `achat`, `chat_json`, `achat_json`, `embed`, `aembed`, fallback model chains, markdown fence extraction, and OpenTelemetry `gen_ai.*` span attributes) ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).
- Add `request_with_retry` and `arequest_with_retry` (`Retry-After` seconds and HTTP-date parsing plus exponential backoff) in `infra2_sdk.runtime.http` and `RateLimitWindow` in `infra2_sdk.capacity` ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).
- Add `query: str = "SELECT 1"` on `infra2_sdk.runtime.postgres.probe_postgres` and `put_object_bytes` in `infra2_sdk.runtime.s3` ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).
- Add `parse_wheel_version`, `follow_redirects` on `default_http_get`, and the `python -m infra2_sdk.deploy` CLI in `infra2_sdk.deploy` ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).
- Add pure AST import boundary and dependency-cycle validators (`LayerRule`, `ImportViolation`, `scan_module_imports`, `find_dependency_cycle`, `check_import_boundaries`) in `infra2_sdk.rules.imports` ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).

### Changed

- Deduplicate wire parsing (`_wire.parse_bool`), transport helpers, and internal module implementations to shrink `src/infra2_sdk` source size from 302.9 KB to 263.5 KB even with 7 new cross-repository primitives ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).

### Removed

- Retire 2 zero-caller public symbols (`runtime.http.create_http_client`, `runtime.postgres.normalize_postgres_dsn`), the unused `python -m infra2_sdk.rules` CLI wrapper, and unread `pipeline_stage_deadlines_ms` entries in `data/stages.yaml` ([#193](https://github.com/wangzitian0/infra2-sdk/issues/193)).

## 3.26.0 - 2026-11-11

### Added

- Add `checkout_lineage` field to `HookSlotSpec` and allow verification hooks to opt into worktree lineage verification ([#194](https://github.com/wangzitian0/infra2-sdk/issues/194)).
- Parameterize `title_prefix`, `labels`, and `source` in `reconcile_issue_trail`, `title_for`, and `check_name` ([#194](https://github.com/wangzitian0/infra2-sdk/issues/194)).

## 3.25.0 - 2026-11-11

### Added

- Add `PR_BEHIND_MAX_AGE_SECONDS` (86400 s) and `is_pr_behind_fresh` in `infra2_sdk.ci` so merge gates share one 24-hour conflict-free behind-base freshness contract ([#195](https://github.com/wangzitian0/infra2-sdk/issues/195)).

## 3.24.0 - 2026-11-10

### Changed

- Preserve both `stdout` and `stderr` tails in `HookRunResult.stderr_tail` when a hook step fails or times out ([#190](https://github.com/wangzitian0/infra2-sdk/issues/190)).
- Default `PYTHONPATH=.` in `build_hook_env` unless `required_env` or `optional_env` overrides it ([#190](https://github.com/wangzitian0/infra2-sdk/issues/190)).

## 3.23.0 - 2026-11-10

### Changed

- Pass `OnePasswordBackend.write` item creation and field edit payloads via JSON over `stdin` instead of `op` command-line arguments, and fail loudly if a custom `runner` rejects `timeout` ([#167](https://github.com/wangzitian0/infra2-sdk/issues/167)).
- Mark the 6 extended `PostgresSettings` fields (`migrations_dsn`, `pool_size`, `pool_max_overflow`, `migration_lock_budget_seconds`, `migration_lock_timeout_seconds`, `migration_statement_timeout_seconds`) as `kw_only=True`, redact query-string `password=` values in `redact_postgres_error`, and enforce `_LS_REMOTE_TIMEOUT_SECONDS` (30 s) and `ReleaseError` wrapping in `refs.assert_after_on_main` ([#168](https://github.com/wangzitian0/infra2-sdk/issues/168)).
- Scope `init.md` P4 to distinguish constant-key environment variable reads from parameterized/join-built reads, and lock all 9 dynamic read sites in `tests/test_source_environment_reads.py` (`DYNAMIC_READS`) ([#169](https://github.com/wangzitian0/infra2-sdk/issues/169)).

### Removed

- Retire 5 non-production public exports (`ci.crons_in`, `refs.resolve_branch_to_sha`, `refs.redact_repo`, `refs.SHORT_SHA_LENGTH`, and top-level `infra2_sdk.is_preview_alias`) plus dead internal helpers (`deploy._validate_wire_shape` and `_wire.require_exact_fields`) ([#187](https://github.com/wangzitian0/infra2-sdk/pull/187)).
- Remove the transitional `legacy_vault_metadata` parameter and `vault` metadata alias from `runtime.config_schema.environment_manifest_from_model`.

## 3.22.0 - 2026-11-10

### Removed

- Remove legacy client-side deployment transport `dispatch_and_wait` in `infra2_sdk.deploy`. All deployment dispatching is owned by server-side GitHub Actions workflows.

## 3.21.0 - 2026-11-10

### Changed

- Generalize `infra2_sdk.ci.largest_gap` to evaluate 5-field crons across leap years, step ranges, month names, and day-of-week constraints.

### Removed

- Remove obsolete `infra2_sdk.delivery` module and its symbols (`StageResult`, `StageStatus`, `FailureDomain`, `make_stage_result`) retired in downstream deployments.

## 3.20.1 - 2026-11-10

### Added

- Re-export `canonical_json_bytes` in `infra2_sdk.deploy` to preserve compatibility with downstream ledger and probe deduplication consumers.
- Restore `redact_repo` in `infra2_sdk.refs` and re-export it in `__all__` to satisfy the documented credential redaction capability.

## 3.20.0 - 2026-11-10

### Added

- Add `DependencyKind.ORCHESTRATOR` and `probe_orchestrator` in `infra2_sdk.runtime.health` to support declarative pipeline orchestrator readiness checks across stream and batch frameworks (Prefect, Dagster).

### Removed

- Remove 5 unused zombie symbols: `canonical_json`, `announce_approval_wait`, `render_sender_request`, and `run_deploy_transport_cli` from `infra2_sdk.deploy`, and `evaluate_peer_liveness` from `infra2_sdk.observability`.

### Changed

- Privatize 8 internal-only utilities: `CommandRunner` -> `_CommandRunner`, `redact_repo` -> `_redact_repo`, and `MANIFEST_ACCEPT` -> `_MANIFEST_ACCEPT` in `infra2_sdk.refs`; `ReceiverRun` -> `_ReceiverRun`, `github_api_client` -> `_github_api_client`, and `validate_sender_request` -> `_validate_sender_request` in `infra2_sdk.deploy`.

## 3.19.0 - 2026-11-04

### Added

- Add declarative 4-slot runtime verification hook contracts (`HOOK_SLOTS`, `HookSlotSpec`, `RuntimeHooksManifest`, `HookRunResult`, `load_hooks_manifest`, `build_hook_env`, `run_hook_slot`) and CLI modes (`--check-hooks`, `--run-hook`) in `infra2_sdk.manifests`, plus `next_patch_tag` in `infra2_sdk.refs` ([#170](https://github.com/wangzitian0/infra2-sdk/issues/170)).

## 3.18.0 - 2026-10-30

### Removed

- Remove retired `LlmSettings` task-slot fields (`primary_model`, `ocr_model`, `vision_model`, `fallback_models`, `vision_fallback_models`, `layout_parsing_path`) and `_RoleDefault` in favor of `large`, `small`, and `multimodal` role fields and `role_model` / `role_reasoning_effort` ([#158](https://github.com/wangzitian0/infra2-sdk/issues/158)).

## 3.17.0 - 2026-10-27

### Removed

- Remove all 6 remaining cross-module compatibility re-export shims: `infra2_sdk.ci.inspect_compose` (canonical: `infra2_sdk.rules.compose.inspect_compose`), `infra2_sdk.deploy.identifier_kind` (canonical: `infra2_sdk.refs.identifier_kind`), `infra2_sdk.manifests.assert_environment` (canonical: `infra2_sdk.runtime.config_schema.assert_environment`), and `ScheduleError`, `crons_in`, and `largest_gap` from `infra2_sdk.observability.__all__` (canonical: `infra2_sdk.ci`) ([#156](https://github.com/wangzitian0/infra2-sdk/issues/156)).

## 3.16.0 - 2026-10-27

### Changed

- Move `assert_environment` and `_validate_env` into `infra2_sdk.runtime.config_schema` (re-exported from `infra2_sdk.manifests`); move `identifier_kind` into `infra2_sdk.refs` (re-exported from `infra2_sdk.deploy`); move `ScheduleError`, `crons_in`, and `largest_gap` into `infra2_sdk.ci` (re-exported from `infra2_sdk.observability`); unify ISO-8601 UTC parsing in `infra2_sdk._wire.parse_iso_utc`, loopback host matching in `infra2_sdk._wire._is_loopback_host`, and GitHub JSON/contents/workflow-runs transport helpers in `infra2_sdk.transport` ([#154](https://github.com/wangzitian0/infra2-sdk/issues/154)).

## 3.15.0 - 2026-10-27

### Added

- Add `EnvironmentManifest.validate_offline()` on `infra2_sdk.runtime.config_schema.EnvironmentManifest` (`infra2_sdk.ci.validate_manifest_offline` delegates to it) and re-export `inspect_compose` from `infra2_sdk.ci` ([#152](https://github.com/wangzitian0/infra2-sdk/issues/152)).

### Changed

- Move `PipelineStage` default deadlines (`pipeline_stage_deadlines_ms`) into `src/infra2_sdk/data/stages.yaml` as the single source of truth; move `_ReconcileReport` and `_reconcile` into `infra2_sdk.secrets`; share `_yaml()` in `infra2_sdk._wire` and GitHub REST API headers/URL builders in `infra2_sdk.transport`; prefix 14 internal-only `LEFT_THE_PACKAGES` symbols with leading underscores ([#152](https://github.com/wangzitian0/infra2-sdk/issues/152)).

### Removed

- Remove 7 unused application-owned fields from `S3Settings` (`public_endpoint_url`, `public_bucket`, `public_access_key_id`, `public_secret_access_key`, `presign_expiry_seconds`, `raw_prefix`, `documents_prefix`) and 4 unused release-metadata fields from internal `_ServiceIdentity` ([#152](https://github.com/wangzitian0/infra2-sdk/issues/152)).

## 3.14.0 - 2026-10-27

### Removed

- Remove 17 zero-caller top-level public symbols across `infra2`, `finance_report`, and `truealpha` ([#147](https://github.com/wangzitian0/infra2-sdk/issues/147)):
  - `infra2_sdk.transport`: `TransportErrorKind`, `TransportFailure`, `classify_transport_error`, `ThrottlePolicy`, `paced_transport`, `decode_decimal_json`.
  - `infra2_sdk.delivery` (and `infra2_sdk.__all__` / `tests/surface.json`): `SmokeCheckResult`, `SmokeCheck`, `CanaryReport`, `SchemaDiscrepancy`, `compare_enum_definitions`, `validate_schema_compatibility`.
  - `infra2_sdk.deploy`: `FreshnessFailure`, `Staleness`, `measure_freshness`, `format_freshness_failure`, `check_deploy_freshness`.
- Remove 16 zero-caller class methods and `JSON_SCHEMA_DIALECT` ([#147](https://github.com/wangzitian0/infra2-sdk/issues/147)):
  - `S3Settings`: `effective_public_bucket`, `effective_public_endpoint_url`, `effective_public_access_key_id`, `effective_public_secret_access_key`, `raw_object_key`, `document_object_key`.
  - `PostgresSettings`: `effective_migrations_dsn`, `sqlalchemy_engine_kwargs`, `migration_pgoptions`.
  - `LlmSettings`: `chat_completions_url`, `layout_parsing_url`, `model_chain`.
  - `EnvironmentManifest.to_json_schema`, `DependencyManifest.json_schema`, `ProbeResult.json_schema`, and `VaultKvBackend.read_version`.

### Changed

- Consolidate HTTP(S) URL validation into `infra2_sdk._wire.validate_http_url` across `S3Settings`, `LlmSettings`, and `OtelSettings`; share `infra2_sdk.runtime.health._elapsed` across `http`, `postgres`, `s3`, and `fastapi`; prefix internal helpers in `infra2_sdk.rules.compose` and align `__all__` in `rules` and `runtime.otel` ([#147](https://github.com/wangzitian0/infra2-sdk/issues/147)).

## 3.13.0 - 2026-10-26

### Added

- `dispatch_and_wait` adds `sender_deadline` (ISO 8601 UTC) to the dispatch payload: the time when the sender stops waiting, `max_attempts * poll_interval` seconds after the dispatch. The wait now also stops at that time by the clock, so slow API calls cannot extend it (truealpha run 38344114882 waited 2178 s for a 1800 s budget). The field is transport data, not a `DeployRequest` field, so `validate_sender_request` and older receivers do not change ([infra2#1363](https://github.com/wangzitian0/infra2/issues/1363)).
- `production_request_accept_until(created, sender_deadline)` gives the last time at which a receiver accepts a production request: the sender deadline minus `PRODUCTION_DEPLOY_BUDGET_SECONDS` (300 s), cut to 6 h after the receiver run was created. With no deadline, it is `PRODUCTION_REQUEST_MAX_AGE_SECONDS` (1440 s) after creation, as before. `parse_sender_deadline(payload)` reads the field.
- `announce_approval_wait` reads `sender_deadline` from the dispatch that passes through it, and its notice gives the deadline from `production_request_accept_until`.

## 3.12.0 - 2026-10-21

### Changed

- `LlmSettings.multimodal_model` now defaults to `glm-5.3-flash`, not `glm-5.3-flashx`, and so do `ocr_model` and `vision_model`, which follow it. The reasoning effort stays `low`. glm-5.3-flash takes image, video and file input and is on every GLM Coding Plan. glm-5.3-flashx is not on the plan: a plan key gets Z.ai code 1311 (HTTP 429) on each call ([docs](https://docs.z.ai/guides/vlm/glm-5.3-flash.md)). Usage census: infra2 and truealpha do not use `glm-5.3-flashx`; finance_report asserted the old default in one test, now derived from `LlmSettings()` (finance_report#2604). The release also carries 3.11.1, which was not published ([#144](https://github.com/wangzitian0/infra2-sdk/issues/144)).

### Added

- A test that every default model is in the Coding Plan model set.

## 3.11.1 - 2026-10-20

### Fixed

- The six `LlmSettings` role fields are keyword-only, as the README requires for new runtime dataclass fields. Tests now assert each role with distinct values ([#139](https://github.com/wangzitian0/infra2-sdk/issues/139)).

## 3.11.0 - 2026-10-20

### Added

- Add three model roles to `infra2_sdk.runtime.llm.LlmSettings`. Each role is a model and a reasoning effort: `large` (`glm-5.3-flash`, `high`), `small` (`glm-5.3-flash`, `low`) and `multimodal` (`glm-5.3-flashx`, `low`). New methods: `role_model(role)` and `role_reasoning_effort(role)`. The SDK owns the default models through these roles ([#137](https://github.com/wangzitian0/infra2-sdk/issues/137)).

### Changed

- `primary_model` now defaults to `small_model`, and `ocr_model` and `vision_model` default to `multimodal_model`. The resolved defaults are unchanged (`glm-5.3-flash`, `glm-5.3-flashx`). An explicit value, `None` included, still wins. The new fields come last, so positional construction keeps its meaning ([#137](https://github.com/wangzitian0/infra2-sdk/issues/137)).

## 3.10.0 - 2026-10-20

### Added

- Add `SmokeCheck` protocol, `SmokeCheckResult`, `CanaryReport`, `SchemaDiscrepancy`, `compare_enum_definitions`, and `validate_schema_compatibility` to `infra2_sdk.delivery` ([#33](https://github.com/wangzitian0/infra2-sdk/issues/33)).

## 3.9.0 - 2026-10-20

### Added

- Add typed transport failure classification (`TransportErrorKind`, `TransportFailure`, `classify_transport_error`), declarative rate-window pacing (`ThrottlePolicy`, `paced_transport`), and Decimal-safe JSON decoding (`decode_decimal_json`) to `infra2_sdk.transport` ([infra2#611](https://github.com/wangzitian0/infra2/issues/611)).
- Add a release-hygiene guard in `tests/test_release_hygiene.py` verifying that patch version bumps (`x.y.Z`) do not introduce new public API symbols compared to the previous release tag ([infra2#1106](https://github.com/wangzitian0/infra2/issues/1106)).

## 3.8.5 - 2026-10-20

### Added

- Add OpenPanel export query and funnel summary primitives (`resolve_openpanel_api_url`, `resolve_openpanel_api_key`, `load_openpanel_funnel_presets`, `build_openpanel_payload`, `format_openpanel_markdown`, `post_openpanel_json`) to `infra2_sdk.observability` ([#133](https://github.com/wangzitian0/infra2-sdk/issues/133)).

## 3.8.4 - 2026-10-19

### Changed

- Reference `infra2_sdk.observability.largest_gap` directly in the empty-cron `ScheduleError` message instead of a consumer-specific file path ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).

## 3.8.3 - 2026-10-19

### Changed

- Privatize `_ls_remote_rows` in `infra2_sdk.refs` now that all external callers resolve branches and tags through `resolve_branch_to_sha`, `resolve_to_sha`, `resolve_image_ref`, and `resolve_pr` ([#126](https://github.com/wangzitian0/infra2-sdk/issues/126)).
- Update `infra2_sdk.scaffold`, `infra2_sdk.ci`, and `infra2_sdk.observability` from legacy `libs/` module paths to `common/` ([#126](https://github.com/wangzitian0/infra2-sdk/issues/126)).

## 3.8.2 - 2026-10-19

### Changed

- Remove `INSTANCE_ID` from `RuntimeEnvKey` and `RUNTIME_ENV_SPECS` while retaining internal `resolve_env(environ, "INSTANCE_ID")` resolution in `_resolve_service_identity` ([#126](https://github.com/wangzitian0/infra2-sdk/issues/126)).
- Prefix module-internal helpers and constants with `_` so `public_defs()` and `sdk_module_exports()` converge, and restore `__all__ = ["main", "scaffold_service"]` in `infra2_sdk.scaffold` and `"main"` in `infra2_sdk.manifests.__all__` ([#126](https://github.com/wangzitian0/infra2-sdk/issues/126)).

### Removed

- Remove `infra2_sdk.runtime.identity` (`RuntimeIdentity` and the duplicate `canonical_sha256` wrapper) and `infra2_sdk.delivery.validate_stage_result` ([#126](https://github.com/wangzitian0/infra2-sdk/issues/126)).

## 3.8.1 - 2026-10-19

### Changed

- Align `infra2_sdk.runtime.llm.LlmSettings` defaults (`base_url`, `ocr_model`, `vision_model`, `json_timeout_seconds`, `json_max_tokens`, `json_seed`, `extract_max_attempts`) with the canonical consumer contract ([#123](https://github.com/wangzitian0/infra2-sdk/issues/123)).
- Remove the 4 unused OpenTelemetry sampler and metric keys (`OTEL_SDK_DISABLED`, `OTEL_METRIC_EXPORT_INTERVAL`, `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG`) from `RuntimeEnvKey` and `RUNTIME_ENV_SPECS` ([#123](https://github.com/wangzitian0/infra2-sdk/issues/123)).

## 3.8.0 - 2026-10-19

### Added

- Add `infra2_sdk.refs.resolve_branch_to_sha` (also exported on `infra2_sdk`) to resolve clone-only branch names against remote refs without broadening the deploy authority grammar ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).
- Add `infra2_sdk.deploy.run_deploy_transport_cli` (also exported on `infra2_sdk`) as the shared CLI entrypoint for `app_deploy_transport.py` across consumer repositories ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).

### Changed

- Lazy-load `yaml` in `infra2_sdk.ci` and `infra2_sdk.rules.compose` so `infra2_sdk` and all non-YAML submodules import cleanly in a bare Python 3.11+ interpreter (`pip install --no-deps`) ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).

## 3.7.3 - 2026-10-19

### Changed

- Restrict submodule `__all__` declarations across `src/infra2_sdk/` to externally consumed public symbols (`internal_only=0, test_only=0, unused=0` under `sdk_usage_census`) while preserving package-level `infra2_sdk.__all__`, `infra2_sdk.runtime.__all__`, and module attributes ([#121](https://github.com/wangzitian0/infra2-sdk/issues/121)).

## 3.7.2 - 2026-10-19

### Fixed

- Replace top-level `uuid4` import in `infra2_sdk.ci` with `os.urandom(16).hex()` so importing `infra2_sdk` on Python 3.11 never triggers stdlib `uuid`'s `platform.system()` lookup when a consumer repository has a top-level `platform/` directory on `sys.path` ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).

## 3.7.1 - 2026-10-19

### Changed

- Align `infra2_sdk.observability` function signatures and dataclasses (`is_recently_flapping`, `ConsecutiveObservationState`, `evaluate_consecutive_hysteresis`, `PeerVerdict`, `bound_for`, `newest_tick`, `evaluate_peer_liveness`, `CheckVerdict`, `Trail`, `scrub`, `record_verdicts`, `load_trail`, `issue_trail_mode`, `GitHubIssues`, `reconcile_issue_trail`) with `infra2`'s exact contracts ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).

## 3.7.0 - 2026-10-19

### Added

- Add `infra2_sdk.observability` with flap hysteresis (`is_recently_flapping`, `ConsecutiveObservationState`, `evaluate_consecutive_hysteresis`), scheduled peer liveness evaluation (`MISSED_TICKS_TOLERATED`, `DELAY_ALLOWANCE`, `PeerReadError`, `ScheduleError`, `PeerVerdict`, `github_getter`, `crons_in`, `largest_gap`, `bound_for`, `parse_bound_cap_hours`, `newest_tick`, `evaluate_peer_liveness`), and self-healing GitHub issue trails (`CheckVerdict`, `Trail`, `ListingFailed`, `WriteFailed`, `IssueApi`, `GitHubIssues`, `title_for`, `check_name`, `scrub`, `record_verdicts`, `load_trail`, `issue_trail_mode`, `reconcile_issue_trail`) ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).
- Extend `infra2_sdk.deploy` with sender request validation and rendering (`validate_sender_request`, `render_sender_request`), approval notice helpers (`PRODUCTION_APPROVAL_MARGIN_SECONDS`, `print_approval_notice`, `announce_approval_wait`), deployed release identity inspection (`VERSION_KEYS`, `ReleaseIdentityError`, `identifier_kind`, `identity_from_body`, `read_deployed_release`), and deploy freshness measurement (`FreshnessFailure`, `Staleness`, `measure_freshness`, `format_freshness_failure`, `check_deploy_freshness`) ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).
- Extend `infra2_sdk.ci` with gate budget constants and workflow step inspection (`SPEC_VERSION`, `GATE_WALL_CLOCK_BUDGET_S`, `SOFT_WARN_S`, `MAX_SINGLE_TEST_S`, `TARGET_PER_SHARD_S`, `SHARD_MIN`, `SHARD_MAX`, `BANNED_IN_GATE_PATTERNS`, `BANNED_GATE_MARKERS`, `GATE_EXEMPT_RE`, `read_workflow`, `workflow_read_error`, `load_workflow`, `defanged_steps`), coverage ratchet verification (`EPSILON`, `CoverageArtifactMissing`, `CoverageBaselineInvalid`, `read_coverage_summary`, `load_baseline`, `write_baseline`, `check_no_regression`), and GitHub Actions helpers (`parse_github_time`, `write_github_output`) ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).
- Extend `infra2_sdk.refs` with `SHORT_SHA_LENGTH`, `short_sha`, and `assert_after_on_main`, and export `MANIFEST_ACCEPT` in `refs.__all__` ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).
- Extend `infra2_sdk.manifests` with `assert_environment` for startup environment variable verification ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).
- Extend `infra2_sdk.secrets` with `VaultTokenTarget`, `normalize_selector`, and `policy_name` for per-service Vault AppRole naming ([#115](https://github.com/wangzitian0/infra2-sdk/issues/115)).

## 3.6.0 - 2026-10-15

### Added

- Add `infra2_sdk.runtime.llm.LlmSettings` for LLM runtime configuration and model chain resolution ([#113](https://github.com/wangzitian0/infra2-sdk/issues/113)).
- Add `PreviewStackCoordinates` dataclass and `derive_preview_coordinates` in `infra2_sdk.routing` and `infra2_sdk.__all__` ([#113](https://github.com/wangzitian0/infra2-sdk/issues/113)).
- Extend `S3Settings` with public endpoint coordinates, bucket configuration, and object key helpers ([#113](https://github.com/wangzitian0/infra2-sdk/issues/113)).
- Extend `PostgresSettings` with migration DSN, pool settings, and timeout controls ([#113](https://github.com/wangzitian0/infra2-sdk/issues/113)).

### Changed

- Update `RuntimeIdentity.from_env` and `_resolve_service_identity` to resolve `commit_sha` from `GIT_COMMIT_SHA`, `vcs.ref.head.revision`, or `infra.iac.ref` ([#113](https://github.com/wangzitian0/infra2-sdk/issues/113)).
- Update scaffold compose template to expose `CONFIGURATION_SHA256` ([#113](https://github.com/wangzitian0/infra2-sdk/issues/113)).

## 3.5.2 - 2026-10-15

### Added

- Add `PRODUCTION_REQUEST_MAX_AGE_SECONDS = 1440` (`24 * 60`) in `infra2_sdk.deploy` and `infra2_sdk.__all__` as the single source of truth for the production deploy request and approval window ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102), [infra2#1253](https://github.com/wangzitian0/infra2/issues/1253)).

### Removed

- Remove 3 public symbols with zero production and test callers across `infra2`, `finance_report`, and `truealpha` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)):
  - `deploy.DeployState`;
  - `delivery.acceleration_allowed` and `delivery.detect_disagreement`.

## 3.5.1 - 2026-10-14

### Changed

- Document `require_issued_identity` on `OtelSettings.from_env` and `init_service` in the README ([#108](https://github.com/wangzitian0/infra2-sdk/issues/108)).

### Fixed

- Replace the wall-clock `elapsed < 0.1` check in `test_sync_probe_timeout_does_not_delay_cli_event_loop_shutdown` with deterministic `threading.Event` coordination ([#99](https://github.com/wangzitian0/infra2-sdk/issues/99)).

### Removed

- Remove 12 public symbols with zero production and test callers across `infra2`, `finance_report`, and `truealpha` ([#108](https://github.com/wangzitian0/infra2-sdk/issues/108)):
  - `cli.scaffold.main`, the `infra2_sdk.cli` package, and the `infra2-scaffold` / `infra2-sdk` console script entry points;
  - `deploy.build_deploy_request`, `deploy.derive_release_evidence`, `deploy.main`, `deploy.dispatch_main`, and `deploy.deploy_health_main`;
  - `routing.RouteEndpoint` and `routing.AppRoutePreference`;
  - `runtime.environment.to_deploy_type` and `runtime.environment.APP_OWNED_TIERS`;
  - `runtime.health.health_response`;
  - `runtime.otel.OtelSettings.from_identity`.
- Remove `RuntimeIdentity` from `infra2_sdk.runtime.__all__`; `infra2_sdk.runtime.identity.RuntimeIdentity` remains the canonical symbol ([#108](https://github.com/wangzitian0/infra2-sdk/issues/108)).

## 3.5.0 - 2026-10-14

### Added

- Add `infra2_sdk.deploy.validate_evidence_urls(request, *, expected_repository=None)`. It checks that the evidence URLs are `github.com` URLs of one repository. With `expected_repository`, a request of another repository raises `ValueError` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Add `infra2_sdk.runtime.otel.REQUIRED_IDENTITY_ATTRIBUTES`: `deployment.environment.name`, `infra.service.id`, `service.version` and `infra.iac.ref` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Add the keyword `require_issued_identity` (default `False`) to `OtelSettings.from_env` and `init_service`. With an active OTLP endpoint, it requires `OTEL_SERVICE_NAME` and the four identity attributes, ignores `ENVIRONMENT`, `ENV` and `APP_ENV`, and takes the tier from `deployment.environment.name` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Add `infra2_sdk.runtime.environment.is_preview_alias`, and `canonical_json_bytes` and `canonical_sha256` in the private module `infra2_sdk._wire` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).

### Changed

- Accept the underscore preview aliases `pr_12`, `branch_main`, `commit_1ab32d5`, `tag_v1_2_3` and `canary_preview`. They give the same tier and display name as the hyphen form ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Reconcile a staging behavior tier with a preview `deployment.environment.name` in `OtelSettings.from_env`. The result is tier `preview`. A staging tier with the name `production` still raises `ValueError` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Make `resolve_app_hostname` return `<slug>-<alias>.<domain>` for a preview alias in `tier` or `slot_id` (`report-pr-5`, `report-branch-main`). An integer `slot_id` is a PR number. Other slots keep `<slug>-preview-<slot>`. Before, `slot_id="pr-5"` gave `report-preview-pr-5` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105), [#91](https://github.com/wangzitian0/infra2-sdk/issues/91)).
- Make the canary host `<slug>-canary-preview.<domain>`. Before, it was `canary-preview.<domain>` without the slug. The census of 2026-10-14 finds no consumer call with a canary tier or slot ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Use one canonical JSON hash function in `runtime.identity` and `runtime.config_schema` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).
- Generate `mem_limit` in the scaffold `compose.yaml`, so `inspect_compose` accepts it. Generate `compose_path` and `public_route = PublicRouteFacet()` in the scaffold `deploy.py` ([#105](https://github.com/wangzitian0/infra2-sdk/issues/105)).

## 3.4.0 - 2026-10-14

### Added

- Add the keyword `default_service_name` to `OtelSettings.from_env`. It is the last source of the service name ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Add the keyword-only field `sdk_disabled` to `OtelSettings`. It is true when `OTEL_SDK_DISABLED` is true, so a disabled SDK differs from a missing endpoint ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).

### Changed

- Resolve the tier, the resource attributes, the service name, the service version and the instance id in one private function. `OtelSettings.from_env`, `RuntimeIdentity.from_env` and `init_service` use it ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Set one rule for the service name: `OTEL_SERVICE_NAME`, then `service.name` in `OTEL_RESOURCE_ATTRIBUTES`, then the default name, then `unknown_service` (`OtelSettings` only). `init_service` now uses `service.name` before its `name` argument. `RuntimeIdentity.from_env` now uses `service.name` and raises `ValueError` only when no name exists ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Count a blank or padded `service.name`, `service.version` or `service.instance.id` attribute as missing, or strip it, as for an environment variable. Before, the blank text won over the next source ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Make `init_service` raise `ValueError("name must not be blank")` for an empty or blank name, before the app changes ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Change the default of `strict_otel` in `init_service` from `False` to `True`. A strict `init_service` raises `ValueError` when the tier is missing, unknown or in conflict, when `OTEL_RESOURCE_ATTRIBUTES` is malformed or disagrees with the tier, when `OTEL_SDK_DISABLED`, `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG` or `OTEL_METRIC_EXPORT_INTERVAL` is invalid, or when two aliases of one variable differ. Pass `strict_otel=False` for local runs and for services that must never stop on telemetry ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Make strict `init_service` without an endpoint run the same validation as with an endpoint. Before, it logged the missing-endpoint line and returned, so a missing tier or a malformed value stayed hidden ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Check the telemetry settings in `init_service` before the app changes. A strict error leaves no marker and no probe route, so a retry meets the real error and not `RuntimeError` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Name the variable at fault in the strict errors of `OtelSettings.from_env`: `invalid OTEL_SDK_DISABLED: ...`, `invalid OTEL_METRIC_EXPORT_INTERVAL: ...`, `invalid deployment.environment.name: ...`. `init_service` adds the way out, `pass strict_otel=False to log the problem and start` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Change non-strict `init_service`: a malformed `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_SDK_DISABLED` or sampler variable gives the Python `RuntimeWarning` also when no endpoint is set. With `OTEL_SDK_DISABLED=true` and no endpoint a deployed tier logs the disabled line at DEBUG, no longer the missing-endpoint WARNING. The level of the missing-endpoint line follows the tier that `from_env` resolved, also when it inferred the tier from `deployment.environment.name`. Every other problem stays a log record of the logger `infra2_sdk.fastapi` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- When an environment has several faults, the fault that `OtelSettings.from_env` and `RuntimeIdentity.from_env` report first can differ from 3.3.0. An environment with one fault gives the same result ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Generate `strict_otel=False` in the `app.py` of the `standalone` scaffold profile, with a comment that a deployment must also set a real `ENV` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- `runtime_env_contract()` lists 14 variables (was 34) and has `contract_version` 2. A receiver that requires version 1 rejects it. `RuntimeEnvKey` has 14 members.
- Generate the README environment table from `runtime_env_contract()` with `scripts/render_env_contract.py`. A test compares the README block and the script output byte for byte. The wheel does not ship the script.
- Lock the exported names of `infra2_sdk` and `infra2_sdk.runtime` in `tests/surface.json`. Each name has a reason: a consumer, a README section, or a recorded decision.
- The scaffolded `app.py` builds `PostgresSettings(dsn=...)` from `DATABASE_URL` and raises `RuntimeError: DATABASE_URL is required` when it is unset or empty.
- `examples/runtime_check.py` uses `check_health`, a `DependencyCheck` and `probe_http`.

### Fixed

- Fix the fail-open start-up of `init_service`. With no tier set, a deployed service without an OTLP endpoint logged at DEBUG and started ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Fix `init_service` ignoring `service.name` in `OTEL_RESOURCE_ATTRIBUTES` when `OTEL_SERVICE_NAME` is unset ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).

### Removed

- Remove the 18 public names that no consumer uses. The census of 2026-10-13 finds no reference in infra2, finance_report or truealpha, in any file type ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)):
  - `capacity.LEVELS` and `capacity.onepassword_capacity`;
  - `delivery.PREVIEW_RELEVANT_STAGES`;
  - `refs.resolve_release_identity` (use `refs.resolve_image_ref` and `refs.resolve_image_digest`) and `refs.verify_runtime_identity` (no replacement);
  - `routing.resolve_dokploy_domains`;
  - `runtime.config_schema.settings_json_schema`;
  - `runtime.health.assert_required_dependencies`; use `check_health`;
  - `runtime.http.retryable_request` and `runtime.http.parse_retry_after` (no replacement), `runtime.http.HttpCheck` (use `probe_http`);
  - `runtime.identity.runtime_identity_fingerprint`;
  - `runtime.otel.inject_trace_context` and `runtime.otel.extract_trace_context`; use `opentelemetry.propagate`;
  - `runtime.postgres.PostgresCheck` and `runtime.s3.S3Check`; wrap `probe_postgres` or `probe_s3` in a `DependencyCheck`;
  - `secrets.EnvBackend`;
  - `snapshot.verify_snapshot_artifact`.
- Remove the names that only the removed code used: `capacity.OnePasswordCapacityReport`, `capacity.Runner`, `refs.ReleaseIdentity` (no replacement), `routing.DokployDomainSpec`, `runtime.health.DependencyUnavailableError`, `runtime.environment.env_float`, `runtime.environment.env_bool` and `secrets.ReadOnlyBackendError` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Remove `deploy.DeployStatus` and the module `infra2_sdk.snapshot` with its 7 public names. No consumer uses them ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Remove `S3Settings.from_env`, `HttpClientSettings.from_env` and `PostgresSettings.from_env`. All consumers build the settings with explicit values ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Remove 20 members of `RuntimeEnvKey` and the 28 variable names they resolve from `runtime_env_contract()`: seven `HTTP_*` names, 18 S3 names (aliases included) and three database names ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Remove the unused alias `SERVICE_NAME` of `OTEL_SERVICE_NAME`. The SDK no longer reads it ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).
- Remove 31 names from `__all__` of `infra2_sdk` (18) and `infra2_sdk.runtime` (13), and `__version__` from `infra2_sdk.__all__`. They stay defined in their modules. Remove the attributes `infra2_sdk.version` and `infra2_sdk.PackageNotFoundError` ([#102](https://github.com/wangzitian0/infra2-sdk/issues/102)).

### Compatibility note

Version 3.4.0 removes public names and environment variables that no known consumer uses, and changes the default of `init_service(strict_otel=...)` to `True`. The basis is a usage census of infra2, finance_report and truealpha (production and test code, all file types, 2026-10-13 and 2026-10-14). It found no use of a removed name and no reliance on the old default: infra2 `platform/12.alerting` has passed `strict_otel=False` explicitly since infra2#1240, and `platform/30.todo` passes `strict_otel=True`. The README Compatibility section states the rule. `runtime_env_contract()` has `contract_version` 2. A consumer outside the census must read the Removed list before it moves to 3.4.0.

## 3.3.0 - 2026-10-12

### Added

- Add the keywords `strict_otel`, `log_level`, and `check_timeout_seconds` to `init_service` ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Log a warning that names `OTEL_EXPORTER_OTLP_ENDPOINT` when `init_service` runs in a deployed tier (preview, staging, production) without it ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Write `vault-policy.hcl` in the `infra2` scaffold profile ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Raise `RuntimeError` on a second `init_service` call for one app, because that call duplicated `/livez` and shut the shared providers down twice ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Add the OpenTelemetry packages to the `fastapi` extra ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).

### Changed

- Build `/readyz` and `/health` of `init_service` with `runtime.health.check_health`, so each check entry has `status`, `detail`, `duration_ms`, and `required` ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- `/health` of `init_service` now returns the `runtime.health` report: check status `failed` is now `absent`, each reason starts with the check name, and `service` stays ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Raise the `fastapi` extra lower bound to 0.142, the first release that ships `fastapi.telemetry` ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Render the scaffold `secrets.ctmpl` with `infra2_sdk.secrets.render_agent_template` from a declared manifest, and remove the `fastapi` line from the generated `requirements.txt` ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Run the dispatch and deploy-health CLIs as `python -m infra2_sdk.deploy dispatch` and `python -m infra2_sdk.deploy deploy-health`, not as `python -m infra2_sdk.dispatch` and `python -m infra2_sdk.deploy_health` ([#90](https://github.com/wangzitian0/infra2-sdk/issues/90), [#92](https://github.com/wangzitian0/infra2-sdk/pull/92)).
- Define `JSON_SCHEMA_DIALECT` once in `infra2_sdk._wire`, so `config_schema`, `health`, `identity`, and `snapshot` import it and `infra2_sdk.runtime.health.JSON_SCHEMA_DIALECT` stays importable ([#90](https://github.com/wangzitian0/infra2-sdk/issues/90), [#92](https://github.com/wangzitian0/infra2-sdk/pull/92)).

### Fixed

- Fix `/readyz` and `/health` that answered 200 when an async `db_checker` returned `False`, and fail closed on exceptions and timeouts ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Fix the OpenTelemetry shutdown that never ran on Starlette 1.x, because the SDK now stops the providers with the application lifespan ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Fix the 3.1.3 regression where `init_service` left the root logger at WARNING and dropped INFO logs ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Fix `GET /openapi.json`, which answered 500 for every app that called `init_service` because the `-> Response` annotation of the route stayed a `ForwardRef` ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Fix the scaffold vault-agent healthcheck for `--db none` with the `infra2` profile, which now tests that `.env` exists, not that it has content, when the manifest declares no secret ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).

### Removed

- Remove the six compatibility shim modules `infra2_sdk.deploy_health`, `infra2_sdk.dispatch`, `infra2_sdk.release`, `infra2_sdk.runtime.environ`, `infra2_sdk.runtime.dependencies`, and `infra2_sdk.runtime.probes`; import `infra2_sdk.deploy`, `infra2_sdk.refs`, `infra2_sdk.runtime.environment`, and `infra2_sdk.runtime.health` instead ([#90](https://github.com/wangzitian0/infra2-sdk/issues/90), [#92](https://github.com/wangzitian0/infra2-sdk/pull/92)).
- Remove `routing.LEGACY_CANARY_PR` and its mapping of the slot ids `999` and `pr-999` to the canary host, so these slot ids now resolve as ordinary preview slots ([#90](https://github.com/wangzitian0/infra2-sdk/issues/90), [#92](https://github.com/wangzitian0/infra2-sdk/pull/92)).
- Remove the keyword hooks `api_client_factory`, `dispatch_fn`, `http_get_factory`, and `poll_fn` from `deploy.dispatch_main` and `deploy.deploy_health_main`, because only the removed shims used them ([#90](https://github.com/wangzitian0/infra2-sdk/issues/90), [#92](https://github.com/wangzitian0/infra2-sdk/pull/92)).
- Remove the private alias `infra2_sdk.runtime.postgres._redact_error`; use `redact_postgres_error` instead ([#94](https://github.com/wangzitian0/infra2-sdk/issues/94), [#95](https://github.com/wangzitian0/infra2-sdk/pull/95)).
- Remove the 3.1.0 promises that the code never kept (Prometheus metrics, structured logging, graceful shutdown handling, and a generated `pyproject.toml`) and the SigNoz APM wording ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Remove the dead `FastAPIInstrumentor` branch ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).
- Remove the scaffold `generic` template, `--template generic`, and `scaffold.generate_secrets_ctmpl` ([#89](https://github.com/wangzitian0/infra2-sdk/issues/89), [#93](https://github.com/wangzitian0/infra2-sdk/pull/93)).

### Compatibility note

Version 3.3.0 removes the six compatibility shims and the private aliases that the Compatibility section of the README announced for removal after consumers moved; all known consumers have moved.

## 3.1.3 - 2026-10-12

### Fixed

- Wire FastAPI `init_service` OpenTelemetry setup directly to `infra2_sdk.runtime.otel.configure_telemetry` to enable OTLP log exporting and prevent silent telemetry loss ([#86](https://github.com/wangzitian0/infra2-sdk/issues/86), [#87](https://github.com/wangzitian0/infra2-sdk/pull/87)).
- Register application shutdown lifecycle handler in FastAPI `init_service` to unbind and flush OpenTelemetry logging handlers cleanly ([#86](https://github.com/wangzitian0/infra2-sdk/issues/86), [#87](https://github.com/wangzitian0/infra2-sdk/pull/87)).

## 3.1.2 - 2026-10-12

### Added

- Add `--profile {infra2,standalone}` support in microservice scaffolder; `standalone` generates pure 12-factor `.env.example` and Compose without Vault sidecars or external networks ([#84](https://github.com/wangzitian0/infra2-sdk/issues/84)).
- Wire PostgreSQL reachability probe into scaffolded FastAPI application when `--db postgres` is requested ([#84](https://github.com/wangzitian0/infra2-sdk/issues/84)).
- Register `infra2-sdk` script entry point alongside `infra2-scaffold` and support forwarded `scaffold` subcommand dispatch ([#84](https://github.com/wangzitian0/infra2-sdk/issues/84)).
- Add `fastapi` extra to CI wheel smoke matrix and offline `smoke_fastapi` test in `wheel_smoke.py` ([#84](https://github.com/wangzitian0/infra2-sdk/issues/84)).
- Curate dependency extras in scaffolded `requirements.txt` (`infra2-sdk[fastapi,otel,postgres]>=3.1.2`) ([#84](https://github.com/wangzitian0/infra2-sdk/issues/84)).
- Add user documentation in README for `init_service` and `infra2-scaffold` ([#84](https://github.com/wangzitian0/infra2-sdk/issues/84)).

## 3.1.1 - 2026-10-09

### Fixed

- Deduplicate string and integer parsing in `snapshot.py` and internal runtime modules using canonical `_wire.py` helpers ([#80](https://github.com/wangzitian0/infra2-sdk/issues/80), [#81](https://github.com/wangzitian0/infra2-sdk/pull/81)).
- Deduplicate evidence policy parsing in `deploy.py` through shared payload helper ([#80](https://github.com/wangzitian0/infra2-sdk/issues/80), [#81](https://github.com/wangzitian0/infra2-sdk/pull/81)).
- Deduplicate container service inspection in compose rule checker with `inspect_service_resource_limits` ([#80](https://github.com/wangzitian0/infra2-sdk/issues/80), [#81](https://github.com/wangzitian0/infra2-sdk/pull/81)).
- Prevent false deprecation warnings in `routing.py` when passing canonical `CANARY_SLOT` ([#80](https://github.com/wangzitian0/infra2-sdk/issues/80), [#81](https://github.com/wangzitian0/infra2-sdk/pull/81)).
- Remove obsolete tuple unpacking protocol from `OnePasswordCapacityReport` in `capacity.py` ([#80](https://github.com/wangzitian0/infra2-sdk/issues/80), [#81](https://github.com/wangzitian0/infra2-sdk/pull/81)).
- Remove dead private aliases `_ls_remote_rows`, `_redact_repo`, `_signal_endpoint`, `_string`, `_integer`, and `_require_exact_fields` ([#80](https://github.com/wangzitian0/infra2-sdk/issues/80), [#81](https://github.com/wangzitian0/infra2-sdk/pull/81)).

## 3.1.0 - 2026-10-09

### Added

- Introduce `infra2-sdk scaffold` CLI command for AST-compliant microservice scaffolding ([#75](https://github.com/wangzitian0/infra2-sdk/issues/75), [#78](https://github.com/wangzitian0/infra2-sdk/pull/78)).
- Introduce `init_service` 1-line FastAPI initializer with OpenTelemetry, Prometheus metrics, structured logging, and health routes ([#75](https://github.com/wangzitian0/infra2-sdk/issues/75), [#78](https://github.com/wangzitian0/infra2-sdk/pull/78)).
- Add template generators for `compose.yaml`, `vault-agent.hcl`, `vault-policy.hcl`, `deploy.py`, and `pyproject.toml` ([#75](https://github.com/wangzitian0/infra2-sdk/issues/75), [#78](https://github.com/wangzitian0/infra2-sdk/pull/78)).

## 3.0.2 - 2026-10-06

### Fixed

- Harden external subprocess calls with explicit `timeout=30.0s` and structured timeout error handling in `onepassword_capacity` and `OnePasswordBackend._op` ([#73](https://github.com/wangzitian0/infra2-sdk/issues/73)).
- Add statement timeout configuration to `PostgresSettings` and `probe_postgres` ([#73](https://github.com/wangzitian0/infra2-sdk/issues/73)).
- Close HTTP connection pool and error streams in `github_api_client` and `urllib_transport` ([#73](https://github.com/wangzitian0/infra2-sdk/issues/73)).
- Bound concurrent sync probe worker threads in `_run_sync_probe` using an asynchronous semaphore ([#73](https://github.com/wangzitian0/infra2-sdk/issues/73)).
- Fail closed on malformed production evidence policy files during release evidence derivation ([#73](https://github.com/wangzitian0/infra2-sdk/issues/73)).
- Fix test assertions and eliminate tautological checks in `test_deploy.py` and `test_compat_shims.py` ([#73](https://github.com/wangzitian0/infra2-sdk/issues/73)).

## 3.0.1 - 2026-10-06

### Fixed

- Eradicate residual internal imports of backwards-compatibility shims across runtime modules (`config_schema`, `http`, `identity`) and test suites, ensuring pure unidirectional SSOT dependency flow ([#71](https://github.com/wangzitian0/infra2-sdk/issues/71)).

## 3.0.0 - 2026-10-06

### Removed

- Eradicate legacy `infra2_sdk.images` module and `data/platform_images.yaml` ([#66](https://github.com/wangzitian0/infra2-sdk/issues/66)).
- Eradicate legacy `RuntimeIdentity.to_otel_resource_attributes()` method ([#66](https://github.com/wangzitian0/infra2-sdk/issues/66)).
- Prune obsolete tests and consolidate legacy test suites into canonical domain suites ([#68](https://github.com/wangzitian0/infra2-sdk/issues/68)).

### Changed

- Consolidate secondary modules into canonical primary modules with backwards-compatible shims ([#66](https://github.com/wangzitian0/infra2-sdk/issues/66), [#68](https://github.com/wangzitian0/infra2-sdk/issues/68)):
  - `infra2_sdk.deploy`: Directly implements dispatch and deploy health polling (shims: `dispatch`, `deploy_health`).
  - `infra2_sdk.refs`: Directly implements release identity resolution (shim: `release`).
  - `infra2_sdk.runtime.environment`: Directly implements environment vocabulary and variables (shim: `runtime.environ`).
  - `infra2_sdk.runtime.health`: Directly implements dependency declarations, probes, and health check runner (shims: `runtime.dependencies`, `runtime.probes`).
- Streamline documentation, removing ancient v0.2 and v2.0 eradication historical notes ([#68](https://github.com/wangzitian0/infra2-sdk/issues/68)).
- Update module table and package version to 3.0.0.

## 2.7.0 - 2026-10-06

### Added

- Export canonical submodules and capability symbols in `infra2_sdk.__init__` and `infra2_sdk.runtime.__init__` (`__all__`), enabling natural Python introspection and autocompletion ([#64](https://github.com/wangzitian0/infra2-sdk/issues/64)).
- Export public `redact_postgres_error(detail, settings)` in `infra2_sdk.runtime.postgres` with `_redact_error` retained as backwards-compatible alias ([#63](https://github.com/wangzitian0/infra2-sdk/issues/63)).
- Add `tests/test_exports.py` guarding export completeness and import isolation without third-party extras.

## 2.6.0 - 2026-10-06

### Changed

- Deprecate `routing.LEGACY_CANARY_PR` (PR 999) mapping as infra2 and consumers have migrated to canonical `CANARY_SLOT` (`canary-preview`).
- Standardize runtime schema manifests and routing resolution on canonical identifiers.

## 2.5.0 - 2026-10-05

### Added

- `deploy.verify_production_evidence`: Verifies production deploy requests against GitHub API actions and pull requests.
- `deploy.derive_release_evidence`: Derives release evidence from GitHub workflow runs and merged pull requests.
- `deploy.canonical_json`: Serializes `DeployRequest` to deterministic canonical wire JSON.
- `deploy.fetch_production_evidence_policy`: Fetches the application production evidence contract from GitHub.
- CLI entrypoints for deploy protocol contracts and operations:
  - `python -m infra2_sdk.deploy`: Build requests, derive evidence, and verify production evidence.
  - `python -m infra2_sdk.dispatch`: Dispatch requests to infra2 receiver and wait for completion.
  - `python -m infra2_sdk.deploy_health`: Poll HTTP health endpoints until healthy with version checks.

## 2.4.1 - 2026-10-05

### Fixed

- `runtime.environment.to_environment_tier` now resolves the SDK's own canary slot name
  (`"canary-preview"`) to `EnvironmentTier.PREVIEW` instead of raising `unknown environment`.
  infra2 issues that name as the canary slot's `deployment.environment.name`, so every consumer
  that derives the tier from the issued identity (for example `OtelSettings.from_env`) failed on
  the canary slot ([#54](https://github.com/wangzitian0/infra2-sdk/issues/54)).
- `CANARY_SLOT` is now defined once in `runtime.environment`; `routing.CANARY_SLOT` (and the
  top-level export) re-exports the same object. No public name changed.

## 2.4.0 - 2026-10-05

Completes the observability base package, publishes the private helpers consumers imported,
and cleans up residue ([#52](https://github.com/wangzitian0/infra2-sdk/issues/52)).

### Added

- `runtime.otel.extract_trace_context(headers)`: inbound W3C Trace Context to an OpenTelemetry
  context (case-insensitive header names; a missing or malformed `traceparent` is a new root
  trace, not an error). `inject_trace_context` gains a keyword-only `context=` argument.
- Sampler configuration through the standard `OTEL_TRACES_SAMPLER` / `OTEL_TRACES_SAMPLER_ARG`
  (`always_on`, `always_off`, `traceidratio`, `parentbased_*`): keyword-only
  `OtelSettings.traces_sampler` / `traces_sampler_arg`, loaded by `OtelSettings.from_env`
  (strict mode raises on an invalid value; otherwise it is reported and discarded), and
  registered in `runtime_env_contract()` (additive, contract version unchanged).
- `configure_telemetry(..., capture_logs=True)` and `TelemetryProviders.logging_handler`: with
  `set_global=True` an OpenTelemetry logging handler bound to this call's `LoggerProvider` is
  attached to the root logger explicitly (not through the instrumentor's version-dependent
  auto-instrumentation) and removed by `shutdown()`.
- `runtime.health`: `check_health(checks, required=... | manifest=..., tier=...)` and
  `health_response(results, required=...)` return `(status_code, body)` with the
  `{"status": "healthy"|"degraded"|"unhealthy", "checks": {...}, "reasons": [...]}` body of
  infra2's health-check contract. A required dependency that is absent, raised, timed out or was
  never probed is 503 with reasons; exceptions are never turned into a 200. Also exported from
  `infra2_sdk.runtime`.
- Public `runtime.otel.signal_endpoint`, `refs.ls_remote_rows` (its `runner` now defaults to
  `subprocess.run`) and `refs.redact_repo`.
- `py.typed` marker, shipped in the wheel and sdist: type checkers now use the SDK's
  annotations. A consumer that configured `ignore_missing_imports` for `infra2_sdk` because the
  package was untyped should re-run its type check when it upgrades.
- Release-hygiene tests: README version pins equal the package version, the CHANGELOG has an
  entry for it, every public module is in the README table, and `py.typed` ships.

### Changed

- `configure_telemetry(set_global=True)` is idempotent: while the first installation is active
  a second call returns it (a `RuntimeWarning` if the settings differ) instead of building a
  second set of exporters and attaching a second handler. A global provider that was already set
  by another component is reported with a `RuntimeWarning`.
- The tracer provider's sampler is now built from `OtelSettings` only; `configure_telemetry`
  no longer lets the OpenTelemetry SDK read `OTEL_TRACES_SAMPLER` from the ambient process
  environment. `OtelSettings.from_env()` reads it, so the usual path is unchanged. No consumer
  calls `configure_telemetry` today.
- `infra2_sdk.capacity`, `release` and `secrets` import the transport from `infra2_sdk.transport`.
- README: install examples pin the current release, the module table lists every public module.

### Deprecated (removed in 3.0.0)

- The `infra2_sdk.images` module: nothing consumes it and its catalog is not kept in sync with
  infra2's compose pins. Importing it or calling its functions emits a `DeprecationWarning`.
- `RuntimeIdentity.to_otel_resource_attributes()` (deprecated since 2.1.0): now warns. Use
  `to_standard_otel_resource_attributes()`.
- `runtime.otel._signal_endpoint`, `refs._ls_remote_rows` and `refs._redact_repo`: plain aliases
  of the public names, kept so existing imports (and patches) keep working. Migrate to
  `signal_endpoint`, `ls_remote_rows` and `redact_repo`; the aliases are removed once no
  consumer imports them.

### Removed

- The `minio` and `mc` entries of `data/platform_images.yaml`: infra2 no longer runs MinIO
  (object storage is RustFS) and no correct digest exists to replace them.
- The private `infra2_sdk._transport` compatibility shim (no consumer imports it).

### Release process

- The v2.3.1 `Release` run failed at `gh release create` ("a release with the same tag name
  already exists") because the release had been created by hand while the workflow was still
  running, so its assets were built locally rather than by the workflow. Let the tag push create
  the release; see [CONTRIBUTING.md](CONTRIBUTING.md#releasing).

### Planned for 3.0.0

- Remove `infra2_sdk.images`, `RuntimeIdentity.to_otel_resource_attributes()` and the private
  aliases listed above.

## 2.3.1 - 2026-09-25

- `infra2_sdk.routing`: canonical domain, routing and Dokploy domain specifications; `build_deploy_request`.

## 2.3.0 - 2026-09-25

- `infra2_sdk.images` platform image catalog; compose rules CLI (`python -m infra2_sdk.rules`).

## 2.2.0 - 2026-09-25

- Compose resource-limit and image-pin rules extracted into `infra2_sdk.rules.compose`.

## 2.1.1 - 2026-09-23

- Optional secret schema support; production `assert` statements replaced by exceptions.

## 2.1.0 - 2026-09-23

- Environment tier resolution unified; `infra2_sdk.transport` exported.

## 2.0.1 - 2026-09-23

- Runtime type hints restored; critical probe signals passed through.

## 2.0.0 - 2026-09-23

- Deprecated v1 symbols removed (listed in the README's Compatibility section).
