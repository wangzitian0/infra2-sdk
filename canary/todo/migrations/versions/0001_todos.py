"""The todos table and its capability enum.

A database that a platform made before this migration already has both: this
revision then makes nothing, and Alembic records that the database is at it.

Revision ID: 0001_todos
Revises:
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_todos"
down_revision = None
branch_labels = None
depends_on = None

_LABELS = ("general", "postgres", "redis", "s3", "llm", "otel", "sso")
_ENUM = "canary_todo_capability"


def upgrade() -> None:
    bind = op.get_bind()
    capability = postgresql.ENUM(*_LABELS, name=_ENUM, create_type=False)
    postgresql.ENUM(*_LABELS, name=_ENUM).create(bind, checkfirst=True)
    if sa.inspect(bind).has_table("todos"):
        return
    op.create_table(
        "todos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("completed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("capability", capability, nullable=False, server_default="general"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    # This revision can adopt a table that a platform made, with its rows: no drop.
    raise NotImplementedError("0001_todos has no downgrade: it can hold rows it did not make")
