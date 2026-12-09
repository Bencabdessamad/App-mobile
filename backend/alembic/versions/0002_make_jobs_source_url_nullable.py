"""make jobs.source_url nullable

Manually created jobs have no URL. The UNIQUE constraint is kept: SQL treats
NULLs as distinct, so many URL-less jobs coexist while real URLs stay unique.

Datetime columns are unchanged at the schema level: they remain DATETIME and
already hold UTC values; the UTCDateTime type only re-attaches tzinfo on read.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-09 19:42:42
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.alter_column(
            "source_url", existing_type=sa.String(length=2048), nullable=True
        )


def downgrade() -> None:
    # Re-adding NOT NULL would fail on URL-less rows: give them a unique placeholder.
    op.execute("UPDATE jobs SET source_url = 'manual:' || id WHERE source_url IS NULL")
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.alter_column(
            "source_url", existing_type=sa.String(length=2048), nullable=False
        )
