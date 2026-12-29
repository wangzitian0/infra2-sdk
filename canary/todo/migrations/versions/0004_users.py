"""Accounts, and the owner of a todo. `owner_id` is nullable, so an insert that names no owner still
works. The image of the release before this one does not start on this revision: downgrade first
(README, "Rules it keeps").

Revision ID: 0004_users
Revises: 0003_todo_dates_reminders
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_users"
down_revision = "0003_todo_dates_reminders"
branch_labels = None
depends_on = None


def _flag(name: str, default: str) -> sa.Column:
    return sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.text(default))


def upgrade() -> None:
    have = sa.inspect(op.get_bind())
    if not have.has_table("users"):
        op.create_table(
            "users",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("email", sa.Text(), nullable=False),
            sa.Column("hashed_password", sa.Text(), nullable=False),
            _flag("is_active", "true"),
            _flag("is_superuser", "false"),
            _flag("is_verified", "false"),
            sa.Column("display_name", sa.Text(), nullable=False),
            sa.Column("avatar_key", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index("ix_users_email_lower", "users", [sa.text("lower(email)")], unique=True)
    if "owner_id" not in {column["name"] for column in have.get_columns("todos")}:
        op.add_column("todos", sa.Column("owner_id", sa.Uuid(), nullable=True))
        op.create_foreign_key(
            "fk_todos_owner_id", "todos", "users", ["owner_id"], ["id"], ondelete="CASCADE"
        )
        op.create_index("ix_todos_owner_id", "todos", ["owner_id"])


def downgrade() -> None:
    op.drop_index("ix_todos_owner_id", table_name="todos")
    op.drop_constraint("fk_todos_owner_id", "todos", type_="foreignkey")
    op.drop_column("todos", "owner_id")
    op.drop_table("users")
