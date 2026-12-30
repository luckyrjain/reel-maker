"""Record when a cut was approved, so publishing can require it.

Nothing published may be unapproved. Until now no row recorded that a cut had ever been approved:
`trigger_publish` promoted a `failed` cut straight to `approved`, which is correct after a failed
PUBLISH and wrong after a failed RE-RENDER — that cut still holds the previous render's video_path
and may never have been approved at all.

Existing rows are backfilled from the status itself: a cut currently past approval is treated as
approved, since it reached a state that was only ever reachable through the Approve button.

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
    op.add_column("cuts", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    # A cut in one of these states got there through Approve, so the fact of approval is certain even
    # where the moment is not: `cuts` carries no created_at or updated_at, so `published_at` is the
    # only honest timestamp available and `now()` stands in otherwise. The column is read as a
    # boolean ("was this approved"), never as a date, so the stand-in costs nothing.
    #
    # A cut sitting in `failed` is deliberately NOT backfilled: whether it failed a publish (approved)
    # or a re-render (possibly never approved) is exactly what this column exists to tell apart, and
    # guessing would hand it the benefit of the doubt. Those re-publish from the UI with one extra
    # click through Approve, which is the correct outcome for a video nobody can prove was approved.
    op.execute(
        "UPDATE cuts SET approved_at = COALESCE(published_at, now()) "
        "WHERE status IN ('approved', 'scheduled', 'publishing', 'published')"
    )


def downgrade() -> None:
    op.drop_column("cuts", "approved_at")
