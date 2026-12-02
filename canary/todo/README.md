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
| `canary_settings.py` | `CanarySettings`, the one reader of the environment; the manifest comes from it at start |
| `canary_schema.py`, `migrations/`, `alembic.ini` | The schema as SQLAlchemy metadata, the one source for Alembic and `delivery check-schema` |
| `runtime-hooks.manifest.json` | The `smoke` and `health` hooks of a standalone run |
| `ui.py` | The page at `/` |

## Rules it keeps

- **Migrations before the app.** `alembic -c alembic.ini upgrade head` with `DATABASE_URL` makes
  the schema. The app runs no DDL: a request without the `todos` table gets HTTP 503 that names
  the command. The first revision adopts a table that a platform made, with its rows, and has no
  downgrade.
- **Three states for infra2.** `/api/canary/status` reports `pass`, `fail` or `unconfigured`
  for each dependency, which infra2 reads. It keeps its result for `STATUS_CACHE_TTL_SECONDS`
  (30 s by default), so `init_service` runs with `cache_seconds=0`: one cache, not two.
- **An explicit environment reader.** `CanarySettings` marks `DATABASE_URL` required in the
  manifest, and the app still starts without it to report it as `unconfigured`.
- **CORS only for a local run.** It is on only when `ENVIRONMENT` is `local_dev` or
  `local_test`; a deployed slot serves its page and API from one origin.
- **SQLAlchemy and Alembic stay out of the wheel.** They are the dependency group `canary` of
  `pyproject.toml`; the app needs only the names of `canary_schema.py` and does not load them.

## Run it

- Tests: `pytest canary/todo/tests`. PostgreSQL is a fake that refuses DDL; the LLM answers
  are recorded (`tests/cassettes/`).
- Standalone: `scripts/check_canary_standalone.sh` starts `compose.yaml` with `docker compose`
  or `podman compose`: PostgreSQL 16, Redis 7, an S3 store (RustFS), an OTLP stub and an LLM
  stub. It runs the migrations, `alembic check`, `delivery check-schema` with the metadata and
  the Alembic configuration (class A, no pending migration), the health routes, Todo CRUD, the
  worker, a stop of Redis (503, then 200 again), and `delivery check-hooks` and `poll`. CI runs
  it as the job `canary-todo`.
- Image: `Dockerfile` installs the built wheel from `dist/` (`uv build --wheel`), as an App
  installs the SDK, and the `canary` group from `uv.lock`. `.dockerignore` keeps `src/` out of
  the build context. `scripts/check_canary_image_sdk.sh` fails when the image runs another SDK
  version or an SDK that is not from a wheel. A release builds the image from the wheel of
  the GitHub release.

## Not covered here

- The Python names of `delivery`: the Canary uses its commands only (#338).
- A worker that gets SIGTERM: `tests/test_telemetry.py` of the SDK covers it; the standalone
  check does not.
- A real LLM: only infra2 Staging calls one.
