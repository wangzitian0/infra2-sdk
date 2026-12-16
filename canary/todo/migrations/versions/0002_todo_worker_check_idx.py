"""Add index on todos(completed, created_at) for worker/status queries.

Revision ID: 0002_todo_worker_check_idx
Revises: 0001_todos
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_todo_worker_check_idx"
down_revision = "0001_todos"
branch_labels = None
depends_on = None

_INDEX_NAME = "ix_todos_completed_created_at"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("todos"):
        return
    existing = {idx["name"] for idx in inspector.get_indexes("todos")}
    if _INDEX_NAME not in existing:
        op.create_index(_INDEX_NAME, "todos", ["completed", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("todos"):
        return
    existing = {idx["name"] for idx in inspector.get_indexes("todos")}
    if _INDEX_NAME in existing:
        op.drop_index(_INDEX_NAME, table_name="todos")
