"""Minimal SQLAlchemy schema for Alembic and `infra2_sdk.delivery check-schema`."""

from __future__ import annotations

from infra2_sdk.auth import Auth
from sqlalchemy import Column, DateTime, Integer, MetaData, Table, Text, func

METADATA = MetaData()

ITEMS = Table(
    "items",
    METADATA,
    Column("id", Integer, primary_key=True),
    Column("title", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

for _auth_table in Auth.metadata.sorted_tables:
    _auth_table.to_metadata(METADATA)
