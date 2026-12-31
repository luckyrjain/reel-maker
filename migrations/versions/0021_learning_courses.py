"""Add courses with chapters and levels, and the switch for making lessons without being asked.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-31
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("kls_lesson", sa.Column("level", sa.Integer(), nullable=False, server_default="1"))
    op.create_table(
        "kls_course",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(60), nullable=False, unique=True),
        sa.Column("brief", sa.Text()),
        sa.Column("area", sa.String(60)),
        sa.Column("planned_level", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("next_try", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "kls_chapter",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("kls_course.id"), nullable=False),
        sa.Column("level", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(60), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False),
        sa.Column("skill", sa.String(10), unique=True),
        sa.Column("skipped", sa.Boolean(), nullable=False),
        sa.Column("tries", sa.Integer(), nullable=False),
        sa.Column("next_try", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("course_id", "level", "position", name="uq_kls_chapter_place"),
    )
    op.create_table(
        "kls_studio",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("on", sa.Boolean(), nullable=False),
        sa.Column("stock", sa.Integer(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("wait_until", sa.DateTime(timezone=True)),
        sa.Column("busy_until", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("kls_studio")
    op.drop_table("kls_chapter")
    op.drop_table("kls_course")
    op.drop_column("kls_lesson", "level")
