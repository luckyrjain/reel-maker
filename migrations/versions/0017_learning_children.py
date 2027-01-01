"""Add children, pairing, devices and learning events.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "kls_child",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("alias", sa.String(20), nullable=False, unique=True),
        sa.Column("age_band", sa.String(10), nullable=False),
        sa.Column("theme", sa.String(50), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("band_confirmed_on", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "kls_pairing_code",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("child_id", sa.Integer(), sa.ForeignKey("kls_child.id"), nullable=False, index=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "kls_device",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("child_id", sa.Integer(), sa.ForeignKey("kls_child.id"), nullable=False, index=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "kls_shown",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("child_id", sa.Integer(), sa.ForeignKey("kls_child.id"), nullable=False),
        sa.Column("package_code", sa.String(64), sa.ForeignKey("kls_package.code"), nullable=False),
        sa.Column("family", sa.String(20)),
        sa.Column("option_order", sa.JSON()),
        sa.Column("shown_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("child_id", "package_code", name="uq_kls_shown_child_package"),
        sa.UniqueConstraint("child_id", "family", name="uq_kls_shown_child_family"),
        sa.UniqueConstraint("id", "child_id", "package_code", name="uq_kls_shown_identity"),
    )
    op.create_table(
        "kls_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("child_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(10), nullable=False),
        sa.Column("shown_id", sa.Integer(), nullable=False),
        sa.Column("package_code", sa.String(64), nullable=False),
        sa.Column("option_id", sa.String(10)),
        sa.Column("correct", sa.Boolean()),
        sa.Column("assisted", sa.Boolean()),
        sa.Column("idempotency_key", sa.String(64)),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["shown_id", "child_id", "package_code"],
                                ["kls_shown.id", "kls_shown.child_id", "kls_shown.package_code"],
                                name="fk_kls_event_shown"),
        sa.UniqueConstraint("child_id", "seq", name="uq_kls_event_child_seq"),
        sa.UniqueConstraint("child_id", "idempotency_key", name="uq_kls_event_child_key"),
    )
    op.create_index("uq_kls_event_outcome", "kls_event", ["shown_id"], unique=True,
                    postgresql_where=sa.text("type IN ('answer', 'skip')"))


def downgrade() -> None:
    for table in ("kls_event", "kls_shown", "kls_device", "kls_pairing_code", "kls_child"):
        op.drop_table(table)
