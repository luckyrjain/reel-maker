"""Add which key encrypts a child's backups, and when its spare copy was stored.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("kls_child", sa.Column("key_code", sa.String(12), nullable=True))
    op.add_column("kls_child", sa.Column("key_saved_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("kls_child", "key_saved_at")
    op.drop_column("kls_child", "key_code")
