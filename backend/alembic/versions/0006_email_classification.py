"""email classification (J4)

Replaces the e-mail categories by the J4 taxonomy (job_offer, recruiter_response, interview_invitation,
rejection, newsletter, other), allows the ``manual`` classifier, and adds the three columns that make a
classification explainable: ``category_explanation``, ``category_indicators`` and ``classified_at``. The tombstone
CHECK now also requires them to be wiped.

Existing data is kept: rows carrying a category of the previous taxonomy are converted before the new CHECK
applies (interview -> interview_invitation, rejection -> rejection, request_for_information / follow_up /
application_confirmation -> recruiter_response, other -> other). Nothing in JobHunter wrote a category before J4, so
this normally touches no row. The downgrade restores the 0005 schema; categories that have no equivalent in the
old taxonomy (job_offer, newsletter) become ``other`` and the explanation columns are dropped.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10 10:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = '0006'
down_revision: str | None = '0005'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BASE_WIPED = (
    "body_preview", "sender_name", "reply_to", "recipients", "label_ids", "attachments", "rfc_message_id",
    "in_reply_to", "references_header", "category", "category_confidence", "classifier", "interview_at",
    "extracted", "suggested_application_status", "security_flags", "match_reason", "history_id",
)
_J4_WIPED = ("category_explanation", "category_indicators", "classified_at")


def _tombstone(columns: Sequence[str]) -> str:
    return ("gmail_deleted_at IS NULL OR (sender = '' AND subject = '' AND has_attachments = 0 AND "
            + " AND ".join(f"{c} IS NULL" for c in columns) + ")")


OLD_CATEGORY = ("category IS NULL OR category IN ('interview', 'rejection', 'request_for_information', "
                "'follow_up', 'application_confirmation', 'other')")
NEW_CATEGORY = ("category IS NULL OR category IN ('job_offer', 'recruiter_response', 'interview_invitation', "
                "'rejection', 'newsletter', 'other')")
OLD_CLASSIFIER = "classifier IS NULL OR classifier IN ('rules', 'ai')"
NEW_CLASSIFIER = "classifier IS NULL OR classifier IN ('rules', 'ai', 'manual')"
INDICATORS_ARRAY = ("(category_indicators IS NULL OR CASE WHEN json_valid(category_indicators) "
                    "THEN json_type(category_indicators) = 'array' ELSE 0 END)")


def _foreign_keys_off() -> None:
    """SQLite rebuilds ``emails`` (copy, DROP the original, rename). With foreign keys enforced, that DROP performs an
    implicit DELETE that cascades to ``email_drafts`` and would silently delete every draft. The pragma is ignored once a
    transaction is open, so it must be the very first statement; Alembic's connection is closed after the migration."""
    op.execute("PRAGMA foreign_keys=OFF")


def upgrade() -> None:
    _foreign_keys_off()
    # The category CHECK must be gone before the rows can take their new values (batch steps run when the block ends).
    with op.batch_alter_table('emails', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_emails_category_valid'), type_='check')
    op.execute("UPDATE emails SET category = CASE category "
               "WHEN 'interview' THEN 'interview_invitation' "
               "WHEN 'request_for_information' THEN 'recruiter_response' "
               "WHEN 'follow_up' THEN 'recruiter_response' "
               "WHEN 'application_confirmation' THEN 'recruiter_response' "
               "ELSE category END WHERE category IS NOT NULL")
    with op.batch_alter_table('emails', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_emails_tombstone_is_wiped'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_classifier_valid'), type_='check')
        batch_op.add_column(sa.Column('category_explanation', sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column('category_indicators', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('classified_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.create_check_constraint(op.f('ck_emails_category_valid'), NEW_CATEGORY)
        batch_op.create_check_constraint(op.f('ck_emails_classifier_valid'), NEW_CLASSIFIER)
        batch_op.create_check_constraint(op.f('ck_emails_category_indicators_json_array'), INDICATORS_ARRAY)
        batch_op.create_check_constraint(op.f('ck_emails_tombstone_is_wiped'), _tombstone(_BASE_WIPED + _J4_WIPED))


def downgrade() -> None:
    _foreign_keys_off()
    with op.batch_alter_table('emails', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_emails_category_valid'), type_='check')
    op.execute("UPDATE emails SET category = CASE category "
               "WHEN 'interview_invitation' THEN 'interview' "
               "WHEN 'recruiter_response' THEN 'follow_up' "
               "WHEN 'job_offer' THEN 'other' WHEN 'newsletter' THEN 'other' "
               "ELSE category END WHERE category IS NOT NULL")
    op.execute("UPDATE emails SET classifier = 'rules' WHERE classifier = 'manual'")
    with op.batch_alter_table('emails', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_emails_tombstone_is_wiped'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_category_indicators_json_array'), type_='check')
        batch_op.drop_constraint(op.f('ck_emails_classifier_valid'), type_='check')
        batch_op.drop_column('classified_at')
        batch_op.drop_column('category_indicators')
        batch_op.drop_column('category_explanation')
        batch_op.create_check_constraint(op.f('ck_emails_category_valid'), OLD_CATEGORY)
        batch_op.create_check_constraint(op.f('ck_emails_classifier_valid'), OLD_CLASSIFIER)
        batch_op.create_check_constraint(op.f('ck_emails_tombstone_is_wiped'), _tombstone(_BASE_WIPED))
