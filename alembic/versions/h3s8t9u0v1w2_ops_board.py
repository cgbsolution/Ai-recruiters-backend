"""Operations Control Center: clients, job_ops, assignments, plan, team, work events

Revision ID: h3s8t9u0v1w2
Revises: g2r7s8t9u0v1
Create Date: 2026-12-22 12:00:00.000000

The workboard's tables (see app/models/ops.py) and users.can_allocate.
Email-intake tables come in a later revision.

Additive only: safe on a live database, and safe to run again. No existing
row is changed; job_ops rows for existing jobs are created on demand by the
board (app.ops.board.ensure_job_ops) and by the backfill.
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.migration_helpers import (
    add_column_if_missing,
    create_index_if_missing,
    create_table_if_missing,
)

revision = "h3s8t9u0v1w2"
down_revision = "g2r7s8t9u0v1"
branch_labels = None
depends_on = None


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _org():
    return sa.Column("organization_id", sa.Integer(), sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                     nullable=False)


def _stamps():
    return (
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def upgrade() -> None:
    add_column_if_missing(
        "users", sa.Column("can_allocate", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    create_table_if_missing(
        "clients",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("email_domains", _json(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("first_profiles_sla_hours", sa.Integer(), nullable=False, server_default="48"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        *_stamps(),
    )
    create_index_if_missing("ix_clients_organization_id", "clients", ["organization_id"])
    create_index_if_missing(
        "uq_clients_org_lower_name", "clients", ["organization_id", sa.text("lower(name)")], unique=True,
    )

    create_table_if_missing(
        "job_ops",
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        _org(),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="SET NULL"), nullable=True),
        sa.Column("requirement_id", sa.Integer(), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("board_stage", sa.String(16), nullable=False, server_default="new"),
        sa.Column("board_rank", sa.String(64), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=True),
        sa.Column("first_profiles_due_at", sa.DateTime(), nullable=True),
        sa.Column("target_close_date", sa.Date(), nullable=True),
        sa.Column("expected_fee", sa.Float(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        *_stamps(),
    )
    create_index_if_missing("ix_job_ops_organization_id", "job_ops", ["organization_id"])
    create_index_if_missing("ix_job_ops_client_id", "job_ops", ["client_id"])
    create_index_if_missing("ix_job_ops_org_stage", "job_ops", ["organization_id", "board_stage"])

    create_table_if_missing(
        "work_assignments",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("target_submissions", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(10), nullable=False, server_default="active"),
        sa.Column("assigned_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("assigned_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("reason", sa.String(200), nullable=True),
        *_stamps(),
    )
    create_index_if_missing("ix_work_assignments_organization_id", "work_assignments", ["organization_id"])
    create_index_if_missing("ix_work_assignments_job_id", "work_assignments", ["job_id"])
    create_index_if_missing("ix_work_assignments_user_status", "work_assignments", ["user_id", "status"])
    create_index_if_missing(
        "uq_work_assignments_active_owner", "work_assignments", ["job_id"], unique=True,
        postgresql_where=sa.text("status = 'active' AND role = 'owner'"),
    )
    create_index_if_missing(
        "uq_work_assignments_active_person", "work_assignments", ["job_id", "user_id"], unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    create_table_if_missing(
        "work_plan_blocks",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column("assignment_id", sa.Integer(), sa.ForeignKey("work_assignments.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("work_date", sa.Date(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("activity", sa.String(16), nullable=False),
        sa.Column("note", sa.String(300), nullable=True),
        *_stamps(),
        sa.UniqueConstraint("assignment_id", "work_date", "activity",
                            name="uq_work_plan_blocks_assignment_day_activity"),
    )
    create_index_if_missing("ix_work_plan_blocks_organization_id", "work_plan_blocks", ["organization_id"])
    create_index_if_missing("ix_work_plan_blocks_assignment_id", "work_plan_blocks", ["assignment_id"])
    create_index_if_missing("ix_work_plan_blocks_work_date", "work_plan_blocks", ["work_date"])

    create_table_if_missing(
        "recruiter_profiles",
        sa.Column("id", sa.Integer(), primary_key=True),
        _org(),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
                  unique=True),
        sa.Column("weekly_minutes", sa.Integer(), nullable=False, server_default="2400"),
        sa.Column("skills", _json(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("leave", _json(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("is_allocatable", sa.Boolean(), nullable=False, server_default=sa.true()),
        *_stamps(),
    )
    create_index_if_missing("ix_recruiter_profiles_organization_id", "recruiter_profiles", ["organization_id"])

    create_table_if_missing(
        "work_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        _org(),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("candidate_id", sa.Integer(), sa.ForeignKey("candidates.id", ondelete="SET NULL"), nullable=True),
        sa.Column("match_id", sa.Uuid(), sa.ForeignKey("job_matches.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("dedupe_key", sa.String(160), nullable=False, unique=True),
        *_stamps(),
    )
    create_index_if_missing("ix_work_events_organization_id", "work_events", ["organization_id"])
    create_index_if_missing("ix_work_events_job_id", "work_events", ["job_id"])
    create_index_if_missing("ix_work_events_candidate_id", "work_events", ["candidate_id"])
    create_index_if_missing("ix_work_events_org_kind_time", "work_events", ["organization_id", "kind", "occurred_at"])
    create_index_if_missing("ix_work_events_org_user_time", "work_events", ["organization_id", "user_id", "occurred_at"])


def downgrade() -> None:
    from alembic import op

    from app.migration_helpers import has_column, has_table

    for table in ("work_events", "work_plan_blocks", "work_assignments", "job_ops", "recruiter_profiles", "clients"):
        if has_table(table):
            op.drop_table(table)
    if has_column("users", "can_allocate"):
        op.drop_column("users", "can_allocate")
