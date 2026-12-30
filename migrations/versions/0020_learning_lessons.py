"""Add kls_lesson: lessons that the app makes from a topic.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-30
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: Union[str, None] = "0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "kls_lesson",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("skill", sa.String(10), nullable=False),
        sa.Column("topic", sa.String(60), nullable=False),
        sa.Column("brief", sa.Text()),
        sa.Column("note", sa.Text()),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("draft", sa.JSON()),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("run", sa.Integer(), nullable=False),
        sa.Column("step", sa.String(100)),
        sa.Column("error", sa.Text()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("skill", "version"),
    )
    op.create_index("ix_kls_lesson_skill", "kls_lesson", ["skill"])


def downgrade() -> None:
    op.drop_table("kls_lesson")
