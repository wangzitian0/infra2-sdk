# `infra2_sdk.delivery`

An App declares the checks that infra2 runs at each stage, and checks its database schema before
a deploy. No extra is needed; `check-schema` needs the `postgres` extra.

**Not here:** the deploy itself (infra2), the health route that the checks call (`service`), the configuration check at start (`config`).

## Public names

| Name | What it gives |
|---|---|
| `RuntimeHooksManifest` | The `runtime-hooks.manifest.json` of an App: `schema_version` (3), `service`, `artifacts_dir`, `required_env`, `optional_env`, `checks` |
| `CheckRow` | One check: `id`, `argv`, `needs`, `writes`, `accepts_scale`, `timeout_seconds`, `bootstrap`, `required_env`, `optional_env`, `checkout_lineage`, `cells`, `off`; `resolve_cells()` gives the cells where it runs |
| `CELL_POLICIES` | The 16 cells of `stages.yaml`, read only: 5 stages (`local`, `ci`, `preview`, `staging`, `prod`) × 3 phases (`pre`, `operation`, `post`), and `scheduled_audit` |
| `CellPolicy` | One cell: `stage`, `phase`, `stage_id`, `owner`, `check_list`, `trigger`, `budget_seconds`, `scale`, `enforcement`, `stop_on_fail`, `capabilities` |
| `STAGE_METADATA` | `policy_version`, `bootstrap_cap_seconds` and `stages` of `stages.yaml`, read only |

A check with `writes=True` cannot run in `prod`: the manifest raises `ValueError`.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.delivery check-hooks <manifest.json>` | 0 valid; 1 invalid |
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--timeout-seconds 60] [--interval-seconds 2]` | 0 when the answer is HTTP 200 with `ok=true` or a healthy `status`, and the version matches; 1 at the timeout |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--label <name>] [--timeout 15.0] [--json]` | 0 ok; 1 blocked; 3 not evaluated |

## `check-schema`

It compares the table names, column names and enum labels of the code (`--metadata`, for
example SQLAlchemy metadata) with the database, and the Alembic heads when `--alembic-config`
is given. It does not compare column types.

- No `--metadata` and no `--alembic-config`: not evaluated (exit 3).
- Without `--alembic-config` the gate does not know if the release migrates: a table, column,
  enum type or enum label that the code does not know blocks with class `C`, and a missing
  enum type or label blocks.
- With a pending migration: the same unknown objects block with class `C`.
- With no pending migration: an unknown table or optional column is a report only; a missing
  column, a missing enum type or label, an unknown enum type or label, and an unknown column
  that needs a value block.
- An object that an extension owns never blocks. `--ignore-table` takes one table out of the
  comparison, on both sides.
- The JSON report states `checked`, `migrations_managed`, `migrations_pending` and
  `blocking_reason`.

The Canary Todo runs it with real SQLAlchemy metadata and Alembic in CI
([canary/todo/README.md](../canary/todo/README.md)).
