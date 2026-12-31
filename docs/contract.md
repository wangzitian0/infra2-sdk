# Platform Contract

This page is the single source of truth for what any deployment platform provides to an App built
on `infra2_sdk` and what the platform may read from it. Every interaction uses plain environment
variables, HTTP endpoints, container commands, and JSON files.

## Environment manifest

Each App exports an `env.manifest.json` (`contract_version: 3`) with:

```bash
python -m infra2_sdk.config export <module>:<Settings> --json env.manifest.json
```

Each variable entry declares:

- `env`: environment variable name (`shared_env.yaml` uses `name`).
- `field`: Python model field name.
- `group`: logical variable group.
- `sensitive`: whether the value must be stored as a secret and redacted from logs/errors.
- `required_in`: list of `ENVIRONMENT` tiers where the variable must be set and non-empty.
- `empty_ok`: whether an explicitly empty string is permitted where optional.
- `source`: who provides the value (`platform`, `generated`, `service`, or `external`). Required
  for every field that is `sensitive`, has `required_in`, or has no default (strict
  `validate_offline()` enforcement activates in `v4.19.11` once `starter/` pins `v4.19.10`). Plain
  code defaults set by no deployment omit `source`.
  - `platform`: derived from deployment topology (endpoints, environment tier, service identity).
  - `generated`: created once per environment and persisted (database/cache URLs, signing secrets).
  - `service`: created through a shared service API (analytics client IDs, object store keys).
  - `external`: supplied once by a person (model API keys, mail credentials, OAuth client pairs).

Passing `--include-shared-env <GROUP>...` to `config export` / `config check` includes both
non-sensitive and sensitive entries from `shared_env.yaml` (sensitive entries with `empty_ok: true`
and their declared `source`).

Before starting the App process, the platform (or container entrypoint) verifies required variables:

```bash
python -m infra2_sdk.config assert env.manifest.json --deployed
```

## Runtime identity and `ENVIRONMENT` tiers

The SDK reads these `runtime_identity` variables (defined in
`src/infra2_sdk/data/shared_env.yaml`):

| Variable | Sensitive | Meaning |
|---|---|---|
| `PORT` | `false` | TCP port the HTTP server listens on (default `8000`). |
| `ENVIRONMENT` | `false` | Canonical environment tier (see below). |
| `SERVICE_VERSION` | `false` | Human-readable release version or tag (`vX.Y.Z`). |
| `GIT_COMMIT_SHA` | `false` | Full Git commit SHA built into the image. |
| `IMAGE_DIGEST` | `false` | Content-addressed OCI image digest (`sha256:...`). |
| `CONFIGURATION_SHA256` | `false` | SHA-256 hash of the rendered configuration injected at deploy time. |
| `RELEASE_ID` | `false` | Unique identifier of the deployed release. |
| `INFRA_SERVICE_ID` | `false` | Stable identifier of the running service instance. |
| `GITHUB_ACTIONS` | `false` | Set to `true` inside GitHub Actions runs to map `ci`/`test` to `github_ci`. |
| `FORWARDED_ALLOW_IPS` | `false` | Comma-separated proxy IPs, CIDRs, hostnames, or `*` trusted to supply `X-Forwarded-For` and `X-Forwarded-Proto` (default `127.0.0.1,::1` when unset; `""` trusts no proxy). |

Canonical `ENVIRONMENT` values accepted by `resolve_tier`:

- Local / CI: `local_dev`, `local_test`, `sandbox`, `github_ci`
- Deployed: `preview`, `staging`, `production`

A platform maps its own slot names to `preview` before passing `ENVIRONMENT` to the App; the SDK
rejects `commit-<sha>`, `tag-v*`, `canary`, `preview/*`, and `pr-*`, and temporarily accepts
`branch-<slug>` / `branch_<slug>` as `preview` (normalized to `"preview"` by `environment_name`)
until platforms stop sending branch slot names.

Browser-only OpenTelemetry variables live in the separate `browser_telemetry` group
(`NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`, `NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT`,
`NEXT_PUBLIC_GIT_SHA`) so backend services exporting `--include-shared-env telemetry` never pull
`NEXT_PUBLIC_*` keys.

## Container start and schema gate

Apps start with `start-schema` before `exec`-ing the HTTP server:

```bash
python -m infra2_sdk.delivery start-schema --metadata <module>:METADATA --alembic-config alembic.ini
```

Before deploying a new image, a platform runs `check-schema` against the target database to classify
rollback compatibility (`A` safe, `C` incompatible):

```bash
python -m infra2_sdk.delivery check-schema --metadata <module>:METADATA --alembic-config alembic.ini --json
```

See [docs/delivery.md](delivery.md) for the exact compatibility rules checked by `start-schema`
and `check-schema`.

## Health endpoints and verdict contract

`init_service` mounts `GET /health` and `GET /api/health`. Both return HTTP `200` when the process
is serving, and report dependency state in the JSON body:

- `status`: `"healthy"` or `"degraded"`.
- `service`, `version`, `git_sha`, `image_digest` (when configured): deployment identity fields.
- `checks`: map of check name to `{ok, detail, duration_ms, critical}`.
- `reasons`: list of sanitized failure reasons when degraded.
- `verdicts`: list of generic non-probe verdicts `{name, ok, critical}` (extra fields allowed).
  Any entry with `critical: true` and `ok: false` or `ok: null` marks `/health` and `/api/health`
  `status` as `"degraded"` (with reason `verdict <name>: failed`), is reported by
  `HealthResponse.critical_failures()`, and causes `delivery poll` to fail. Entries with
  `critical: false` do not degrade status or fail `delivery poll`.

A platform verifies readiness and promotion gates from the JSON body (`status`, `checks`,
`verdicts`), not from HTTP `200` alone.

## Task declarations

Apps may declare operational verification tasks in a `tasks.json` (or `.yaml` / `.yml`) file using
the fixed names `health_probe`, `schema_check`, `app_verify`, `app_benchmark`, and
`readonly_smoke`, validated offline with:

```bash
python -m infra2_sdk.delivery check-tasks tasks.json
```

Each task declares `name`, `command`, `writes`, `needs`, and `timeout_seconds`; read-only tasks
(`health_probe`, `schema_check`, `readonly_smoke`) must set `writes` to `false`. See
[docs/delivery.md](delivery.md#check-tasks) for the validation rules.

## Image tags and background jobs

- Images are published as content-addressed digests (`sha256:...`), immutable release tags
  (`vX.Y.Z`), and short-SHA verification tags (`<sha7>`).
- When a Prefect server backs `infra2_sdk.jobs` scheduled deployments, set:

```yaml
PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE: prefect.server.concurrency.lease_storage.filesystem
```

so concurrency leases survive server restarts under `PREFECT_HOME/concurrency_leases/`.
