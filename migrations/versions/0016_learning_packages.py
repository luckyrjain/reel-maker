"""Add learning content packages and their approvals.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: Union[str, None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "kls_package",
        sa.Column("code", sa.String(64), primary_key=True),
        sa.Column("type", sa.String(10), nullable=False),
        sa.Column("skill", sa.String(10), nullable=False),
        sa.Column("role", sa.String(10)),
        sa.Column("family", sa.String(20)),
        sa.Column("theme", sa.String(50)),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("previewed_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_reason", sa.String(20)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "kls_approval",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("package_code", sa.String(64), sa.ForeignKey("kls_package.code"), nullable=False),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("qualification", sa.String(300)),
        sa.Column("approved_on", sa.Date(), nullable=False),
        sa.Column("reply", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("package_code", "role", name="uq_kls_approval_package_role"),
    )


def downgrade() -> None:
    op.drop_table("kls_approval")
    op.drop_table("kls_package")
