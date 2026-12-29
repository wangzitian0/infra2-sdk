# `infra2_sdk.testkit`

An App tests against stand-ins for the services that it talks to, and does not write its own.
They catch basic mistakes in what a client sends: a wrong path, bucket, key, payload or
credential. They need Docker with Compose (or Podman), and no extra of the SDK.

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
and starts the App. `openpanel`, `llm` and `prefect` are on demand by Compose profile: set
`COMPOSE_PROFILES=openpanel,llm,prefect` (or the subset you need) in `.env` next to
`compose.yaml` or in your shell. No Python or SDK is needed on the machine. It is tested with
Docker Compose 2.38 and 5.8, and with Podman 4.9+ running Docker Compose `v5.8.1`.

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
  (it is in `/checks` of each receiver).
- **Settings of the App** go into `compose.override.yaml` next to `compose.yaml`:

  ```yaml
  services:
    app:
      environment:
        S3_BUCKET: uploads
  ```

`docker compose down --volumes` removes all of it with its data.

**Not here:** recorded model answers (`llm.LlmReplayServer`), deploy compose files (infra2), and
the App itself or its workers, which are images of the App.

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
`down`. The module has no Python names to import.

## The image of the receivers

The receivers (`otlp-signals`, `openpanel`, `llm`) run in the image of the testkit,
`ghcr.io/wangzitian0/infra2-testkit:vX.Y.Z` with the version of the SDK, which the release
publishes. It is the image that the App template uses, so each App runs the same receivers.
The first `up` of a receiver, also through the compose file of an App, pulls it from ghcr.io;
it needs no login. `TESTKIT_IMAGE` names another image, for both the compose file and the App
template: a copy in a mirror of ghcr.io, or an image that `docker load` put on the machine. It
does not move the App template itself: Compose fetches that `include` from ghcr.io at each
command, so a machine with no network uses the compose file, not the template.

No stand-in mounts a file of the host, so the Docker daemon need not see the files of the
client, as with a development container that uses the daemon of its host.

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
| `llm` | a receiver of `chat/completions` with one fixed answer | `LLM_BASE_URL=http://127.0.0.1:28081/v1`, `LLM_API_KEY=testkit-llm-key` |
| `prefect` | Prefect server on SQLite | `PREFECT_API_URL=http://127.0.0.1:24200/api`; the worker is the image of the App |

Under a service name the port is the standard one (`postgres:5432`, `otlp:4318`). On the host
it is not, so a PostgreSQL or a Redis of the machine does not stop a stand-in. A port moves with
`TESTKIT_<NAME>_PORT`, for example `TESTKIT_POSTGRES_PORT=55432`, as two directories that run
stand-ins at one time need; the others are `REDIS`, `S3`, `OTLP`, `OTLP_GRPC`,
`OTLP_SIGNALS`, `OPENPANEL`, `LLM` and `PREFECT`. `TESTKIT_PREFECT_IMAGE` gives another Prefect
image, so that the server matches the client of the App.

## Read what was received

| Request | Answer |
|---|---|
| `GET http://127.0.0.1:24319/signals` | `{"<service.name>": ["logs", "metrics", "traces"]}`: the signal types that the collector wrote for each service |
| `GET http://127.0.0.1:24400/received` | `{"accepted": [{"path", "body"}], "refused": [{"path", "why"}]}` of OpenPanel |
| `GET http://127.0.0.1:28081/received` | the same for the model |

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
output sets it to the JSON of that output.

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
`llm` and `prefect` each have a Compose profile of their own name (`COMPOSE_PROFILES=openpanel,llm,prefect`,
as `canary/todo/.env` sets).
For the collector, depend on `otlp-signals`: the collector image
has no shell, so that service carries its health. Values such as `TESTKIT_LLM_ANSWER` come from
the shell, or from the `env_file` of the `include`
([canary/todo/compose.yaml](../canary/todo/compose.yaml) does this).

## Podman

On a host with Podman and no Docker, install **Docker Compose `v5.8.1`** as the external Compose
provider that `podman compose` invokes (this is the version the `podman` CI job tests):

```bash
mkdir -p ~/.docker/cli-plugins
arch="$(uname -m)"
curl -fsSL "https://github.com/docker/compose/releases/download/v5.8.1/docker-compose-linux-${arch}" \
  -o ~/.docker/cli-plugins/docker-compose
# Verify SHA-256 against the v5.8.1 release checksums.txt:
#   x86_64:  cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359
#   aarch64: e169103deb35aa6633a78eca0a2a0658275d573dd689a33c839c71badfa00cce
chmod +x ~/.docker/cli-plugins/docker-compose
systemctl --user enable --now podman.socket
podman compose version
```

On a host without a user `systemd` session (such as an agent sandbox or container), set
`cgroup_manager = "cgroupfs"` in `~/.config/containers/containers.conf`, create the socket
directory, and start the service:

```bash
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-$HOME/.cache/podman-run}"
mkdir -p "$XDG_RUNTIME_DIR/podman"
podman system service --time=0 "unix://$XDG_RUNTIME_DIR/podman/podman.sock" &
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/podman/podman.sock"
export CONTAINER_HOST="$DOCKER_HOST"
```

All remote Docker Hub images in `testkit.yaml` are qualified with `docker.io/` so Podman pulls
them without editing `/etc/containers/registries.conf`.

**The `env_file` and `oci://` `include` features need Docker Compose.** With Podman,
`podman compose` that runs `podman-compose` (1.6.0) ignores `env_file` on an `include` and is not
supported for the three-line App template.

## In CI

```yaml
- run: python -m infra2_sdk.testkit up postgres s3
- run: pytest
  env:
    DATABASE_URL: postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit
```
