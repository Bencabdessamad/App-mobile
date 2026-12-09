"""add collection runs and job provider identity

Adds collection_runs, jobs.external_id, jobs.published_at and the unique constraint
(source, external_id). NULL external_id (manual jobs) never collides.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09 19:47:28
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:

    op.create_table('collection_runs',
    sa.Column('source', sa.String(length=255), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('jobs_found', sa.Integer(), nullable=False),
    sa.Column('jobs_created', sa.Integer(), nullable=False),
    sa.Column('jobs_updated', sa.Integer(), nullable=False),
    sa.Column('jobs_skipped', sa.Integer(), nullable=False),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('details', sa.JSON(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("status IN ('pending', 'running', 'completed', 'failed', 'partial')", name=op.f('ck_collection_runs_status_valid')),
    sa.CheckConstraint('jobs_found >= 0 AND jobs_created >= 0 AND jobs_updated >= 0 AND jobs_skipped >= 0', name=op.f('ck_collection_runs_counters_non_negative')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_collection_runs'))
    )
    with op.batch_alter_table('collection_runs', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_collection_runs_created_at'), ['created_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_collection_runs_source'), ['source'], unique=False)
        batch_op.create_index(batch_op.f('ix_collection_runs_status'), ['status'], unique=False)

    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('external_id', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('published_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.create_unique_constraint('uq_jobs_source_external_id', ['source', 'external_id'])




def downgrade() -> None:

    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_constraint('uq_jobs_source_external_id', type_='unique')
        batch_op.drop_column('published_at')
        batch_op.drop_column('external_id')

    with op.batch_alter_table('collection_runs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_collection_runs_status'))
        batch_op.drop_index(batch_op.f('ix_collection_runs_source'))
        batch_op.drop_index(batch_op.f('ix_collection_runs_created_at'))

    op.drop_table('collection_runs')
