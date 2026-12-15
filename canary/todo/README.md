# Canary Todo

The reference App of the SDK. Each release of the SDK publishes its image,
`ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z`, which runs that SDK version. infra2 runs it on
Staging, with a real LLM call, before an App moves to the release.

Which public names of the SDK it uses: [#338](https://github.com/wangzitian0/infra2-sdk/issues/338), updated by CI.

## What each file shows

| File | Shows |
|---|---|
| `app.py` | A FastAPI App: `init_service` with checks for PostgreSQL, Redis and S3; Todo CRUD on PostgreSQL (`/api/todos`); an LLM summary with `create_llm_agent`, `stream_text` and `sse_response` (`POST /api/todos/summary`); `/api/canary/status`; `/api/health` |
| `worker.py` | A worker: `Telemetry.init`, a log context and one HTTP probe with `create_http_client` (`--once`, `--health-url`, `--validate-env`) |
| `canary_settings.py` | `CanarySettings`: each variable that the Canary code reads, with the shared names from `RuntimeEnvKey`; the manifest comes from it at start |
| `env.manifest.json` | The environment manifest of `CanarySettings`, from `python -m infra2_sdk.config export canary_settings:CanarySettings --json env.manifest.json --source canary/todo` in `canary/todo`; the check `env_manifest` keeps it current, and infra2 syncs and validates it for each Canary App |
| `canary_schema.py`, `migrations/`, `alembic.ini` | The schema as SQLAlchemy metadata, the one source for Alembic and `delivery check-schema` |
| `runtime-hooks.manifest.json` | The one hooks manifest: `env_manifest`, `unit` and `stack` for the pipeline of the repository (`delivery run local.pre`, `ci.pre`), and, for the stages after a deploy, `"inherit": "sdk"` (the default checks `smoke` and `health` of the SDK, [docs/delivery.md](../../docs/delivery.md)), the three gates and `scheduled_audit`. Its `schema_check` names the schema for `delivery check-schema` and for the infra2 schema gate before a deploy |
| `gate.py` | The gate of a running slot: `/api/health` with a fresh verdict, the service key (`--service`, required), the release (`version` and the installed `sdk_version`), and SSO on the LLM route |
| `stack_check.py` | The App on its own stack (`compose.yaml`): the integration check that `stack` runs |
| `ui.py` | The page at `/` |
| `Dockerfile.starter`, `starter-ci.yml` | Copy-pasteable standalone App Dockerfile and GitHub Actions CI template (no monorepo coupling) |

## Use Canary Todo as your Starter

To create a new Python FastAPI App for `infra2`, copy these files to the root of the App
repository and adapt them to your project name:

| From `canary/todo` | To the App repository |
|---|---|
| `app.py`, `ui.py`, `worker.py` (optional), `gate.py`, `alembic.ini`, `migrations/`, `env.manifest.json`, `runtime-hooks.manifest.json` | the same names |
| `canary_settings.py`, `canary_schema.py` | `settings.py`, `schema.py` (update the imports in `app.py`, `worker.py` and `migrations/env.py`) |
| `Dockerfile.starter`, `starter-ci.yml` | `Dockerfile`, `.github/workflows/ci.yml` |

1. **Dependencies (`pyproject.toml`, `uv.lock`)**: pin the released `infra2-sdk` GitHub wheel URL
   with the extras that you use, and put `alembic` and `sqlalchemy` in `[project.dependencies]`.
   The Canary keeps them in the dependency group `canary` only because it lives in the SDK
   repository; `Dockerfile.starter` installs `[project.dependencies]`.
2. **Settings (`settings.py`)**: keep only the `RuntimeEnvKey` variables your App reads plus your
   own config fields, then run `python -m infra2_sdk.config export settings:Settings --json env.manifest.json`.
   A variable that only some tiers need sets `required_in`, and the App checks it with
   `assert_env(manifest, tier=resolve_tier(os.environ))`. Keep `required` on a variable that
   infra2 composes (for example `DATABASE_URL`).
3. **App & Migrations (`app.py`, `schema.py`, `migrations/`)**: wire `assert_env`,
   `init_service` and `serve`. `init_service` mounts `/health` and `/api/health` by default
   (`include_api_health=True`); infra2 and the SDK checks `smoke` and `health` call `/api/health`.
   The Canary passes `include_api_health=False` only because its own `/api/health` reports
   `INFRA_SERVICE_ID` and its probe verdict for the platform; a normal App does not copy that.
   Optional: `GET /api/attachments/presign`, or `worker.py` (`compose.yaml` `worker` profile).
4. **Hooks (`runtime-hooks.manifest.json`)**: keep `"inherit": "sdk"` (the default `smoke` and
   `health` checks), adapt `service`, `schema_check`, `unit` and the gate checks, then run
   `python -m infra2_sdk.delivery doctor` in the App repository to verify manifest rules, all
   7 train slots, stage budgets, and script paths.
5. **Build & CI (`Dockerfile`, `.github/workflows/ci.yml`)**: set `IMAGE_NAME`, then push your
   initial `v0.1.0` tag on `main`. For Next.js frontends, see [docs/frontend.md](../../docs/frontend.md).

## Rules it keeps

- **Migrations before the app.** `alembic -c alembic.ini upgrade head` with `DATABASE_URL` makes
  the schema before the app serves: `Dockerfile.starter` runs it in the container before
  `exec python /app/app.py`, and the local `compose.yaml` runs it in the service `db-init`.
  Request handlers run no DDL: a request without the `todos` table gets HTTP 503 that names
  the command. The first revision adopts a table that a platform made, with its rows, and has no
  downgrade.
- **Three states for infra2.** `/api/canary/status` reports `pass`, `fail` or `unconfigured`
  for each dependency, which infra2 reads. It keeps its result for `STATUS_CACHE_TTL_SECONDS`
  (30 s by default), so `init_service` runs with `cache_seconds=0`: one cache, not two.
- **An explicit environment reader.** `CanarySettings` marks `DATABASE_URL` and
  `INFRA_SERVICE_ID` required, and `validate_startup_environment()` stops the app without them.
  An empty optional credential (`REDIS_URL`, `S3_*`, `LLM_API_KEY`) does not stop it:
  `/api/canary/status` reports that dependency as `unconfigured`.
- **The service key comes from the platform.** The app, the worker and the gates read it only
  from `INFRA_SERVICE_ID`, which infra2 sets in each App container and hook environment.
  Without it the app and the worker do not start, and each gate row stops. `/api/canary/status` and `/api/health` report it as `service`; `/health`
  of the SDK reports the telemetry name (`CANARY_SERVICE_NAME`), which the platform also sets
  for each instance. The image
  holds no key, so one image runs as each service of its SDK line, for example `todo_v4_15/app`.
  The manifest `service` is `todo/app`. The local stack sets the key to that value.
- **CORS only for a local run.** It is on only when `ENVIRONMENT` is `local_dev` or
  `local_test`; a deployed slot serves its page and API from one origin.
- **SQLAlchemy and Alembic stay out of the wheel.** They are the dependency group `canary` of
  `pyproject.toml`; the app needs only the names of `canary_schema.py` and does not load them.

## Run it

The Canary runs the default pipeline of the SDK, from the repository root:

| When | Command | Runs |
|---|---|---|
| Before a push (Git hook) | `python -m infra2_sdk.delivery run local.pre --manifest canary/todo/runtime-hooks.manifest.json` | `env_manifest`, `unit` |
| By hand, the whole App | `python3 canary/todo/stack_check.py` | `stack` (and `preview.post`) |
| CI (job `canary-todo`) | `... run ci.pre --manifest canary/todo/runtime-hooks.manifest.json` | `env_manifest`, `unit`, `stack` |

Run it with `uv run` (or an active virtual environment), so `python3` is the one with the SDK.
From the repository root, `python -m infra2_sdk.delivery doctor --cwd canary/todo` checks the
manifests of the Canary.
The release gates check the version of the slot: against a deployed slot, give the release,
for example `run staging.post --app-url https://... --version-ref v4.16.1`.
CI keeps the JSON result of `ci.pre` as the artifact `canary-ci-pre`.

- `env_manifest`: `python -m infra2_sdk.config check canary_settings:CanarySettings --json env.manifest.json --source canary/todo`
  (in `canary/todo`) fails when `env.manifest.json` is not the manifest of `CanarySettings`. To
  update it, run the same command with `export`.
- `unit`: `pytest canary/todo/tests`. PostgreSQL is a fake that refuses DDL; the LLM answers
  are recorded (`tests/cassettes/`).
- `stack`: `stack_check.py` sets `INFRA_SERVICE_ID` to the manifest `service` (`todo/app`) and
  starts `compose.yaml` with `docker compose` or `podman compose`:
  PostgreSQL 16, Redis 7, an S3 store (RustFS), an OTLP stub and an LLM stub. It checks the
  migrations (`alembic check`), `delivery check-schema --manifest` (class A, no pending migration), the
  health routes, Todo CRUD, the LLM summary and its SSE stream, the worker and the OTLP export.
  Then it runs the gates of the App against the stack as in a preview
  (`delivery run preview.post --app-url http://127.0.0.1:8000`), and stops Redis (503, then 200
  again). It needs a container runtime and about one minute (55 s on a laptop), so it is not in `local.pre`.
- Image: `Dockerfile` installs the built wheel from `dist/` (`uv build --wheel`), as an App
  installs the SDK, and the `canary` group from `uv.lock`. `.dockerignore` keeps `src/` out of
  the build context. `scripts/check_canary_image_sdk.sh` fails when the image runs another SDK
  version or an SDK that is not from a wheel. A release builds the image from the wheel of
  the GitHub release, and pushes the image of a tag one time: a second run of the tag keeps
  the image that the registry holds.

## Not covered here

- `STAGE_METADATA` of `delivery`: the infra2 runner reads it; an App does not (#338).
- A worker that gets SIGTERM: `tests/test_telemetry.py` of the SDK covers it; `stack` does not.
- SSO on the LLM route: the local stack has no SSO, so `preview_gate` does not check it; the
  Staging and production gates do (`--sso`).
- A real LLM: only infra2 Staging calls one.
