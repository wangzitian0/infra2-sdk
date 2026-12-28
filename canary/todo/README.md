# Canary Todo

The reference App of the SDK. Each release of the SDK publishes its image,
`ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z`, which runs that SDK version. infra2 runs it on
Staging, with a real LLM call, before an App moves to the release.

## What each file shows

| File | Shows |
|---|---|
| `app.py` | A FastAPI App: `init_service` with checks for PostgreSQL, Redis and S3; Todo CRUD on PostgreSQL (`/api/todos`); a text upload and delete on S3 with a presigned download (`/api/attachments`); an LLM summary with `create_llm_agent`, `stream_text` and `sse_response` (`POST /api/todos/summary`); `/api/canary/status`; the health routes are those of `init_service` |
| `worker.py` | A worker: `Telemetry.init`, a log context and one HTTP probe with `create_http_client` (`--once`, `--health-url`, `--validate-env`) |
| `canary_settings.py` | `CanarySettings`: each variable that the Canary code reads, with the shared names from `RuntimeEnvKey`; the manifest comes from it at start |
| `env.manifest.json` | The environment manifest of `CanarySettings`, from `python -m infra2_sdk.config export canary_settings:CanarySettings --json env.manifest.json --source canary/todo` in `canary/todo`; the check `env_manifest` keeps it current, and infra2 syncs and validates it for each Canary App |
| `canary_schema.py`, `migrations/`, `alembic.ini` | The schema as SQLAlchemy metadata, the one source for Alembic and `delivery check-schema` |
| `runtime-hooks.manifest.json` | The one hooks manifest: `env_manifest`, `unit` and `stack` for the pipeline of the repository (`delivery run local.pre`, `ci.pre`), and, for the stages after a deploy, `"inherit": "sdk"` (the default checks `smoke` and `health` of the SDK, [docs/delivery.md](../../docs/delivery.md)), the three gates and `scheduled_audit`. Its `schema_check` names the schema for `delivery check-schema` and for the infra2 schema gate before a deploy |
| `gate.py` | The gate of a running slot, read once: `/api/health` with `status: healthy`, the service key (`--service`, required), and the release (`version` and the installed `sdk_version`). The check `health` of the SDK, which runs before it, does the waiting. The row `sso` (`delivery surface --expect-status`) reads the login wall of the LLM route and tries again until its deadline |
| `journey.py` | One user journey against a running slot, under one trace id (below); it is in the image |
| `stack_check.py` | The App on its own stack (`compose.yaml`): the integration check that `stack` runs |
| `compose.yaml`, `testkit.env` | The App on the stand-ins of [the testkit](../../docs/testkit.md), and the client id, key and model answer that the Canary asks of it |
| `ui.py` | The page at `/` |

For a minimal new FastAPI App template with zero Canary probes or file renames, see [starter/README.md](../../starter/README.md).

## The journey

One command checks a running slot as a user would, with the standard library only:

```bash
python journey.py <base_url> [--read-only] [--summary]   # in the image: /app/journey.py
```

It reads the health, creates, lists and completes a todo, uploads a text file, downloads it by its
presigned URL, compares the bytes, deletes both and checks that they are gone. The cleanup runs
also after a failed step. `--read-only` sends GETs only. `--summary` adds the LLM summary; behind
a login wall it fails, as the journey sends no login. It prints one JSON line,
`{"trace_id", "started_at", "finished_at", "ok", "steps": [{"name", "ok", "detail"}]}`, and exits 0
only when each step passed.

To check the monitoring, search for `trace_id`: each request carries it in a sampled W3C
`traceparent`, and the App continues that trace in its server spans (FastAPI reads the header).
`/health` and `/api/health` make no span.

The upload routes: `PUT /api/attachments/{name}` takes a raw `text/plain` body of at most 64 KiB
and answers 201 with `{"key": "uploads/<unique>-<name>"}`; `DELETE /api/attachments?key=...`
deletes only under `uploads/`. The object is `<S3_KEY_PREFIX><key>`. The download is
`GET /api/attachments/presign?key=...`, so where the journey runs must reach the URL: set
`S3_PUBLIC_ENDPOINT` when `S3_ENDPOINT` is internal. The routes have no login of their own, as the
todo routes have none.

## Rules it keeps

- **Migrations before the app.** `alembic -c alembic.ini upgrade head` with `DATABASE_URL` makes
  the schema before the app serves (the start command of the image runs it, as in `starter/`).
  Request handlers run no DDL: a request without the `todos` table gets HTTP 503 that names
  the command. The first revision adopts a table that a platform made, with its rows, and has no
  downgrade.
- **Three states for infra2.** `/api/canary/status` reports `pass`, `fail` or `unconfigured`
  for each dependency, which infra2 reads. It runs the probes on each request and keeps no result; requests that arrive together share the run in flight.
  `/health` and `/api/health` are the routes of `init_service`: HTTP 200, and `status` is
  `healthy` or `degraded` with one entry in `checks` for each gating dependency (the SDK keeps
  that result for 5 s). Read the body, not the status code.
- **An explicit environment reader.** `CanarySettings` marks `DATABASE_URL` and
  `INFRA_SERVICE_ID` required, and `validate_startup_environment()` stops the app without them.
  An empty optional credential (`REDIS_URL`, `S3_*`, `LLM_API_KEY`) does not stop it:
  `/api/canary/status` reports that dependency as `unconfigured`.
- **The service key comes from the platform.** The app, the worker and the gates read it only
  from `INFRA_SERVICE_ID`, which infra2 sets in each App container and hook environment.
  Without it the app and the worker do not start, and each gate row stops. `/api/canary/status` reports it as `service`
  and `/api/health` as `infra_service_id`; `service` of the SDK body is the telemetry name
  (`CANARY_SERVICE_NAME`), which the platform also sets for each instance. The image
  holds no key, so one image runs as each service of its SDK line, for example `todo_v4_16/app`.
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
| CI (jobs `app-images`, `app-images-publish`) | the reusable workflows of [docs/app-images.md](../../docs/app-images.md), with `compose.images.yaml` | `journeys/`: `journey.py` against the image built in the job; only a manual run publishes it |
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
  are stubbed by an in-process HTTP stub.
- `stack`: `stack_check.py` sets `INFRA_SERVICE_ID` to the manifest `service` (`todo/app`) and
  starts `compose.yaml` with `docker compose` or `podman compose` (which runs Compose, not
  `podman-compose`):
  the stand-ins of [the testkit](../../docs/testkit.md) (PostgreSQL, Redis, S3, an
  OpenTelemetry Collector, OpenPanel and the model). It checks the
  migrations (`alembic check`), `delivery check-schema --manifest` (class A, no pending migration), the
  health routes, Todo CRUD, the LLM summary and its SSE stream, the worker, and what the
  stand-ins received: OTLP signals by service name, OpenPanel events and model calls.
  Then it runs the gates of the App against the stack as in a preview
  (`delivery run preview.post --app-url http://127.0.0.1:8000`), and stops Redis, S3 and PostgreSQL in turn (the probe of each turns red, `/api/health` says
  `degraded`, `/api/canary/status` gives 503 and the gate fails; then each starts again). It needs a container runtime and about two minutes (105 s with the image built, 145 s with the build), so it is not in `local.pre`.
- Image: `Dockerfile` installs the built wheel from `dist/` (`uv build --wheel`), as an App
  installs the SDK, and the `canary` group from `uv.lock`. `.dockerignore` keeps `src/` out of
  the build context. `scripts/check_canary_image_sdk.sh` fails when the image runs another SDK
  version or an SDK that is not from a wheel. A release builds the image from the wheel of
  the GitHub release, and pushes the image of a tag one time: a second run of the tag keeps
  the image that the registry holds.

- **Image and standalone runs.** `compose.yaml` defaults to `CANARY_TODO_IMAGE=infra2-canary-todo:local`
  (`CANARY_PULL_POLICY=missing`), `S3_BUCKET=canary-todo`, `ENVIRONMENT=staging`, and
  `SERVICE_VERSION=local-standalone`. Pass a published release image directly to run the same
  compose file without building:

  ```bash
  CANARY_TODO_IMAGE=ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z \
    SERVICE_VERSION=vX.Y.Z INFRA_SERVICE_ID=canary/app \
    docker compose -f canary/todo/compose.yaml up -d
  ```

- **SSO headers.** `/api/auth/me` and `/` recognize both Authentik forward-auth
  (`X-authentik-*`) and Cloudflare Access (`Cf-Access-Authenticated-User-Email`,
  `Cf-Access-Client-Id`, `Cf-Access-Jwt-Assertion`).

## Not covered here

- `STAGE_METADATA` of `delivery`: the infra2 runner reads it; an App does not.
- A real LLM: only infra2 Staging calls one.
