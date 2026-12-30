# `infra2_sdk.delivery`

The command line of the checks around a deploy: wait for health, probe the deployed surface, and
check the database schema before the new image serves. It has no public Python name. No extra is
needed; `check-schema` needs the `postgres` extra when connecting to a live database.

**Not here:** the pipeline and its stages (a CI workflow of the App, and infra2), the health route
that `poll` calls (`service`), the configuration check at start (`config`).

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--expected-sha <hex>] [--expected-digest <digest>] [--timeout-seconds 60] [--interval-seconds 2]` | 0 when HTTP 200 with a healthy body (`status: degraded` does not pass) and all requested identity fields match (exact `==` version, hex-only SHA, digest); 1 at timeout |
| `python -m infra2_sdk.delivery surface [--url <url>] [--component name=url] [--expected-sha <hex>] [--expected-version <v>] [--expected-digest <digest>] [--expect-status METHOD:/path=CODE[,CODE2]] [--timeout-seconds 80] [--interval-seconds 5] [--json]` | 0 when all health targets, orthogonal 3-axis identity checks, and `--expect-status` assertions pass (`--url` defaults from `$APP_URL`; when `--url` is omitted, `--expected-version` defaults from `$APP_VERSION_REF` if non-empty and not `"local"` and `--expected-sha` defaults from `$APP_COMMIT_SHA`); 1 otherwise |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--label <name>] [--timeout 15.0] [--target-supports-start-schema \| --no-target-supports-start-schema] [--json]` | 0 ok; 1 blocked; 3 not evaluated |
| `python -m infra2_sdk.delivery start-schema [--database-url <dsn>] [--manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--timeout 15.0] [--json]` | 0 upgraded or skipped compatible unknown revision; 1 blocked (incompatible); 3 not evaluated (or Alembic exit code on upgrade failure) |
| `python -m infra2_sdk.delivery check-tasks <file>` | 0 when the JSON/YAML task declarations are valid; 1 on duplicate keys, unknown names, bad fields, invalid `writes`, or non-positive `timeout_seconds` |

## `check-schema`

Compares SQLAlchemy `--metadata` and `--alembic-config` heads with the live PostgreSQL catalogs
(`pg_class`, `pg_attribute`, `pg_enum`).

- `--manifest <file>` (also `--hooks-manifest`) takes the defaults of the options from the
  `schema_check` object of a JSON file: `metadata`, `imports`, `alembic_config`, `ignore_tables`,
  `image_repository` (not read by the check). An unknown key in that object is an error. The rest
  of the file is not read, so it may be the `runtime-hooks.manifest.json` that infra2 reads. A file
  with no `schema_check` exits 3 unless an option names the target. `start-schema` reads it the same
  way.
- Since 4.18.0 there is no `--sql-migrations-dir` and no scan of `.sql` text (argparse refuses the
  option, exit 2). The field `schema_check.sql_migrations_dir` of a `--manifest` file is still
  accepted, and `check-schema` does not read it (`#409`).
- The catalog snapshot flags (`--write-snapshot` and `--against`) were removed (`#515`).
- `--target-supports-start-schema` defaults to `false` (fail-closed): when a migration is pending
  and the deployed release lacks `start-schema`, `check-schema` returns exit `0` with
  `ROLLBACK_CLASS: C` so automatic Class `A` rollback is refused (safe additive deploys still
  proceed). Pass `--target-supports-start-schema` only when the older release runs `start-schema`.

## `start-schema`

Container startup migration step that replaces bare `alembic -c <ini> upgrade head` so an image can
survive rollback or manual pinning against a database that already ran a newer additive migration:

- If `alembic_version` does not exist, is empty, or holds only revisions present in the image's
  Alembic script directory, it runs `python -m alembic -c <ini> upgrade head` with `DATABASE_URL`.
- If `alembic_version` holds any revision unknown to the image, it does not blindly skip: it runs
  the compatibility checks of `check-schema` as if no migration were pending against `--metadata`,
  delegating structural comparison to `alembic.autogenerate.compare_metadata` on a read-only
  connection plus targeted PostgreSQL catalog checks for what `compare_metadata` does not cover:
  - missing tables, missing columns, missing enum types/labels, and extra enum types/labels;
  - extra `NOT NULL` columns without default/identity/generated (extra nullable or server-defaulted
    columns and extra tables without blocking foreign keys are allowed);
  - incompatible column type changes and narrowed string or numeric lengths (via
    `compare_metadata` with `compare_type=True`; widened `varchar(N)` -> `varchar(M)` / `text`,
    `char(N)` -> `char(M)`, `numeric(p,s)` -> wider precision/scale, and temporal precision
    widening are allowed);
  - nullable columns changed to `NOT NULL` without a default, identity, or generated expression;
  - dropped server defaults (including serial integer primary key, identity, and generated
    expression defaults) on `NOT NULL` columns;
  - extra `UNIQUE` constraints and standalone unique indexes (including partial/expression unique
    indexes and `UNIQUE NULLS NOT DISTINCT`; non-unique indexes and primary keys are ignored;
    matching compares columns and normalized expressions rather than auto-generated names);
  - extra `CHECK` constraints (PostgreSQL auto-generated `<table>_<col>_not_null` checks on already
    non-nullable columns are ignored; unmatched declared `CHECK` expressions are deparsed via
    PostgreSQL itself in a rolled-back `pg_temp` savepoint when permitted — read-only or restricted
    roles gracefully skip that step);
  - new `FOREIGN KEY` constraints on model tables (via `compare_metadata`), and `NO ACTION` /
    `RESTRICT` foreign keys from extra (non-model) tables referencing model tables (`ON DELETE
    CASCADE` and `ON DELETE SET NULL` foreign keys from additive child tables such as `api_keys`
    are allowed).
  - All checks pass: logs the unknown compatible revision(s), skips the upgrade, and exits `0`.
  - Any check fails: exits `1` without upgrading and names the offending table, column,
    constraint, index, or enum.
  - Missing `--metadata`, missing `--alembic-config`, missing `DATABASE_URL`, or connection/import
    errors fail closed with exit `3`.
- Not seen by `start-schema`: triggers (including a trigger that raises), exclusion constraints,
  row-level security policies, function/procedure bodies, semantic drift in complex expression or
  partial index predicates that differ syntactically from SQLAlchemy metadata, and runtime
  behavior on existing rows.

- Component targets (`--component name=https://.../version.json`) ending in `.json` are probed directly
  and accept pure version manifests containing expected identity fields (`version`, `git_sha`, `image_digest`)
  when no unhealthy indicator is present.

## `check-tasks`

Validates an App task declaration file (`.json`, `.yaml`, or `.yml`) offline without executing any
command. Duplicate mapping keys are rejected.

- Top-level shape: either a non-empty list of task objects or `{"tasks": [...]}` with no other
  top-level keys.
- Required fields on every task: `name`, `command`, `writes`, `needs`, and `timeout_seconds`
  (unknown fields are rejected).
- Allowed `name` values: `health_probe`, `schema_check`, `app_verify`, `app_benchmark`, and
  `readonly_smoke` (names must be unique).
- `command` is a non-empty string or a non-empty list of non-empty strings.
- `writes` is a strict boolean and must be `false` for `health_probe`, `schema_check`, and
  `readonly_smoke`.
- `needs` is a list of unique non-empty strings.
- `timeout_seconds` is a finite positive number.
