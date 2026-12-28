"""Dates, a project, an attachment and a reminder for each todo. All columns are nullable, so the
release before this one runs on the new table too.

Revision ID: 0003_todo_dates_reminders
Revises: 0002_todo_worker_check_idx
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_todo_dates_reminders"
down_revision = "0002_todo_worker_check_idx"
branch_labels = None
depends_on = None


def _columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("project", sa.Text(), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attachment_key", sa.Text(), nullable=True),
        sa.Column("remind_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reminded_at", sa.DateTime(timezone=True), nullable=True),
    )


def upgrade() -> None:
    have = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("todos")}
    for column in _columns():
        if column.name not in have:
            op.add_column("todos", column)


def downgrade() -> None:
    for column in reversed(_columns()):
        op.drop_column("todos", column.name)
