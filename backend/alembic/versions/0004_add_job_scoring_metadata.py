"""add job scoring metadata

Adds jobs.scoring_details (JSON), scoring_provider and scored_at. Existing scores, favorites
and applications are untouched; rows without scored_at are treated as manually scored.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-09 19:59:01.645548
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0004'
down_revision: str | None = '0003'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('scoring_details', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('scoring_provider', sa.String(length=50), nullable=True))
        batch_op.add_column(sa.Column('scored_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.create_index(batch_op.f('ix_jobs_scored_at'), ['scored_at'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_jobs_scored_at'))
        batch_op.drop_column('scored_at')
        batch_op.drop_column('scoring_provider')
        batch_op.drop_column('scoring_details')
