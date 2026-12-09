"""gmail data model (J1)

Adds the Gmail tables: gmail_accounts (single connection, encrypted refresh token, sync cursor),
gmail_sync_runs (sync history) and email_drafts (reply drafts, never sent), and extends emails
with Gmail identity, metadata, classification and an optional link to applications.

Existing data is untouched: every new emails column is nullable or has a server default, and
jobs / applications / collection_runs are not modified. The downgrade restores the exact 0004
schema and keeps all rows of the pre-existing tables, but destroys Gmail-only data (encrypted
token, sync history, drafts, extracted fields, application links): disconnect Gmail first and
back up data/app.db before running it on a real database.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-09 21:10:00
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0005'
down_revision: str | None = '0004'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('gmail_accounts',
    sa.Column('slot', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('google_email', sa.String(length=320), nullable=False),
    sa.Column('status', sa.String(length=20), server_default='connected', nullable=False),
    sa.Column('refresh_token_encrypted', sa.Text(), nullable=False),
    sa.Column('granted_scopes', sa.JSON(none_as_null=True), nullable=False),
    sa.Column('connected_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('token_updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('history_id', sa.String(length=32), nullable=True),
    sa.Column('history_id_updated_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_sync_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_success_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error_code', sa.String(length=50), nullable=True),
    sa.Column('last_error_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('slot = 1', name=op.f('ck_gmail_accounts_single_account')),
    sa.CheckConstraint("status IN ('connected', 'needs_reauth')", name=op.f('ck_gmail_accounts_status_valid')),
    sa.CheckConstraint("substr(refresh_token_encrypted, 1, 3) = 'v1.'", name=op.f('ck_gmail_accounts_token_is_encrypted')),
    sa.CheckConstraint("CASE WHEN json_valid(granted_scopes) THEN json_type(granted_scopes) = 'array' ELSE 0 END", name=op.f('ck_gmail_accounts_scopes_json_array')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_gmail_accounts')),
    sa.UniqueConstraint('slot', name=op.f('uq_gmail_accounts_slot'))
    )
    with op.batch_alter_table('gmail_accounts', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_gmail_accounts_created_at'), ['created_at'], unique=False)

    op.create_table('gmail_sync_runs',
    sa.Column('mode', sa.String(length=12), nullable=False),
    sa.Column('trigger', sa.String(length=12), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('history_id_start', sa.String(length=32), nullable=True),
    sa.Column('history_id_end', sa.String(length=32), nullable=True),
    sa.Column('messages_listed', sa.Integer(), server_default='0', nullable=False),
    sa.Column('messages_fetched', sa.Integer(), server_default='0', nullable=False),
    sa.Column('messages_created', sa.Integer(), server_default='0', nullable=False),
    sa.Column('messages_updated', sa.Integer(), server_default='0', nullable=False),
    sa.Column('messages_skipped_policy', sa.Integer(), server_default='0', nullable=False),
    sa.Column('messages_deleted', sa.Integer(), server_default='0', nullable=False),
    sa.Column('errors_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('error_code', sa.String(length=50), nullable=True),
    sa.Column('error_detail', sa.String(length=500), nullable=True),
    sa.Column('details', sa.JSON(none_as_null=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("mode IN ('full', 'incremental')", name=op.f('ck_gmail_sync_runs_mode_valid')),
    sa.CheckConstraint("trigger IN ('manual', 'scheduled')", name=op.f('ck_gmail_sync_runs_trigger_valid')),
    sa.CheckConstraint("status IN ('pending', 'running', 'completed', 'failed', 'partial')", name=op.f('ck_gmail_sync_runs_status_valid')),
    sa.CheckConstraint('messages_listed >= 0 AND messages_fetched >= 0 AND messages_created >= 0 AND messages_updated >= 0 AND messages_skipped_policy >= 0 AND messages_deleted >= 0 AND errors_count >= 0', name=op.f('ck_gmail_sync_runs_counters_non_negative')),
    sa.CheckConstraint("(details IS NULL OR CASE WHEN json_valid(details) THEN json_type(details) = 'object' ELSE 0 END)", name=op.f('ck_gmail_sync_runs_details_json_object')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_gmail_sync_runs'))
    )
    with op.batch_alter_table('gmail_sync_runs', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_gmail_sync_runs_created_at'), ['created_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_gmail_sync_runs_status'), ['status'], unique=False)

    with op.batch_alter_table('emails', schema=None) as batch_op:
        batch_op.add_column(sa.Column('history_id', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('rfc_message_id', sa.String(length=998), nullable=True))
        batch_op.add_column(sa.Column('in_reply_to', sa.String(length=998), nullable=True))
        batch_op.add_column(sa.Column('references_header', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('gmail_deleted_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('sender_name', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('reply_to', sa.String(length=320), nullable=True))
        batch_op.add_column(sa.Column('recipients', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('direction', sa.String(length=10), server_default='inbound', nullable=False))
        batch_op.add_column(sa.Column('label_ids', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('has_attachments', sa.Boolean(), server_default=sa.text('0'), nullable=False))
        batch_op.add_column(sa.Column('attachments', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('synced_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('category', sa.String(length=30), nullable=True))
        batch_op.add_column(sa.Column('category_confidence', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('classifier', sa.String(length=10), nullable=True))
        batch_op.add_column(sa.Column('interview_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('extracted', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('suggested_application_status', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('security_flags', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('application_id', sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column('match_status', sa.String(length=12), server_default='unmatched', nullable=False))
        batch_op.add_column(sa.Column('match_confidence', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('match_reason', sa.String(length=255), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_emails_application_id_applications'), 'applications', ['application_id'], ['id'], ondelete='SET NULL')
        batch_op.create_check_constraint(op.f('ck_emails_direction_valid'), "direction IN ('inbound', 'outbound')")
        batch_op.create_check_constraint(op.f('ck_emails_category_valid'), "category IS NULL OR category IN ('interview', 'rejection', 'request_for_information', 'follow_up', 'application_confirmation', 'other')")
        batch_op.create_check_constraint(op.f('ck_emails_classifier_valid'), "classifier IS NULL OR classifier IN ('rules', 'ai')")
        batch_op.create_check_constraint(op.f('ck_emails_suggested_status_valid'), "suggested_application_status IS NULL OR suggested_application_status IN ('draft', 'ready', 'applied', 'interview', 'offer', 'rejected', 'withdrawn')")
        batch_op.create_check_constraint(op.f('ck_emails_match_status_valid'), "match_status IN ('unmatched', 'suggested', 'auto', 'confirmed', 'rejected')")
        batch_op.create_check_constraint(op.f('ck_emails_category_confidence_range'), 'category_confidence IS NULL OR (category_confidence >= 0 AND category_confidence <= 1)')
        batch_op.create_check_constraint(op.f('ck_emails_match_confidence_range'), 'match_confidence IS NULL OR (match_confidence >= 0 AND match_confidence <= 1)')
        batch_op.create_check_constraint(op.f('ck_emails_unmatched_has_no_application'), "NOT (match_status = 'unmatched' AND application_id IS NOT NULL)")
        batch_op.create_check_constraint(op.f('ck_emails_recipients_json_array'), "(recipients IS NULL OR CASE WHEN json_valid(recipients) THEN json_type(recipients) = 'array' ELSE 0 END)")
        batch_op.create_check_constraint(op.f('ck_emails_label_ids_json_array'), "(label_ids IS NULL OR CASE WHEN json_valid(label_ids) THEN json_type(label_ids) = 'array' ELSE 0 END)")
        batch_op.create_check_constraint(op.f('ck_emails_attachments_json_array'), "(attachments IS NULL OR CASE WHEN json_valid(attachments) THEN json_type(attachments) = 'array' ELSE 0 END)")
        batch_op.create_check_constraint(op.f('ck_emails_extracted_json_object'), "(extracted IS NULL OR CASE WHEN json_valid(extracted) THEN json_type(extracted) = 'object' ELSE 0 END)")
        batch_op.create_check_constraint(op.f('ck_emails_security_flags_json_object'), "(security_flags IS NULL OR CASE WHEN json_valid(security_flags) THEN json_type(security_flags) = 'object' ELSE 0 END)")
        batch_op.create_check_constraint(op.f('ck_emails_tombstone_is_wiped'), "gmail_deleted_at IS NULL OR (sender = '' AND subject = '' AND has_attachments = 0 AND body_preview IS NULL AND sender_name IS NULL AND reply_to IS NULL AND recipients IS NULL AND label_ids IS NULL AND attachments IS NULL AND rfc_message_id IS NULL AND in_reply_to IS NULL AND references_header IS NULL AND category IS NULL AND category_confidence IS NULL AND classifier IS NULL AND interview_at IS NULL AND extracted IS NULL AND suggested_application_status IS NULL AND security_flags IS NULL AND match_reason IS NULL AND history_id IS NULL)")
        batch_op.create_index(batch_op.f('ix_emails_rfc_message_id'), ['rfc_message_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_emails_category'), ['category'], unique=False)
        batch_op.create_index(batch_op.f('ix_emails_interview_at'), ['interview_at'], unique=False)
        batch_op.create_index('ix_emails_application_id_received_at', ['application_id', 'received_at'], unique=False)

    op.create_table('email_drafts',
    sa.Column('email_id', sa.Uuid(), nullable=False),
    sa.Column('to_address', sa.String(length=320), nullable=False),
    sa.Column('subject', sa.String(length=998), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('origin', sa.String(length=10), server_default='template', nullable=False),
    sa.Column('status', sa.String(length=20), server_default='proposed', nullable=False),
    sa.Column('gmail_draft_id', sa.String(length=255), nullable=True),
    sa.Column('gmail_draft_message_id', sa.String(length=255), nullable=True),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("origin IN ('template', 'user', 'ai')", name=op.f('ck_email_drafts_origin_valid')),
    sa.CheckConstraint("status IN ('proposed', 'created_in_gmail', 'discarded')", name=op.f('ck_email_drafts_status_valid')),
    sa.CheckConstraint("status != 'created_in_gmail' OR (confirmed_at IS NOT NULL AND gmail_draft_id IS NOT NULL)", name=op.f('ck_email_drafts_created_requires_confirmation')),
    sa.ForeignKeyConstraint(['email_id'], ['emails.id'], name=op.f('fk_email_drafts_email_id_emails'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_email_drafts')),
    sa.UniqueConstraint('gmail_draft_id', name=op.f('uq_email_drafts_gmail_draft_id'))
    )
    with op.batch_alter_table('email_drafts', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_email_drafts_created_at'), ['created_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_email_drafts_email_id'), ['email_id'], unique=False)


def downgrade() -> None:
    # Children first: email_drafts references emails.
    with op.batch_alter_table('email_drafts', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_email_drafts_email_id'))
        batch_op.drop_index(batch_op.f('ix_email_drafts_created_at'))
    op.drop_table('email_drafts')

    with op.batch_alter_table('emails', schema=None) as batch_op:
        batch_op.drop_index('ix_emails_application_id_received_at')
        batch_op.drop_index(batch_op.f('ix_emails_interview_at'))
        batch_op.drop_index(batch_op.f('ix_emails_category'))
        batch_op.drop_index(batch_op.f('ix_emails_rfc_message_id'))
        batch_op.drop_constraint(op.f('ck_emails_tombstone_is_wiped'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_security_flags_json_object'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_extracted_json_object'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_attachments_json_array'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_label_ids_json_array'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_recipients_json_array'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_unmatched_has_no_application'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_match_confidence_range'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_category_confidence_range'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_match_status_valid'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_suggested_status_valid'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_classifier_valid'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_category_valid'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_direction_valid'), type_='check')
        batch_op.drop_constraint(batch_op.f('fk_emails_application_id_applications'), type_='foreignkey')
        for column in (
            'match_reason', 'match_confidence', 'match_status', 'application_id', 'security_flags',
            'suggested_application_status', 'extracted', 'interview_at', 'classifier',
            'category_confidence', 'category', 'synced_at', 'attachments', 'has_attachments',
            'label_ids', 'direction', 'recipients', 'reply_to', 'sender_name', 'gmail_deleted_at',
            'references_header', 'in_reply_to', 'rfc_message_id', 'history_id',
        ):
            batch_op.drop_column(column)

    with op.batch_alter_table('gmail_sync_runs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_gmail_sync_runs_status'))
        batch_op.drop_index(batch_op.f('ix_gmail_sync_runs_created_at'))
    op.drop_table('gmail_sync_runs')

    with op.batch_alter_table('gmail_accounts', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_gmail_accounts_created_at'))
    op.drop_table('gmail_accounts')
