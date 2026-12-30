"""The schema of the Canary Todo: SQLAlchemy metadata, the one source for Alembic and the gate.

The names are plain constants. ``METADATA``, ``TODOS`` and ``CAPABILITY`` import SQLAlchemy
on first use, so the app, which needs only the names, does not load it (about 16 MB).
"""

from __future__ import annotations

from typing import Any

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

_SCHEMA: dict[str, Any] = {}


def _build() -> dict[str, Any]:
    from sqlalchemy import (
        Boolean,
        Column,
        DateTime,
        Enum,
        ForeignKey,
        Index,
        Integer,
        MetaData,
        Table,
        Text,
        Uuid,
        func,
        text,
    )

    metadata = MetaData()
    capability = Enum(
        *CANARY_CAPABILITY_LABELS, name=CANARY_CAPABILITY_ENUM_NAME, metadata=metadata
    )
    # The accounts (`infra2_sdk.auth`, docs/auth.md) and the avatar that this App adds.
    users = Table(
        "users",
        metadata,
        Column("id", Uuid, primary_key=True),
        Column("email", Text, nullable=False),
        Column("hashed_password", Text, nullable=False),
        Column("is_active", Boolean, nullable=False, server_default=text("true")),
        Column("is_superuser", Boolean, nullable=False, server_default=text("false")),
        Column("is_verified", Boolean, nullable=False, server_default=text("false")),
        Column("display_name", Text, nullable=False),
        Column("avatar_key", Text, nullable=True),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
    Index("ix_users_email_lower", func.lower(users.c.email), unique=True)
    # Personal API keys (`infra2_sdk.auth`, docs/auth.md, #502).
    api_keys = Table(
        "api_keys",
        metadata,
        Column("id", Uuid, primary_key=True),
        Column("user_id", Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        Column("name", Text, nullable=False),
        Column("prefix", Text, nullable=False),
        Column("key_hash", Text, nullable=False),
        Column("scope", Text, nullable=True),
        Column("expires_at", DateTime(timezone=True), nullable=True),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("revoked_at", DateTime(timezone=True), nullable=True),
    )
    Index("ix_api_keys_user_id", api_keys.c.user_id)
    Index("ix_api_keys_key_hash", api_keys.c.key_hash, unique=True)
    todos = Table(
        "todos",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("title", Text, nullable=False),
        Column("completed", Boolean, nullable=False, server_default=text("false")),
        Column("capability", capability, nullable=False, server_default="general"),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("project", Text, nullable=True),
        Column("due_at", DateTime(timezone=True), nullable=True),
        Column("completed_at", DateTime(timezone=True), nullable=True),
        Column("attachment_key", Text, nullable=True),
        Column("remind_at", DateTime(timezone=True), nullable=True),
        Column("reminded_at", DateTime(timezone=True), nullable=True),
        # Null for a todo from before the App had accounts.
        Column(
            "owner_id",
            Uuid,
            ForeignKey("users.id", name="fk_todos_owner_id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    Index("ix_todos_owner_id", todos.c.owner_id)
    Index("ix_todos_completed_created_at", todos.c.completed, todos.c.created_at)
    return {"METADATA": metadata, "TODOS": todos, "CAPABILITY": capability}


def __getattr__(name: str) -> Any:
    if name in {"METADATA", "TODOS", "CAPABILITY"}:
        if not _SCHEMA:
            _SCHEMA.update(_build())
        return _SCHEMA[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
