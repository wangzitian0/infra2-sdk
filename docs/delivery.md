# `infra2_sdk.delivery`

An App declares its checks for each stage, runs them with one command in its own repository
(`run`), and checks its database schema before a deploy. infra2 runs the checks of the stages
after a deploy. No extra is needed; `check-schema` needs the `postgres` extra when connecting to a live database.

**Not here:** the deploy itself (infra2), the health route that the checks call (`service`), the configuration check at start (`config`).

## Public names

| Name | What it gives |
|---|---|
| `RuntimeHooksManifest` | The `runtime-hooks.manifest.json` of an App: `schema_version` (3), `service`, `artifacts_dir`, `required_env`, `optional_env`, `inherit`, `schema_check`, `checks`; `from_dict` / `from_file` reject a retired cell or an unknown key (`write` for `writes`) and name it; `strict=False` strips them, only to read a manifest that another repository wrote with another SDK version |
| `CheckRow` | One check: `id`, `argv`, `needs`, `writes`, `report_only`, `accepts_scale`, `timeout_seconds`, `bootstrap`, `required_env`, `optional_env`, `checkout_lineage`, `cells` (explicit list or `{add, remove}`), `off`; `resolve_cells()` gives the cells where it runs |
| `CELL_POLICIES` | The 10 active cells of `stages.yaml`, read only: `local.pre`, `ci.pre`, `preview.post`, `staging.{pre,operation,post}`, `prod.{pre,operation,post}`, and `scheduled_audit` |
| `CellPolicy` | One cell: `stage`, `phase`, `stage_id`, `owner`, `check_list`, `trigger`, `budget_seconds`, `scale`, `enforcement`, `stop_on_fail`, `capabilities` |
| `STAGE_METADATA` | `policy_version`, `bootstrap_cap_seconds`, 5 linear `stages` (`0..4`), and `operational_flows` (`staging.provider_regression`) of `stages.yaml`, read only. The infra2 runner reads it. An App does not import it. |
| `TRAIN_SLOT_CELLS` | Each slot that the release train runs, with its cells, read only and derived from `stages.yaml`: the one-name `check_list` of each cell of a stage after `github_ci.merge_authority`, and of each flow. The infra2 train reads it. An App does not |
| `run_checks` | Runs the bootstrap entries of a cell, then each check, in order, inside the budget: `run_checks(steps, bootstrap=..., bootstrap_cap_seconds=..., budget_seconds=..., stop_on_fail=..., env=..., cwd=...)` returns the rows as a list of `StepResult`: one `bootstrap` row when a bootstrap entry ran, then one row for each check. A failed bootstrap gives that one row only. A bootstrap entry is a shell line or an argv. `stall_seconds` stops a process that prints nothing (default 90, 0 is off). Each value of `secrets`, and of each variable of `env` with a secret name (its last word is `PASSWORD`, `TOKEN`, `KEY`, `SECRET_ID`, `DSN`..., the rule of the telemetry redaction), is redacted from details and tails as the whole value: `[REDACTED:<NAME>]` for a variable, `[REDACTED]` for a value of `secrets` or for values that overlap or touch; a value under 4 characters is not a secret. `describe(stderr, stdout)` gives the detail of a process that exits non-zero or cannot start; it reads the redacted end of each output (at most 8,000 characters, from the start of a line), and its answer is redacted and cut to 8,000 characters at a line end (an answer with no line end there gives `exited with code N`). When `describe` raises, the detail is `exited with code N; describe raised <Error>` and the run goes on. `on_result(row)` gets each row when the runner has it. `delivery run` calls it, and so does infra2 after a deploy |
| `Step` | One check for `run_checks`: `id`, `argv`, `timeout_seconds`, `report_only` |
| `StepResult` | The result of one step: `id`, `passed`, `exit_code`, `seconds`, `detail`, `stdout_tail`, `stderr_tail`, `timeout_kind` (`overall` or `stall` when the runner stopped the process, else empty) `ran` and `report_only`; `to_dict()`. A tail is the last 2000 characters of the redacted end of an output: the pattern rules (from `_core`, reading up to 2000 trailing characters of a long line before the 8000-character window as context) and secret values (including URL credentials and scrubbed URL forms) are hidden by the union of their positions on the raw text, with no 512-character fragment limit; a window never starts inside a value. Only a value printed in another form (such as escaped or another case) or named solely by a key more than 2000 characters before the window can still show (#438). An output whose last 8000 characters hold no line break before its last gives `[cut: no line break in the last 8000 characters]`. A check that the runner did not try to start, after a stop, has `ran` false, the exit code -1 and the detail `not run: ...`; a program that cannot start has `ran` true and the exit code 127 |
| `run_hook_process` | Executes one hook command in its own session (`start_new_session=True`), enforcing timeout/stall bounds and killing the process group on exit; returns `(exit_code, stdout, stderr, timeout_kind)`. An App does not import it. |

Checks can declare an explicit `cells: [...]` list (which validates ownership, `writes` in `prod`,
and cell capabilities directly) or `{add, remove}` overrides. Retired cell names
(`local.operation`, `local.post`, `ci.operation`, `ci.post`, `preview.pre`, `preview.operation`)
are rejected by every read (`delivery run`, `delivery doctor`, `check-hooks`, `check-schema
--manifest`, direct `CheckRow(...)`) and stripped only by an explicit `strict=False`, for a manifest
that another repository wrote with another SDK version.

## Report-only checks

`report_only` is for a new check, or for one whose result a release should not depend on yet,
for example a real model call:

```json
"report_only": {"reason": "first week of the model check", "expires_at": "2027-01-15T00:00:00Z"}
```

`reason` is required, `issue` and `expires_at` are optional, and after `expires_at` the check
blocks again. In a cell that blocks, `delivery run` runs it after the others, leaves it out of
the verdict, and names it in `report_failures` of `--json`. A check that lacks a required
variable is not run and is such a failure, never a pass. It cannot declare a `bootstrap`. A
blocking cell whose checks are all report-only is red (`check-hooks --strict-train` reports a
train cell like that), and in a cell that only reports the key has no effect.

Only `delivery run` honours the key. A runner that reads a manifest by itself counts the check.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.delivery run <cell> [--cwd .] [--manifest runtime-hooks.manifest.json] [--app-url <url>] [--version-ref local] [--json <path>]` | 0 each check passed; 1 a check failed, no check of the App is in the cell, or the cell is not one the App runs |
| `python -m infra2_sdk.delivery check-hooks <manifest.json> [--strict-train]` | 0 valid; 1 invalid (with `--strict-train`, requires a check in each cell of `TRAIN_SLOT_CELLS`) |
| `python -m infra2_sdk.delivery doctor [--cwd .] [--env-manifest env.manifest.json] [--hooks-manifest runtime-hooks.manifest.json] [--json]` | 0 when env & hooks manifests (strict), train slots, stage budgets, and script paths pass; 1 otherwise |
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--expected-sha <hex>] [--expected-digest <digest>] [--timeout-seconds 60] [--interval-seconds 2]` | 0 when HTTP 200 with a healthy body (`status: degraded` does not pass) and all requested identity fields match (exact `==` version, hex-only SHA, digest); 1 at timeout |
| `python -m infra2_sdk.delivery surface [--url <url>] [--component name=url] [--expected-sha <hex>] [--expected-version <v>] [--expected-digest <digest>] [--expect-status METHOD:/path=CODE[,CODE2]] [--timeout-seconds 80] [--interval-seconds 5] [--json]` | 0 when all health targets, orthogonal 3-axis identity checks, and `--expect-status` assertions pass (`--url` defaults from `$APP_URL`; when `--url` is omitted, `--expected-version` defaults from `$APP_VERSION_REF` if non-empty and not `"local"` and `--expected-sha` defaults from `$APP_COMMIT_SHA`); 1 otherwise |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--manifest <path> \| --hooks-manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--against <snapshot.json>] [--ignore-table <schema.table>] [--label <name>] [--timeout 15.0] [--target-supports-start-schema \| --no-target-supports-start-schema] [--json]` | 0 ok; 1 blocked; 3 not evaluated |
| `python -m infra2_sdk.delivery check-schema --write-snapshot <snapshot.json> [--database-url <dsn>] [--timeout 15.0]` | 0 the snapshot is written; 3 not evaluated |
| `python -m infra2_sdk.delivery start-schema [--database-url <dsn>] [--manifest <path> \| --hooks-manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--timeout 15.0] [--json]` | 0 upgraded or skipped compatible unknown revision; 1 blocked (incompatible); 3 not evaluated (or Alembic exit code on upgrade failure) |

## `check-schema`

Compares SQLAlchemy `--metadata` and `--alembic-config` heads with the live PostgreSQL catalogs
(`pg_class`, `pg_attribute`, `pg_enum`), and judges a migration by what it does to the catalog, not
by its SQL text (an App with raw `.sql` migrations has no other fact to read: its migrations build
names at run time).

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
  option, exit 2). The field `schema_check.sql_migrations_dir` of the hooks manifest is still
  accepted, and `check-schema` does not read it; it goes with manifest version 4 (`#409`).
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
