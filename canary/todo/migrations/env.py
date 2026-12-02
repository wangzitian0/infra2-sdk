"""Alembic environment of the Canary Todo. It reads DATABASE_URL, as the app does."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from canary_schema import METADATA  # noqa: E402


def _url() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    if not raw:
        raise SystemExit("DATABASE_URL is required for the migrations")
    scheme, separator, rest = raw.partition("://")
    if not separator or scheme.split("+", 1)[0] not in {"postgres", "postgresql"} or not rest:
        raise SystemExit("DATABASE_URL must be a postgresql:// URL for the migrations")
    # psycopg 3 is the driver of the SDK Postgres extra.
    return "postgresql+psycopg://" + rest


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=METADATA, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    with create_engine(_url()).connect() as connection:
        context.configure(connection=connection, target_metadata=METADATA)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
