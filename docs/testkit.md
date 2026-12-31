# `infra2_sdk.testkit`

An App tests against stand-ins for the services that it talks to, and does not write its own.
They catch basic mistakes in what a client sends: a wrong path, bucket, key, payload or
credential. On Linux (CI, a developer's machine, an agent host), use Docker with Compose, as CI does.
Podman is a fallback on macOS only, when Docker cannot be used. They need no extra of the SDK.

## The whole environment of a new App

The `compose.yaml` of a new App is three lines, with the tag of a release:

```yaml
include:
  - path: oci://ghcr.io/wangzitian0/infra2-testkit-app:vX.Y.Z
    project_directory: .
```

```bash
docker compose up --build --wait
```

It builds `.`, so the folder holds the App and its `Dockerfile`; then it starts the four
default stand-ins (`postgres`, `redis`, `s3`, `otlp`), runs one check of each running stand-in,
and starts the App. `openpanel`, `llm`, `prefect`, `mail` and `oauth` are on demand by Compose profile: set
`COMPOSE_PROFILES=openpanel,llm,prefect,mail,oauth` (or the subset you need) in `.env` next to
`compose.yaml` or in your shell. With `.devcontainer/` (`"runServices": ["dev"]`, optional services
marked `required: false`), set `COMPOSE_PROFILES` in `.env` **before** the first `devcontainer up`;
if `dev` is already running, start the optional stand-ins explicitly with
`docker compose -f compose.yaml -f .devcontainer/compose.yaml --profile openpanel --profile llm --profile prefect --profile mail --profile oauth up -d --wait openpanel llm prefect mail oauth`.
No Python or SDK is needed on the machine. It is tested on Linux in CI with Docker Compose 2.38 and 5.8.

- **The App** listens on port 8000 and answers `GET /health` with 200 and a JSON object whose
  `status` is `"healthy"` (as `service.init_service` does when every check passes; `init_service`
  has no optional check, so any failing check leaves `status` at `"degraded"` and keeps the App
  from becoming healthy). It is on `http://127.0.0.1:8000` (`TESTKIT_APP_PORT` moves it). It gets
  the settings of the table below under the service names, `S3_BUCKET=testkit`,
  `LLM_PROVIDER=openai-compatible`, `LLM_LARGE_MODEL` and `LLM_SMALL_MODEL` of `testkit`, and
  `ENVIRONMENT=local_test`. Its health check runs `python` in its image; an image without it sets
  its own.
- **The check** is a container of the SDK's image. On each stand-in it writes and reads, and
  deletes where there is something to delete. `docker compose logs check` has one line for each,
  with what it did and how long it took, and names each broken one. `up` fails when one is
  broken, and the App does not start. What the check sends is not in `/received` or `/signals`
  (it is in `/checks` of each receiver). An optional stand-in (`openpanel`, `llm`, `prefect`, `mail`, `oauth`)
  started by service name on the command line (without `COMPOSE_PROFILES`) and later stopped reads
  `skip <name>: not started`, so the check passes; a stand-in enabled in `COMPOSE_PROFILES` fails
  the check when stopped.
- **Settings of the App** go into `compose.override.yaml` next to `compose.yaml`:

  ```yaml
  services:
    app:
      environment:
        S3_BUCKET: uploads
  ```

`docker compose down --volumes` removes all of it with its data.

**Not here:** recorded model answers (`llm.LlmStandIn`), platform deploy compose files (the
starter ships a plain-server `starter/compose.prod.yaml` outside the testkit), and the App
itself or its workers, which are images of the App.

[starter/](../starter/README.md) is such an App. [canary/todo](../canary/todo/compose.yaml)
includes the two files of the template from this repository, and adds its own services.

## Commands

```bash
python -m infra2_sdk.testkit up postgres redis s3 otlp openpanel llm   # start, wait until healthy
python -m infra2_sdk.testkit down                                       # remove them and their data
python -m infra2_sdk.testkit compose-file                               # path of the compose file
```

`up` starts only the named stand-ins. The Compose project is named after the current
directory (`infra2-testkit-<directory>-<hash of the path>`), so run `down` from the directory of
`up`: a `down` elsewhere does not touch these stand-ins. Each `up` makes the named containers
new, so `/signals` and `/received` start empty; PostgreSQL, Redis and S3 keep their data until
`down`. For Python tests, the module exports `standin_env` and `test_database` and ships
auto-loaded pytest fixtures (below).

## The image of the receivers

The receivers (`otlp-signals`, `openpanel`, `llm`, `mail`, `oauth`) run in the image of the testkit,
`ghcr.io/wangzitian0/infra2-testkit:vX.Y.Z` with the version of the SDK, which the release
publishes. It is the image that the App template uses, so each App runs the same receivers.
The first `up` of a receiver, also through the compose file of an App, pulls it from ghcr.io;
it needs no login. `TESTKIT_IMAGE` names another image, for both the compose file and the App
template: a copy in a mirror of ghcr.io, or an image that `docker load` put on the machine. It
does not move the App template itself: Compose fetches that `include` from ghcr.io at each
command, so a machine with no network uses the compose file, not the template.

No stand-in definition in `testkit.yaml` mounts a file of the host, so the Docker daemon need not
see the files of the client, as with a development container that uses the daemon of its host.
When `TESTKIT_LLM_RECORDINGS` is set for `python -m infra2_sdk.testkit up llm`, the CLI adds a
temporary Compose override that bind-mounts that directory read-only at `/recordings` (see below).

## The stand-ins

Each address is on `127.0.0.1` after `up`, and under the service name inside a compose project.
Each password is public: use them for tests only.

| Name | What runs | Settings for the App |
|---|---|---|
| `postgres` | PostgreSQL 16 | `DATABASE_URL=postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit` |
| `redis` | Redis 7 | `REDIS_URL=redis://:testkit-redis@127.0.0.1:26379/0` |
| `s3` | [Versity S3 Gateway](https://github.com/versity/versitygw) on a directory | `S3_ENDPOINT=http://127.0.0.1:29000`, `S3_ACCESS_KEY=testkit-s3`, `S3_SECRET_KEY=testkit-s3-secret`; make the bucket with `S3.ensure_bucket()`; a bucket cannot be named `health` |
| `otlp` | OpenTelemetry Collector that writes to a file, and a reader of that file | `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:24318` (gRPC: 24317) |
| `openpanel` | a receiver of `/track` | `OPENPANEL_API_URL=http://127.0.0.1:24400`, `OPENPANEL_CLIENT_ID=testkit-client` |
| `llm` | `chat/completions` stand-in backed by `llm.LlmStandIn` (fixed answer, recordings, or scripted replies) | `LLM_BASE_URL=http://127.0.0.1:28081/v1`, `LLM_API_KEY=testkit-llm-key` |
| `prefect` | Prefect server on SQLite | `PREFECT_API_URL=http://127.0.0.1:24200/api`; the worker is the image of the App |
| `mail` | SMTP sink and `json://` webhook receiver | `NOTIFY_URLS` with `mailto://127.0.0.1:21025?from=...` and `json://127.0.0.1:28025/received` |
| `oauth` | Google and GitHub OAuth2 stand-in (`authorize`, `token`, profile/emails, `/control/identity`) | `oauth_provider_urls={"google": "http://127.0.0.1:28085/google", "github": "http://127.0.0.1:28085/github"}` |

Under a service name inside the Compose network, each stand-in uses its container port:
`postgres:5432`, `redis:6379`, `s3:9000`, `otlp:4318` (gRPC: `4317`), `otlp-signals:4319`,
`openpanel:4400`, `llm:8081`, `prefect:4200`, `mail:1025` (SMTP) / `mail:8025` (HTTP), and
`oauth:8085`. On the host
it is not, so a PostgreSQL or a Redis of the machine does not stop a stand-in. A port moves with
`TESTKIT_<NAME>_PORT`, for example `TESTKIT_POSTGRES_PORT=55432`, as two directories that run
stand-ins at one time need; the others are `REDIS`, `S3`, `OTLP`, `OTLP_GRPC`,
`OTLP_SIGNALS`, `OPENPANEL`, `LLM`, `PREFECT`, `MAIL`, `MAIL_SMTP` and `OAUTH`. `TESTKIT_PREFECT_IMAGE` gives another Prefect
image, so that the server matches the client of the App.

## A platform that has only the image

A platform that deploys the image of an App, with no checkout and no knowledge of the App, asks the
image for the stand-ins. The PostgreSQL, Redis, S3 and Prefect of a platform are often its own, so it
names only the others:

```bash
docker run --rm IMAGE python -m infra2_sdk.testkit fragment --network NET otlp openpanel llm mail oauth > standins.yaml
docker run --rm IMAGE python -m infra2_sdk.testkit fragment-env otlp openpanel llm mail oauth > app.env
docker network create NET   # the network that the App is on
docker compose -p PROJECT -f standins.yaml up --detach --wait
```

- **`fragment`** prints a compose file of the named stand-ins as `testkit.yaml` defines them, on the
  existing network `NET`, with no port of the host. `otlp` brings `otlp-signals`. `TESTKIT_IMAGE`
  names the image of the receivers, as for `up`.
- **`fragment-env`** prints `export NAME='value'` lines for the file that the App reads its
  variables from: the settings of the App template that point at the named stand-ins, under their
  service names, and `TESTKIT_OTLP_SIGNALS_URL`, `TESTKIT_MAIL_URL`, `TESTKIT_OAUTH_URL` and
  `TESTKIT_OPENPANEL_URL`, where a check reads what was received. The platform's own variables
  (`ENVIRONMENT`, `APP_PUBLIC_URL`, `AUTH_TOKEN_SECRET`, the service key) are not among them.
- **What only the App knows** is one env file that it ships in its image as `/app/testkit.env`
  (`--env-file` reads another file): the `TESTKIT_*` values that the stand-ins take (the answer of
  the model, the keys), `TESTKIT_NOTIFY_TAGS` (the channel tags of the App; each gets a channel to
  the mail stand-in), and variables of the App's own, for example the endpoint of its OAuth
  provider. A variable that names a stand-in that was not named stays out. A compose file of the
  App can read the same file (`env_file` of an `include`), as
  [canary/todo](../canary/todo/compose.yaml) does.

## Read what was received

| Request | Answer |
|---|---|
| `GET http://127.0.0.1:24319/signals` | `{"<service.name>": ["logs", "metrics", "traces"]}`: the signal types that the collector wrote for each service |
| `GET http://127.0.0.1:24319/records` | the OTLP batches as the collector wrote them, one JSON object on each line: what a check of single spans, log lines or metric points reads |
| `GET http://127.0.0.1:24400/received` | `{"accepted": [{"path", "body"}], "refused": [{"path", "why"}]}` of OpenPanel |
| `GET http://127.0.0.1:28081/received` | the same for the model |
| `GET http://127.0.0.1:28025/received` | `{"accepted": [...], "messages": [...], "refused": [...]}` of the `mail` stand-in (`accepted`: `json://` posts; `messages`: SMTP emails) |
| `GET http://127.0.0.1:28085/received` | `{"accepted": [...], "refused": [...]}` of the `oauth` stand-in (`POST /control/identity` updates the returned user; `POST /control/reset` resets state) |

A check asserts on `accepted`, and that `refused` is empty: a client often hides the error.
OpenPanel refuses a path other than `/track` (404), a wrong or missing `openpanel-client-id`
(401), and a body with no `type` and `payload` or a `track` event with no name (400). The model
refuses another path (404), a wrong or missing bearer key (401), and a body with no `model` or no
`messages` with a `role` (400). `TESTKIT_OPENPANEL_CLIENT_ID` and `TESTKIT_LLM_API_KEY` set the
values that they take.

The receivers keep what they received as long as their containers run. When an App starts them
through its own compose file, it removes them before a run (`docker compose down --volumes`) or
makes them new (`up --force-recreate`): a check must not pass on an earlier run's receipts.

`TESTKIT_LLM_ANSWER` is the text of each model answer, `ok` when it is not set. For a request
with a tool, the text is the arguments of a call of the first tool, so an App with a structured
output sets it to the JSON of that output. Set `TESTKIT_LLM_RECORDINGS` (or pass `--recordings`
to `serve llm`) to serve recorded answers instead; a request with no matching recording returns
HTTP 400 and never falls back to `TESTKIT_LLM_ANSWER`. `python -m infra2_sdk.testkit up llm`
bind-mounts `TESTKIT_LLM_RECORDINGS` read-only into the container at `/recordings` through a
temporary Compose override (removed after `compose up` exits), keeping the published
`testkit.yaml` artifact free of host bind mounts, and fails with exit code 2 without invoking
Compose if the directory does not exist. `serve llm` also fails with exit code 2 when
`TESTKIT_LLM_RECORDINGS` does not point to an existing directory. The image runs as user 65532,
so it must be able to read the files. `sandbox up` mounts the directory the same way, also with
`-f` files that hand `llm` the variable as it is. For scripted prompt replies, hold/release gates, and
request/image inspection over HTTP, see the `/control/*` and `/requests` endpoints in
[`docs/llm.md`](llm.md).

## In the compose file of an App

```yaml
include:
  - ${TESTKIT_COMPOSE:?set it to the output of python -m infra2_sdk.testkit compose-file}
services:
  web:
    build: .
    environment:
      DATABASE_URL: postgresql://testkit:testkit-postgres@postgres:5432/testkit
      OTEL_EXPORTER_OTLP_ENDPOINT: http://otlp:4318
    depends_on:
      postgres: {condition: service_healthy}
      otlp-signals: {condition: service_healthy}
```

```bash
export TESTKIT_COMPOSE="$(python -m infra2_sdk.testkit compose-file)"
docker compose up --wait web
```

`docker compose up web` starts `web` and what it depends on. A plain `docker compose up` starts
the four default stand-ins (`postgres`, `redis`, `s3`, `otlp` with `otlp-signals`); `openpanel`,
`llm`, `prefect`, `mail` and `oauth` each have a Compose profile of their own name (`COMPOSE_PROFILES=openpanel,llm,prefect,mail,oauth`,
as `canary/todo/.env` sets).
For the collector, depend on `otlp-signals`: the collector image
has no shell, so that service carries its health. Values such as `TESTKIT_LLM_ANSWER` come from
the shell, or from the `env_file` of the `include`
([canary/todo/compose.yaml](../canary/todo/compose.yaml) does this).

## macOS fallback: Podman

On Linux (CI, a developer's machine, an agent host), use Docker with Compose; no second Linux
path is kept or tested in CI.

On macOS, when Docker cannot be used, install Podman and `docker-compose` so `podman compose`
invokes `docker-compose` as its external Compose provider (not `podman-compose`, which ignores
`env_file` on an `include` and does not support the `oci://` three-line App template):

```bash
brew install podman docker-compose
podman machine init
podman machine start
PODMAN_COMPOSE_PROVIDER=docker-compose podman compose version
```

`podman compose` prefers `docker-compose` on `PATH` (or `~/.docker/cli-plugins/docker-compose`)
automatically unless the `[engine]` table of `containers.conf` sets `compose_providers`.

All remote Docker Hub images in `testkit.yaml` are qualified with `docker.io/` and `python -c`
health checks contain no spaces.

No run on macOS was made: CI runs on Linux with Docker.

## Pytest fixtures and isolated databases

Installing `infra2-sdk` registers the `pytest11` plugin `infra2_testkit`, which provides four
fixtures so Apps do not copy `CREATE DATABASE ... TEMPLATE` / `DROP DATABASE ... WITH (FORCE)`
code:

- `testkit_env` (session): calls `standin_env()` — defaults for the host-exposed stand-ins,
  overridden by `os.environ`.
- `testkit_migration_command` (session): defaults to
  `(sys.executable, "-m", "alembic", "upgrade", "head")`. Override in `conftest.py` with another
  command sequence or a callable `migrate(database_url)`.
- `migrated_database` (session): creates a template database once per pytest process via
  `test_database(...)`, runs `testkit_migration_command`, terminates lingering sessions so the
  template is idle for cloning, and drops it `WITH (FORCE)` at teardown.
- `database` (function): clones an empty migrated database per test from `migrated_database`
  (`CREATE DATABASE ... TEMPLATE ...`) and drops it `WITH (FORCE)` at teardown.

`test_database` refuses any `DATABASE_URL` that is not a testkit stand-in unless
`TESTKIT_ALLOW_EXTERNAL_DB=1` is set (the error names the variable and never prints the
password). It creates the database outside the teardown `try` block, so a duplicate name never
drops an existing database.

The `migrated_database` and `database` fixtures (and `test_database`) require the `postgres`
extra (`infra2-sdk[postgres]`, which provides `psycopg`); without it, tests fail with
`ModuleNotFoundError`.

In a sandbox with no container runtime, unit tests (including the `standin_env` and
non-stand-in refusal tests) run without Docker; tests using `migrated_database` / `database`
need the PostgreSQL stand-in (`python -m infra2_sdk.testkit up postgres`).

## Development container (`infra2-devenv`)

`devenv.Dockerfile` builds the shared multi-arch (`linux/amd64`, `linux/arm64`) development
container image published as `ghcr.io/wangzitian0/infra2-devenv:vX.Y.Z` on every release. It
contains Python 3.12, `uv`, Node 22 with `npm`/`npx`, `bun`/`bunx`, `ruff`, `actionlint`,
`gitleaks`, and Docker CLI with Compose — and no platform credentials or editor settings. It is
not a base image for deployment.

Apps join the devcontainer as one more Compose service beside the stand-ins (no Docker inside
Docker). `infra2-devenv` presets the default local stand-in environment variables (`x-settings`
from `src/infra2_sdk/data/testkit_app.yaml` plus `NO_PROXY="*"`, with literal defaults where
`testkit_app.yaml` uses `${...}` including `S3_PUBLIC_ENDPOINT=http://127.0.0.1:29000` for
host-mapped access, and `canary/todo/.devcontainer/compose.yaml` overriding `app` to
`http://s3:9000` for in-network journeys; multi-line `NOTIFY_URLS` stays in
Compose because Dockerfile `ENV` has no literal newlines), so `.devcontainer/compose.yaml` only
lists overrides:

- [`starter/.devcontainer/`](../starter/.devcontainer/devcontainer.json): overlays
  `starter/compose.yaml` (`oci://ghcr.io/wangzitian0/infra2-testkit-app:vX.Y.Z`). Run
  `devcontainer up --workspace-folder starter` (syncs dependencies and runs `alembic upgrade head`)
  and `devcontainer exec --workspace-folder starter uv run pytest`. Override the dev image with
  `TESTKIT_DEVENV_IMAGE`.
- [`canary/todo/.devcontainer/`](../canary/todo/.devcontainer/devcontainer.json): overlays
  `canary/todo/compose.yaml`, shares `app`'s network namespace so `http://127.0.0.1:8000` reaches
  `app`, sets `S3_PUBLIC_ENDPOINT=http://s3:9000` on `app` so `journey.py` opens presigned URLs
  from inside the container, and only overrides Canary-specific values on `dev`. No platform
  variable is required.

In a sandbox with no container runtime, only tests that need no stand-in run:

- SDK unit and guard suites: `tests/test_architecture_guards.py`, `tests/test_readme_examples.py`,
  `tests/test_release_workflow.py`, and the non-DB tests in `tests/test_testkit.py` (including
  `standin_env` and non-stand-in URL refusal tests).
- `starter/tests/test_app.py` (uses a mocked `Postgres` and `TestClient`).
- Tests that require a container runtime: `tests/test_testkit_fixtures.py`, Postgres/Redis-backed
  cases in `tests/test_auth.py`, `canary/todo/check.py` (component matrix in
  `canary/todo/components.py`), `canary/todo/stack_check.py`,
  `scripts/starter_copy_check.sh`, and `devcontainer up` / `devcontainer exec`.

## Ephemeral sandboxes

Run the whole App (or specific stand-ins) in an isolated Compose project on a laptop, a second
machine, or a GitHub runner (`.github/workflows/sandbox.yml`), with collision-free ports and
automatic expiry:

```bash
python -m infra2_sdk.testkit sandbox up --ref <commit> --ttl 2h --json
python -m infra2_sdk.testkit sandbox check
python -m infra2_sdk.testkit sandbox env
python -m infra2_sdk.testkit sandbox list --json
python -m infra2_sdk.testkit sandbox down
```

- When run with no `-f` and no stand-in names in a directory containing `compose.yaml`,
  `sandbox up` starts the whole App stack with `--build` and reads `COMPOSE_PROFILES` from `.env`.
  Pass stand-in names (`postgres redis`) or run outside an App folder for stand-ins only.
- Pass `--ref <commit>` (and optional `--prepare <cmd>`) to archive and build an exact git commit;
  containers are labeled with `com.infra2_sdk.sandbox.commit` and `sandbox env` prints
  `SANDBOX_COMMIT=<sha>`.
- `sandbox up` injects `APP_PUBLIC_URL` and `OAUTH_PUBLIC_ENDPOINT` into the App container. When
  `--public-host` is not loopback, it also starts a digest-pinned Caddy TLS proxy (`tls internal`,
  forwarding `Host` and `X-Forwarded-Proto: https`) so `Secure` session cookies work from a remote
  browser, and adds `https://<host>:*` to `TESTKIT_CORS_ORIGINS`.
- `sandbox check` runs `/app/check.py` inside the `app` container with `TESTKIT_*_URL` reader
  variables (forwarding loopback stand-in ports inside the exec session when `--public-host` is
  loopback). When `/app/check.py` is absent, it probes `/health` and `/api/health`.
- Each sandbox runs as its own Compose project (`infra2-sandbox-<id>`), allocates collision-free
  host ports, sets `ENVIRONMENT=sandbox`, and stamps containers, networks, and volumes with
  `com.infra2_sdk.sandbox.{id,created_at,expires_at,public_host}` labels (default TTL `2h`).
- `sandbox up` also starts a detached digest-pinned Docker CLI reaper container
  (`restart: unless-stopped`) that waits until `expires_at` and automatically removes the project's
  containers, networks, volumes, and then itself—surviving Docker daemon restarts and requiring no
  manual cleanup.
- Pass `--bind-host` (or `TESTKIT_BIND_HOST`, default `127.0.0.1`), `--public-host` (or
  `TESTKIT_PUBLIC_HOST`), and `--cors-origin` (or `TESTKIT_CORS_ORIGINS`) when a remote browser
  reaches a sandbox through a private network or reverse proxy. Bare `*` origins are ignored; exact
  origins and `<scheme>://<host>:*` port wildcards are accepted.

## In CI

```yaml
- run: python -m infra2_sdk.testkit up postgres s3
- run: pytest
  env:
    DATABASE_URL: postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit
```
