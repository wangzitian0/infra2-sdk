"""Minimal FastAPI App using `infra2_sdk` defaults (#392)."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI
from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import ProbeResult, init_service, serve
from infra2_sdk.storage import Postgres
from pydantic import BaseModel

from settings import Settings

MANIFEST = EnvironmentManifest.from_model(Settings)


class ItemCreate(BaseModel):
    title: str


@functools.cache
def get_db() -> Postgres:
    """Return shared pooled ``Postgres`` adapter for routes and readiness probes."""
    return Postgres.from_env()


def _probe_postgres() -> ProbeResult:
    return get_db().probe(pooled=True)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await Postgres.aclose_engines()


app = FastAPI(title="starter-app", lifespan=_lifespan)
init_service(app, "starter-app", manifest=MANIFEST, checks={"postgres": _probe_postgres})


@app.get("/api/items")
async def list_items() -> list[dict[str, object]]:
    from sqlalchemy import select

    from schema import ITEMS

    async with get_db().async_session() as session:
        result = await session.execute(select(ITEMS.c.id, ITEMS.c.title).order_by(ITEMS.c.id))
        rows = result.all()
    return [{"id": row[0], "title": row[1]} for row in rows]


@app.post("/api/items", status_code=201)
async def create_item(payload: ItemCreate) -> dict[str, object]:
    from sqlalchemy import insert

    from schema import ITEMS

    async with get_db().async_session() as session, session.begin():
        result = await session.execute(
            insert(ITEMS).values(title=payload.title).returning(ITEMS.c.id, ITEMS.c.title)
        )
        row = result.one()
    return {"id": row[0], "title": row[1]}


def validate_startup_environment(environ: Mapping[str, str] | None = None) -> None:
    """Stop startup with a clear variable list when a required setting is missing."""
    assert_env(MANIFEST, environ=environ)


def main() -> None:
    validate_startup_environment()
    serve(app)


if __name__ == "__main__":  # pragma: no cover
    main()
