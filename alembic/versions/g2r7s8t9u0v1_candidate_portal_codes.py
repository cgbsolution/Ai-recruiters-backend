"""Candidate portal sign-in codes

Revision ID: g2r7s8t9u0v1
Revises: f1q6r7s8t9u0
Create Date: 2026-12-04 12:00:00.000000

Candidates sign in to their own dashboard with a one-time code emailed to the
address they applied with (no account, no password). This table holds the
keyed hash of each code, its expiry and how many tries were made on it.

Additive only: safe on a live database, and safe to run again.
"""
import sqlalchemy as sa

from app.migration_helpers import create_index_if_missing, create_table_if_missing

revision = "g2r7s8t9u0v1"
down_revision = "f1q6r7s8t9u0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        "candidate_portal_codes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    create_index_if_missing("ix_candidate_portal_codes_id", "candidate_portal_codes", ["id"])
    create_index_if_missing("ix_candidate_portal_codes_email", "candidate_portal_codes", ["email"])


def downgrade() -> None:
    from alembic import op

    op.drop_table("candidate_portal_codes")
