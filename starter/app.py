"""Minimal FastAPI App using `infra2_sdk` defaults (#392)."""

from __future__ import annotations

import functools
from collections.abc import Mapping

from fastapi import FastAPI
from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import ProbeResult, init_service, serve
from infra2_sdk.storage import Postgres

from settings import Settings

MANIFEST = EnvironmentManifest.from_model(Settings)


@functools.cache
def get_db() -> Postgres:
    """Return shared pooled ``Postgres`` adapter for routes and readiness probes."""
    return Postgres.from_env()


def _probe_postgres() -> ProbeResult:
    return get_db().probe(pooled=True)


app = FastAPI(title="starter-app")
init_service(app, "starter-app", manifest=MANIFEST, checks={"postgres": _probe_postgres})


@app.get("/api/items")
def list_items() -> list[dict[str, object]]:
    with get_db().connection() as conn:
        rows = conn.execute("SELECT id, title FROM items ORDER BY id").fetchall()
    return [{"id": row[0], "title": row[1]} for row in rows]


def validate_startup_environment(environ: Mapping[str, str] | None = None) -> None:
    """Stop startup with a clear variable list when a required setting is missing."""
    assert_env(MANIFEST, environ=environ)


def main() -> None:
    validate_startup_environment()
    serve(app)


if __name__ == "__main__":  # pragma: no cover
    main()
