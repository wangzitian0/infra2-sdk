"""Minimal FastAPI App using `infra2_sdk` defaults (#392, #677)."""

from __future__ import annotations

import asyncio
import functools
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI
from infra2_sdk.auth import Auth, AuthUser
from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import ProbeResult, init_service, serve
from infra2_sdk.storage import Postgres, Redis
from pydantic import BaseModel, Field

MANIFEST = EnvironmentManifest.from_file(Path(__file__).with_name("env.manifest.json"))


@functools.cache
def get_db() -> Postgres:
    """Return shared pooled ``Postgres`` adapter for routes and readiness probes."""
    return Postgres.from_env()


@functools.cache
def get_redis() -> Redis:
    """Return shared ``Redis`` adapter for health probes."""
    return Redis.from_env()


def _probe_postgres() -> ProbeResult:
    return get_db().probe(pooled=True)


def _probe_redis() -> ProbeResult:
    return get_redis().probe()


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await Postgres.aclose_engines()
        await asyncio.to_thread(Postgres.close_pools)
        if get_redis.cache_info().currsize:
            await asyncio.to_thread(get_redis().close)


app = FastAPI(title="starter-app", lifespan=_lifespan)
init_service(
    app,
    "starter-app",
    manifest=MANIFEST,
    checks={"postgres": _probe_postgres, "redis": _probe_redis},
)

auth = Auth(
    postgres=get_db,
    redis_url=lambda: os.environ.get("REDIS_URL", ""),
    key_prefix=lambda: "starter-app:auth:",
)
app.include_router(auth.router, prefix="/api/auth")


class ItemCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)


@app.get("/api/items")
async def list_items() -> list[dict[str, object]]:
    from sqlalchemy import select

    from schema import ITEMS

    async with get_db().async_session() as session:
        result = await session.execute(select(ITEMS.c.id, ITEMS.c.title).order_by(ITEMS.c.id))
        rows = result.all()
    return [{"id": row[0], "title": row[1]} for row in rows]


@app.post("/api/items", status_code=201)
async def create_item(
    payload: ItemCreate,
    _user: Annotated[AuthUser, Depends(auth.current_user)],
) -> dict[str, object]:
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
