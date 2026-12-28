"""In-app notifications

Revision ID: j5u0v1w2x3y4
Revises: i4t9u0v1w2x3
Create Date: 2026-12-28 12:00:00.000000

One new table (app/models/notification.py). Additive only, safe to run again.
"""
import sqlalchemy as sa
from alembic import op

from app.migration_helpers import create_index_if_missing, create_table_if_missing

revision = "j5u0v1w2x3y4"
down_revision = "i4t9u0v1w2x3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        "notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.String(600), nullable=False, server_default=""),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=True),
        sa.Column("read_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    create_index_if_missing("ix_notifications_organization_id", "notifications", ["organization_id"])
    create_index_if_missing("ix_notifications_job_id", "notifications", ["job_id"])
    create_index_if_missing("ix_notifications_user_read", "notifications", ["user_id", "read_at"])


def downgrade() -> None:
    op.drop_table("notifications")
