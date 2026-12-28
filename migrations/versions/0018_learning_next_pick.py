"""Add the parent's pick of the next activity.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: Union[str, None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("kls_child", sa.Column("next_code", sa.String(64), nullable=True))
    op.create_foreign_key("kls_child_next_code_fkey", "kls_child", "kls_package", ["next_code"], ["code"])


def downgrade() -> None:
    op.drop_constraint("kls_child_next_code_fkey", "kls_child", type_="foreignkey")
    op.drop_column("kls_child", "next_code")
