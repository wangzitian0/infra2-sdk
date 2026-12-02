"""The schema of the Canary Todo: SQLAlchemy metadata, the one source for Alembic and the gate."""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Enum, Integer, MetaData, Table, Text, func, text

CANARY_CAPABILITY_ENUM_NAME = "canary_todo_capability"
CANARY_CAPABILITY_LABELS: tuple[str, ...] = (
    "general",
    "postgres",
    "redis",
    "s3",
    "llm",
    "otel",
    "sso",
)

METADATA = MetaData()

CAPABILITY = Enum(*CANARY_CAPABILITY_LABELS, name=CANARY_CAPABILITY_ENUM_NAME, metadata=METADATA)

TODOS = Table(
    "todos",
    METADATA,
    Column("id", Integer, primary_key=True),
    Column("title", Text, nullable=False),
    Column("completed", Boolean, nullable=False, server_default=text("false")),
    Column("capability", CAPABILITY, nullable=False, server_default="general"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
