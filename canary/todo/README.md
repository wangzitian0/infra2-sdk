# Canary Todo

The reference App of the SDK. Each release of the SDK publishes its image,
`ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z`, which runs that SDK version. infra2 runs it on
Staging, with a real LLM call, before an App moves to the release.

## What each file shows

| File | Shows |
|---|---|
| `app.py` | A FastAPI App: `init_service` with checks for PostgreSQL, Redis and S3; accounts with `infra2_sdk.auth` (`/api/users`); todos with an author, a due date and a project on PostgreSQL (`/api/todos`); the list that everyone reads and a view session on Redis (`/api/session`); an avatar on S3, served through the App and by a presigned URL (`/api/users/me/avatar`); a weekly report with `create_llm_agent`, `stream_text` and `sse_response` (`POST /api/todos/summary`); a reminder on Prefect (`POST /api/todos/{id}/remind`); `/api/canary/status`; the health routes are those of `init_service` |
| `operations.py` | Each thing that a user does, one name for each. A route of this table records a metric, a log line and, when it works, a product event |
| `feed.py` | The list that everyone reads, kept in Redis, newest first |
| `report.py` | The input of the weekly report: done in the last 7 days, overdue, due in the next 7, with days relative to `as_of` |
| `reminders.py` | The process that serves the reminder flow; it is in the image (`python /app/reminders.py`) |
| `demo_data.py` | The demo: a flat being renovated, eight weeks back and two ahead |
| `worker.py` | A worker: `Telemetry.init`, a log context and one HTTP probe with `create_http_client` (`--once`, `--health-url`, `--validate-env`) |
| `canary_settings.py` | `CanarySettings`: each variable that the Canary code reads, with the shared names from `RuntimeEnvKey`; the manifest comes from it at start |
| `env.manifest.json` | The environment manifest of `CanarySettings`, from `python -m infra2_sdk.config export canary_settings:CanarySettings --json env.manifest.json --source canary/todo` in `canary/todo`; a CI step keeps it current, and infra2 syncs and validates it for each Canary App |
| `canary_schema.py`, `migrations/`, `alembic.ini` | The schema as SQLAlchemy metadata, the one source for Alembic and `delivery check-schema` |
| `runtime-hooks.manifest.json` | What infra2 reads: `schema_check` names the schema for `delivery check-schema` and for the infra2 schema gate before a deploy; its rows are the three gates, `scheduled_audit` and `sso`, and `"inherit": "sdk"` adds the default checks of the SDK release that infra2 pins |
| `gate.py` | The gate of a running slot, read once: `/api/health` with `status: healthy`, the service key (`--service`, required), and the release (`version` and the installed `sdk_version`). The default check `health` of infra2 (`delivery poll`), which runs before it, does the waiting. The row `sso` (`delivery surface --expect-status`) reads the login wall of the LLM route and tries again until its deadline |
| `journey.py` | One user journey against a running slot, under one trace id (below); it is in the image |
| `check.py` | The one check of a running slot, in every environment: the journey, then what it left (below); it is in the image |
| `stack_check.py` | The App on its own stack (`compose.yaml`): the integration check of CI |
| `compose.yaml`, `testkit.override.yaml`, `testkit.env` | The App template of [the testkit](../../docs/testkit.md) from the files of this tree, with the settings of the Canary (the override) and `s3-init`, `worker` and `reminders` on top. `testkit.env` is what only the Canary knows of its stand-ins; the image holds it for [a platform](../../docs/testkit.md#a-platform-that-has-only-the-image) |
| `ui.py` | The page at `/` |

For a minimal new FastAPI App template with zero Canary probes or file renames, see [starter/README.md](../../starter/README.md).

## What it covers

Each component that the SDK supports does something that a user of a to-do list would ask for,
and `journey.py` takes each of these steps. A test fails when a stand-in of the testkit has no
step (`COMPONENT_STEPS`).

| Component | What the user does | Steps of the journey |
|---|---|---|
| PostgreSQL | register; add, list, move to another day, complete, delete a task; see only their own | `register`, `create`, `list`, `mine`, `move`, `update`, `delete_todo`, `todo_gone` |
| Redis | sign in and out; change the password; sign out everywhere; be refused after too many wrong passwords; keep the chosen view; read everyone's list from the feed | `login`, `session_start`, `session_view`, `session_end`, `change_password`, `sign_out_everywhere`, `sign_in_limit`, `logout` |
| S3 | upload an avatar, download it through the App, open its signed URL, compare, delete | `avatar_upload`, `avatar_download`, `avatar_link`, `avatar_delete`, `avatar_gone` |
| LLM | ask for the weekly report over the demo | `seed`, `summary` (`--summary`) |
| Prefect | "remind me in ten seconds"; the page shows the message | `remind`, `reminder` |
| Mail | receive the reminder email | `remind`, `reminder` |
| OTLP and OpenPanel | nothing: they watch | `check.py` finds each action of the journey in a product event, a log line and a metric |

The report names days relative to `as_of`, so the same list gives the same prompt on a later
day, and a recorded answer of the model replays (`llm`,
[Record and replay](../../docs/llm.md#record-and-replay)). `stack_check.py` records the report once
through the App and replays it with the model stopped.

Each action of `operations.py` counts `canary.todo.operations{operation,outcome}` and logs
`todo operation <name> outcome=<outcome>`, where the outcome is `ok`, `rejected` (the request was
wrong) or `failed`. Only an action that worked sends a product event, with the `trace_id` of its
request. The reminder is delivered by another process, in the trace of the request that asked.

## Who may do what

Everyone who reaches the App reads the list (`GET /api/todos`, newest first, with the name and
avatar of each author, never the email). Writing needs a signed-in user: add, change, delete,
remind, the weekly report (over their own todos) and the avatar. Only the author changes a todo;
another user gets 403. A title is one line of at most 200 characters, since everyone reads it, and
one account holds at most 200 todos (409 after that): the list is read in full. A
todo from before the accounts has no author and stays as it is. The
accounts are those of [`infra2_sdk.auth`](../../docs/auth.md): email and password, no mail, and
limits on sign-in and sign-up. Behind a proxy, name the caller for those limits
([Limits on attempts](../../docs/auth.md#limits-on-attempts)). The login wall of the
platform (`GET /api/auth/me`) is separate and unchanged. The row `sso` of the runtime hooks reads
that wall on `POST /api/users/register` too: the App's own 401 would hide a missing wall on the
other routes. An App that is meant to be open to the public drops that row's register check.

The weekly report takes 5 requests a minute from one account and 30 from all together. The limit
of 200 todos is per account, so many accounts make a long list: before the App is opened to the
public, consider `registration="first"` or `"closed"`.

The feed: each change bumps a version in Redis, and a read that finds no list of that version
builds it from PostgreSQL (`feed.py`). It lives 15 seconds at most. Without Redis the list comes
from PostgreSQL.

## The journey

One command checks a running slot as a user would, with the standard library only:

```bash
python journey.py <base_url> [--read-only | --summary | --seed] [--no-presigned-fetch]
```

In the image the script is `/app/journey.py`. `--no-presigned-fetch` is for a place that cannot
reach the object store: the signed URL is then not opened. Behind an access gate, set
`JOURNEY_HEADERS` to a JSON object of the headers that the gate wants; they go to the origin of
`<base_url>` only.

It takes the steps of the table above. Each run registers two accounts with random passwords,
`journey-...@example.com`, checks that the second one and a stranger cannot change the first
one's todo, and deletes both at the end, with their todos and files. A real mail provider refuses
`example.com`: `JOURNEY_ADDRESS` gives another form, with `{name}` once before the `@`, such as
`delivered+{name}@resend.dev` (the name is up to 46 characters). `--read-only` sends GETs
only and signs in to nothing. `--summary` adds the demo data and the weekly report; behind a login
wall it fails, as the journey sends no gate login by itself. `--seed` only makes the demo data, for
the account of `JOURNEY_EMAIL` and `JOURNEY_PASSWORD`, which it keeps. It prints one JSON line,
`{"trace_id", "started_at", "finished_at", "ok", "steps": [{"name", "ok", "detail"}]}`, and exits 0
when no step failed.

Google sign-in (`oauth_login`) depends on what the App has. With a stand-in provider it is the
whole round trip. With the real Google it asks the App for an authorize URL only, as a script
cannot sign in on that page. Where a step, or a part of it, cannot be checked, the step carries
`"not_checked": "<why>"` and its detail says `NOT CHECKED`: not configured, or the real Google.

## The check of a slot

```bash
python check.py <base_url> [--read-only | --summary] [--no-presigned-fetch]
```

It runs the journey and then reads back what the run left. In the image it is `/app/check.py`; it
takes the variables of the journey, and these say where to read:

| Variables | What it reads there |
|---|---|
| `TESTKIT_OPENPANEL_URL` | the product events of the run; a real OpenPanel has no API for this |
| `TESTKIT_MAIL_URL` | the reminder mail of the todo of the run |
| `TESTKIT_OTLP_SIGNALS_URL` | spans, log lines and counter points, from the OTLP stand-in |
| `CHECK_SIGNOZ_URL`, `CHECK_SIGNOZ_API_KEY`, `CHECK_SERVICE_NAME`, `CHECK_SIGNOZ_HEADERS` | the same three from a SigNoz-compatible query API; the service name is that of the App, and the reminders are `<name>-reminder`; the headers are optional, a JSON object |

It prints one line for each thing that it checks: `PASS`, `FAIL`, `CANNOT TELL` (a read that could
not be taken) or `NOT CHECKED` (with the reason). Exit 0 pass, 1 fail, 3 cannot tell.
`python -m infra2_sdk.testkit fragment-env` prints the three `TESTKIT_*_URL` of its stand-ins.

A `--read-only` run takes no action, so it has a span to read and no event, log line, counter point
or mail: those are `NOT CHECKED`. A counter is cumulative: a point of this run says that the action is counted and that the metrics
arrive, not that this run counted it. The log lines and the spans carry the trace of the run.

The reminder needs a Prefect server (`PREFECT_API_URL`) and the process `reminders.py`. Without
them the steps `remind` and `reminder` fail: a component that was not checked is not a pass.

To check the monitoring, search for `trace_id`: each request carries it in a sampled W3C
`traceparent`, and the App continues that trace in its server spans (FastAPI reads the header).
`/health` and `/api/health` make no span.

The avatar routes: `PUT /api/users/me/avatar` takes a raw PNG, JPEG or WebP body of at most
256 KiB (the page scales a photo to 128 pixels first). The object is
`<S3_KEY_PREFIX>avatars/<user>/<random>.<suffix>`, and a new one replaces it.
The old object is removed after the database write; if the store does not answer then, it stays.
`GET /api/users/{user_id}/avatar` returns it through the App, so the object store need not be
reachable from the user; `GET /api/users/{user_id}/avatar/link` still issues a signed URL to a
signed-in user, which the journey opens too, so set `S3_PUBLIC_ENDPOINT` when `S3_ENDPOINT` is internal, or run it with
`--no-presigned-fetch` where the store cannot be reached.

## Rules it keeps

- **Going back a release requires a compatible schema.** The image starts with
  `python -m infra2_sdk.delivery start-schema --manifest /app/runtime-hooks.manifest.json`. When
  `alembic_version` holds a revision the image does not know, it runs the `check-schema`
  compatibility checks against `canary_schema:METADATA` and skips the upgrade only if nothing the
  image needs is missing and nothing extra refuses its writes (otherwise it exits non-zero and
  names the offending table, column, or enum). Older images without `start-schema` stop at
  `alembic upgrade head` (`Can't locate revision`) and need a downgrade with the newer image first.
  Below `0004_users` this drops the accounts and the author of each todo; the todos stay.
- **Migrations before the app.** `start-schema` runs `alembic -c alembic.ini upgrade head` with
  `DATABASE_URL` when the revision is empty or known to the image, before the app serves (the start
  command of the image runs it, as in `starter/`).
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
  Without it the app and the worker do not start, and each gate stops. `/api/canary/status` reports it as `service`
  and `/api/health` as `infra_service_id`; `service` of the SDK body is the telemetry name
  (`CANARY_SERVICE_NAME`), which the platform also sets for each instance. The image
  holds no key, so one image runs as each service of its SDK line, for example `todo_v4_16/app`.
  The manifest `service` is `todo/app`. The local stack sets the key to that value.
- **CORS only for a local run.** It is on only when `ENVIRONMENT` is `local_dev` or
  `local_test`; a deployed slot serves its page and API from one origin.
- **SQLAlchemy and Alembic stay out of the wheel.** They are the dependency group `canary` of
  `pyproject.toml`; the app needs only the names of `canary_schema.py` and does not load them.

## Run it

CI runs plain steps (`.github/workflows/ci.yml`); each runs the same from a checkout:

| What | Command, from the repository root |
|---|---|
| The environment manifest | `cd canary/todo && python -m infra2_sdk.config check canary_settings:CanarySettings --json env.manifest.json --source canary/todo` |
| The unit tests | `pytest canary/todo/tests -n 4` |
| The whole App on its stack, then the image alone | `python3 canary/todo/stack_check.py` |
| The images of a release (jobs `app-images`, `app-images-publish`) | the reusable workflows of [docs/app-images.md](../../docs/app-images.md), with `compose.images.yaml`: `journey.py` against the image built in the job; only a manual run publishes it |

Run them with `uv run` (or an active virtual environment), so `python3` is the one with the SDK.

- The environment manifest: the command fails when `env.manifest.json` is not the manifest of
  `CanarySettings`. To update it, run the same command with `export`.
- The unit tests: PostgreSQL is a fake that refuses DDL; the LLM answers are stubbed by an
  in-process HTTP stub.
- The stack: `stack_check.py` sets `INFRA_SERVICE_ID` to the manifest `service` (`todo/app`) and
  starts `compose.yaml` with `docker compose` or `podman compose` (which runs Compose, not
  `podman-compose`):
  the stand-ins of [the testkit](../../docs/testkit.md) (PostgreSQL, Redis, S3, an
  OpenTelemetry Collector, OpenPanel, the model and Prefect), the SDK's check of them
  (`check`), and the App. It runs `check.py`, where nothing may stay unchecked, and it checks the
  migrations (`alembic check`), `delivery check-schema --manifest` (class A, no pending migration), the
  health routes, Todo CRUD, the LLM summary and its SSE stream, the worker, and what the
  stand-ins received: OTLP signals by service name, OpenPanel events and model calls.
  Then it polls the health route for the release of the stack and runs the row `preview_gate` of
  the hooks manifest. Last, on a second stack, it takes the stand-ins and their variables from the
  image (`testkit fragment`, `fragment-env`), adds PostgreSQL, Redis, S3 and Prefect, and runs
  `check.py` in the App container. A host port that another stack holds moves with
  `TESTKIT_<NAME>_PORT`. It needs a container runtime.
- Image: `Dockerfile` installs the built wheel from `dist/` (`uv build --wheel`), as an App
  installs the SDK, and the `canary` group from `uv.lock`. `.dockerignore` keeps `src/` out of
  the build context. `scripts/check_canary_image_sdk.sh` fails when the image runs another SDK
  version or an SDK that is not from a wheel. A release builds no image: it gives its tag to
  the image that CI built with the wheel that the release publishes, one time: a second run of
  the tag keeps the image that the registry holds.

- **Image and standalone runs.** `compose.yaml` defaults to `CANARY_TODO_IMAGE=infra2-canary-todo:local`
  (`CANARY_PULL_POLICY=missing`), `TESTKIT_IMAGE=infra2-testkit:local` (the SDK image of the
  template, built by `testkit.Dockerfile`), `S3_BUCKET=canary-todo`, `ENVIRONMENT=staging`, and
  `SERVICE_VERSION=local-standalone`. Pass the two published images of a release to run the same
  compose file without building:

  ```bash
  CANARY_TODO_IMAGE=ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z \
    TESTKIT_IMAGE=ghcr.io/wangzitian0/infra2-testkit:vX.Y.Z \
    SERVICE_VERSION=vX.Y.Z INFRA_SERVICE_ID=canary/app \
    docker compose -f canary/todo/compose.yaml up -d
  ```

- **SSO headers.** `/api/auth/me` and `/` recognize both Authentik forward-auth
  (`X-authentik-*`) and Cloudflare Access (`Cf-Access-Authenticated-User-Email`,
  `Cf-Access-Client-Id`, `Cf-Access-Jwt-Assertion`).

## Not covered here

- A real LLM: only infra2 Staging calls one.
