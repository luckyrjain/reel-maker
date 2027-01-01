"""Remember which lesson runs only make more questions for a lesson in use, and which course the parent wants next.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-31
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("kls_lesson", sa.Column("more", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("kls_course", sa.Column("wanted_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("kls_course", "wanted_at")
    op.drop_column("kls_lesson", "more")
