# `infra2_sdk.delivery`

The command line of the checks around a deploy: wait for health, probe the deployed surface, check
the database schema before the new image serves, and check the tasks that an App declares. It has
no public Python name. No extra is needed; `check-schema` needs the `postgres` extra when
connecting to a live database.

**Not here:** the pipeline and its stages (a CI workflow of the App, and infra2), the health route
that `poll` calls (`service`), the configuration check at start (`config`).

## Tasks of an App

`tasks.manifest.json` declares the tasks that a pipeline may run, each with its command from the
directory of the file. The SDK runs none of them: a CI workflow runs its own steps.

```json
{
  "tasks": [
    {
      "name": "schema_check",
      "command": ["python3", "-m", "infra2_sdk.delivery", "check-schema", "--metadata", "schema:METADATA"],
      "writes": false,
      "needs": ["database"],
      "timeout_seconds": 120
    }
  ]
}
```

Each key is required, and another key is an error.

| Key | Value |
|---|---|
| `name` | `health_probe`, `schema_check`, `app_verify`, `app_benchmark` or `readonly_smoke`, each at most once |
| `command` | the argv of the task |
| `writes` | whether it changes data; `false` for `health_probe`, `schema_check` and `readonly_smoke` |
| `needs` | a list of what must be there: `database`, `running_service`, `dataset`, `real_llm`, `real_provider` |
| `timeout_seconds` | its time limit, a positive whole number |

See [starter/tasks.manifest.json](../starter/tasks.manifest.json) and
[canary/todo/tasks.manifest.json](../canary/todo/tasks.manifest.json).

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.delivery check-tasks <tasks.manifest.json>` | 0 the declaration is valid; 1 it is not, or the file cannot be read. It runs no task and uses no network |
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--expected-sha <hex>] [--expected-digest <digest>] [--timeout-seconds 60] [--interval-seconds 2]` | 0 when HTTP 200 with a healthy body (`status: degraded` does not pass) and all requested identity fields match (exact `==` version, hex-only SHA, digest); 1 at timeout |
| `python -m infra2_sdk.delivery surface [--url <url>] [--component name=url] [--expected-sha <hex>] [--expected-version <v>] [--expected-digest <digest>] [--expect-status METHOD:/path=CODE[,CODE2]] [--timeout-seconds 80] [--interval-seconds 5] [--json]` | 0 when all health targets, orthogonal 3-axis identity checks, and `--expect-status` assertions pass (`--url` defaults from `$APP_URL`; when `--url` is omitted, `--expected-version` defaults from `$APP_VERSION_REF` if non-empty and not `"local"` and `--expected-sha` defaults from `$APP_COMMIT_SHA`); 1 otherwise |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--against <snapshot.json>] [--ignore-table <schema.table>] [--label <name>] [--timeout 15.0] [--target-supports-start-schema \| --no-target-supports-start-schema] [--json]` | 0 ok; 1 blocked; 3 not evaluated |
| `python -m infra2_sdk.delivery check-schema --write-snapshot <snapshot.json> [--database-url <dsn>] [--timeout 15.0]` | 0 the snapshot is written; 3 not evaluated |
| `python -m infra2_sdk.delivery start-schema [--database-url <dsn>] [--manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--timeout 15.0] [--json]` | 0 upgraded or skipped compatible unknown revision; 1 blocked (incompatible); 3 not evaluated (or Alembic exit code on upgrade failure) |

## `check-schema`

Compares SQLAlchemy `--metadata` and `--alembic-config` heads with the live PostgreSQL catalogs
(`pg_class`, `pg_attribute`, `pg_enum`), and judges a migration by what it does to the catalog, not
by its SQL text (an App with raw `.sql` migrations has no other fact to read: its migrations build
names at run time).

- `--manifest <file>` (also `--hooks-manifest`) takes the defaults of the options from the
  `schema_check` object of a JSON file: `metadata`, `imports`, `alembic_config`, `ignore_tables`,
  `image_repository` (not read by the check). An unknown key in that object is an error. The rest
  of the file is not read, so it may be the `runtime-hooks.manifest.json` that infra2 reads. A file
  with no `schema_check` exits 3 unless an option names the target. `start-schema` reads it the same
  way.
- `--write-snapshot <file>` reads the catalog of `DATABASE_URL` and writes it as JSON: tables, views
  and materialized views with their columns (type, `NOT NULL`, default), the `CHECK` constraints of
  tables, and the grants of schemas, tables and views per role (an owner's privileges included, so an
  owner change shows). It compares nothing, and it exits 3 for a database with no table or view: a
  snapshot of nothing would let every later comparison pass. A snapshot file that lacks a key, or
  holds no table or view, is refused the same way.
- `--against <file>` reads the catalog of `DATABASE_URL` and names what the release of the snapshot
  loses on it. Blocking, class `C` (`catalog_changes` of the `--json` output): a table, view or column
  of the snapshot that is gone; a column whose type changed; a `NOT NULL` column without a default
  that a table of the snapshot gained (the older release does not write it); a schema grant that is
  gone. Not blocking (`catalog_review`): a `CHECK` constraint that is new or changed, a column that now
  needs a value, and a table or view grant that is gone (the text output prints these as `REVIEW:`
  lines). An object that is gone is named once, not with its columns, constraints and grants.
  Extension objects, the `alembic_version` table and `--ignore-table` tables are left out of both
  sides. Every schema privilege that is gone blocks, `CREATE` too, because the older release runs its
  own migration chain at boot.
- Not seen, because the snapshot holds the shape and not the rows: `TRUNCATE`; a table dropped and
  created again with the same shape; privileges on sequences, columns and functions; the loss of a
  unique or primary key; functions and triggers. A CI that must catch a data loss reads the rows
  itself.
- Use: apply the chain of the base branch, write a snapshot, apply the chain of the commit, run
  `--against`. The chain of the commit on its own state (second boot) and the chain of the base on
  the new state (rollback boot) are replays that the App runs itself; a snapshot does not replace them.
- Since 4.18.0 there is no `--sql-migrations-dir` and no scan of `.sql` text (argparse refuses the
  option, exit 2). The field `schema_check.sql_migrations_dir` of a `--manifest` file is still
  accepted, and `check-schema` does not read it (`#409`).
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
  the compatibility checks of `check-schema` as if no migration were pending against `--metadata`.
  On tables owned by the image's metadata, it verifies:
  - missing tables, missing columns, missing enum types/labels, and extra enum types/labels;
  - extra `NOT NULL` columns without default/identity/generated;
  - incompatible column type changes (with PostgreSQL/SQLite alias normalization such as
    `varchar` / `character varying`, `int` / `int4` / `integer`, `bigint` / `int8`,
    `bool` / `boolean`, `timestamptz` / `timestamp with time zone`, `numeric(p,s)`) and narrowed
    string or numeric lengths (widened `varchar(N)` -> `varchar(M)` / `text` is allowed);
  - nullable columns changed to `NOT NULL` without a default, identity, or generated expression;
  - dropped server defaults (including serial integer primary key, identity, and generated
    expression defaults) on `NOT NULL` columns;
  - extra `UNIQUE` constraints, standalone unique indexes (including partial/expression unique
    indexes; non-unique indexes and primary keys are ignored), and `CHECK` constraints
    (PostgreSQL auto-generated `<table>_<col>_not_null` checks on already non-nullable columns are
    ignored; matching uses columns and normalized expressions rather than auto-generated names,
    and falls back to deparsing unmatched declared `CHECK` expressions via PostgreSQL itself in a
    rolled-back `pg_temp` savepoint when permitted — read-only or restricted roles gracefully skip
    that step);
  - new `FOREIGN KEY` constraints on model tables, and `NO ACTION` / `RESTRICT` foreign keys from
    extra (non-model) tables referencing model tables (`ON DELETE CASCADE` and `ON DELETE SET NULL`
    foreign keys from additive child tables such as `api_keys` are allowed).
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
