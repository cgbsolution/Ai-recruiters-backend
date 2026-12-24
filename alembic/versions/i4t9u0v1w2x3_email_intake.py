"""Email intake: connected mailboxes, messages read, requirements found

Revision ID: i4t9u0v1w2x3
Revises: h3s8t9u0v1w2
Create Date: 2026-12-24 15:00:00.000000

Three new tables (app/models/intake.py). Additive only, safe to run again.
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.migration_helpers import create_index_if_missing, create_table_if_missing

revision = "i4t9u0v1w2x3"
down_revision = "h3s8t9u0v1w2"
branch_labels = None
depends_on = None


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _base():
    return (
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def upgrade() -> None:
    create_table_if_missing(
        "intake_mailboxes", *_base(),
        sa.Column("provider", sa.String(20), nullable=False, server_default="google"),
        sa.Column("address", sa.String(320), nullable=False),
        sa.Column("refresh_token_enc", sa.Text(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False, server_default="active"),
        sa.Column("last_error", sa.String(500), nullable=True),
        sa.Column("connected_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("connected_at", sa.DateTime(), nullable=False),
        sa.Column("cursor_at", sa.DateTime(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
        sa.Column("sync_started_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("organization_id", "address", name="uq_intake_mailboxes_org_address"),
    )
    create_index_if_missing("ix_intake_mailboxes_organization_id", "intake_mailboxes", ["organization_id"])
    create_table_if_missing(
        "intake_messages", *_base(),
        sa.Column("mailbox_id", sa.Integer(), sa.ForeignKey("intake_mailboxes.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("gmail_id", sa.String(64), nullable=False),
        sa.Column("thread_id", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("read_as_new", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("from_address", sa.String(320), nullable=True),
        sa.Column("from_name", sa.String(200), nullable=True),
        sa.Column("original_from", sa.String(320), nullable=True),
        sa.Column("sender_verified", sa.Boolean(), nullable=True),
        sa.Column("subject", sa.String(500), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=True),
        sa.Column("body_text", sa.Text(), nullable=True),
        sa.Column("attachments", _json(), nullable=True),
        sa.Column("handled_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("mailbox_id", "gmail_id", name="uq_intake_messages_mailbox_gmail"),
    )
    create_index_if_missing("ix_intake_messages_organization_id", "intake_messages", ["organization_id"])
    create_index_if_missing("ix_intake_messages_mailbox_thread", "intake_messages", ["mailbox_id", "thread_id"])
    create_index_if_missing("ix_intake_messages_mailbox_outcome", "intake_messages", ["mailbox_id", "outcome"])
    create_table_if_missing(
        "intake_requirements", *_base(),
        sa.Column("message_id", sa.Integer(), sa.ForeignKey("intake_messages.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="review"),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="SET NULL"), nullable=True),
        sa.Column("client_source", sa.String(10), nullable=True),
        sa.Column("extracted", _json(), nullable=False),
        sa.Column("missing", _json(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("reject_reason", sa.String(300), nullable=True),
    )
    create_index_if_missing("ix_intake_requirements_organization_id", "intake_requirements", ["organization_id"])
    create_index_if_missing("ix_intake_requirements_message_id", "intake_requirements", ["message_id"])
    create_index_if_missing("ix_intake_requirements_org_status", "intake_requirements", ["organization_id", "status"])


def downgrade() -> None:
    from alembic import op

    from app.migration_helpers import has_table

    for table in ("intake_requirements", "intake_messages", "intake_mailboxes"):
        if has_table(table):
            op.drop_table(table)
