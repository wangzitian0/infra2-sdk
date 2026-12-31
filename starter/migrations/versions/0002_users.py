"""Add auth tables from Auth.metadata.

Revision ID: 0002_users
Revises: 0001_items
"""

from __future__ import annotations

from alembic import op
from infra2_sdk.auth import Auth

revision = "0002_users"
down_revision = "0001_items"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Auth.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Auth.metadata.drop_all(bind=op.get_bind())
