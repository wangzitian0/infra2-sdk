# Canary Todo

The Canary Todo service proves all seven `infra2_sdk` modules (`config`, `telemetry`, `http`, `service`, `storage`, `llm`, `delivery`) end-to-end across API, worker, schema, and delivery paths before downstream applications adopt a release.

- Code: `app.py`, `ui.py`, `worker.py`, `canary_settings.py`, `canary_schema.py`.
- Schema: `canary_schema.py` holds the SQLAlchemy metadata (`METADATA`), the one source for the Alembic migrations in `migrations/` and for `delivery check-schema`. Run `alembic -c alembic.ini upgrade head` with `DATABASE_URL` before the app: the app makes no table, and a request without the table gets HTTP 503. The first revision adopts a `todos` table that a platform made before, with its rows. The dependency group `canary` of `pyproject.toml` holds SQLAlchemy and Alembic; they are not dependencies of the wheel.
- Environment: `canary_settings.py` (`CanarySettings`) is the single process environment reader and generates `EnvironmentManifest` directly at startup without checked-in duplicate JSON/Markdown artifacts.
- Hooks: `canary/todo/runtime-hooks.manifest.json` declares the standalone Schema v3 `smoke` (`worker.py --once`) and `health` (`delivery poll`) hooks; multi-stage `platform/todo` deployment hooks live in `infra2` (`platform/30.todo/`).
- Standalone verification: `scripts/check_canary_standalone.sh` brings up `canary/todo/compose.yaml` (PostgreSQL, Redis, RustFS S3, OTLP stub, web service) and exercises `/api/canary/status`, `/livez`, `/health`, `/api/health`, Todo CRUD, `worker.py --once --validate-env`, `infra2_sdk.delivery check-schema` with the real metadata and Alembic configuration (rollback class A, no pending migration), fault injection (`503 -> 200`), and `infra2_sdk.delivery check-hooks` / `poll`.
- Cross-origin requests: allowed only when `ENVIRONMENT` is a local tier (`local_dev`, `local_test`). A deployed slot serves its page and API from one origin, and platform probes call it server to server.
- Image: `Dockerfile` installs `infra2-sdk` directly from this repository (`ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z`).
- Tests: `pytest canary/todo/tests`.
