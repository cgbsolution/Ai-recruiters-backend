"""
Operations Control Center tables (app.ops, app.routers.ops).

The workboard sits beside the existing job tables and never replaces them:

* `job_ops` is one row per job holding what the resourcing desk tracks
  (client, priority, board column and position, due dates). Its `version`
  column makes every board write a compare-and-swap, so two people moving the
  same card cannot silently overwrite each other.
* `work_assignments` says who owns a position and who supports it. The
  database itself allows at most one active owner per job.
* `work_plan_blocks` are planned minutes per assignment per day.
* `recruiter_profiles` hold capacity, skills and leave for allocation.
* `work_events` is the append-only record of who did what (sourced,
  submitted, interviewed, offered ...). `dedupe_key` makes every writer
  idempotent, so moving a card back and forth counts once.

Every table carries organization_id (ON DELETE CASCADE) so queries can be
scoped to the caller's tenant. Times are naive UTC like the rest of the schema.
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.database import Base

JsonB = JSON().with_variant(JSONB(), "postgresql")

BOARD_STAGES = ("new", "sourcing", "submitted", "interview", "offer", "closed", "on_hold")
ASSIGNMENT_ROLES = ("owner", "support")
PLAN_ACTIVITIES = ("sourcing", "screening", "submission", "follow_up")
WORK_EVENT_KINDS = ("sourced", "screened", "submitted", "client_interview", "offered", "joined", "rejected")
WORK_EVENT_SOURCES = ("manual", "agent", "backfill")


def _org_fk():
    return Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)


def _created():
    return Column(DateTime, default=datetime.utcnow, nullable=False, server_default=func.now())


def _updated():
    return Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False,
                  server_default=func.now())


class Client(Base):
    """A company the desk recruits for. `email_domains` lets intake match a
    sender to a client; free-mail domains are refused when saving."""

    __tablename__ = "clients"

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    name = Column(String(200), nullable=False)
    email_domains = Column(JsonB, nullable=False, default=list)
    priority = Column(Integer, nullable=False, default=2, server_default="2")  # 1 high · 2 normal · 3 low
    first_profiles_sla_hours = Column(Integer, nullable=False, default=48, server_default="48")
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at = _created()
    updated_at = _updated()


Index("uq_clients_org_lower_name", Client.organization_id, func.lower(Client.name), unique=True)


class JobOps(Base):
    """The desk's view of one job. Every write bumps `version`."""

    __tablename__ = "job_ops"
    __table_args__ = (Index("ix_job_ops_org_stage", "organization_id", "board_stage"),)

    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    organization_id = _org_fk()
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True)
    # The intake requirement that created the job (email intake, phase 3).
    requirement_id = Column(Integer, nullable=True)
    priority = Column(Integer, nullable=False, default=2, server_default="2")
    board_stage = Column(String(16), nullable=False, default="new", server_default="new")
    # Fractional index (app.ops.ranking): cards sort by this string within a column.
    board_rank = Column(String(64), nullable=False)
    received_at = Column(DateTime, nullable=True)
    first_profiles_due_at = Column(DateTime, nullable=True)
    target_close_date = Column(Date, nullable=True)
    expected_fee = Column(Float, nullable=True)  # admins only
    version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = _created()
    updated_at = _updated()


class WorkAssignment(Base):
    __tablename__ = "work_assignments"
    __table_args__ = (
        # At most one active owner per position, enforced by the database.
        Index("uq_work_assignments_active_owner", "job_id", unique=True,
              postgresql_where=text("status = 'active' AND role = 'owner'"),
              sqlite_where=text("status = 'active' AND role = 'owner'")),
        # A person holds at most one active assignment on a position.
        Index("uq_work_assignments_active_person", "job_id", "user_id", unique=True,
              postgresql_where=text("status = 'active'"),
              sqlite_where=text("status = 'active'")),
        Index("ix_work_assignments_user_status", "user_id", "status"),
    )

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(10), nullable=False)  # owner | support
    target_submissions = Column(Integer, nullable=True)  # per week
    status = Column(String(10), nullable=False, default="active", server_default="active")  # active | released
    assigned_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assigned_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    released_at = Column(DateTime, nullable=True)
    reason = Column(String(200), nullable=True)
    created_at = _created()
    updated_at = _updated()


class WorkPlanBlock(Base):
    __tablename__ = "work_plan_blocks"
    __table_args__ = (
        UniqueConstraint("assignment_id", "work_date", "activity", name="uq_work_plan_blocks_assignment_day_activity"),
    )

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    assignment_id = Column(Integer, ForeignKey("work_assignments.id", ondelete="CASCADE"), nullable=False,
                           index=True)
    work_date = Column(Date, nullable=False, index=True)
    minutes = Column(Integer, nullable=False)
    activity = Column(String(16), nullable=False)  # sourcing | screening | submission | follow_up
    note = Column(String(300), nullable=True)
    created_at = _created()
    updated_at = _updated()


class RecruiterProfile(Base):
    """Allocation data for one person. Work data only: capacity, skills and
    leave. Nothing personal is stored or used for scoring."""

    __tablename__ = "recruiter_profiles"

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    weekly_minutes = Column(Integer, nullable=False, default=2400, server_default="2400")
    skills = Column(JsonB, nullable=False, default=list)
    leave = Column(JsonB, nullable=False, default=list)  # [{"start": "2026-12-24", "end": "2026-12-26"}]
    is_allocatable = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at = _created()
    updated_at = _updated()


class WorkEvent(Base):
    """Append-only. `user_id` NULL with source "agent" is the Talent Agent's
    work, which is reported on its own line and never credited to a person."""

    __tablename__ = "work_events"
    __table_args__ = (
        Index("ix_work_events_org_kind_time", "organization_id", "kind", "occurred_at"),
        Index("ix_work_events_org_user_time", "organization_id", "user_id", "occurred_at"),
    )

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    organization_id = _org_fk()
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id", ondelete="SET NULL"), nullable=True, index=True)
    match_id = Column(Uuid, ForeignKey("job_matches.id", ondelete="SET NULL"), nullable=True)
    kind = Column(String(20), nullable=False)
    occurred_at = Column(DateTime, nullable=False)
    source = Column(String(10), nullable=False)  # manual | agent | backfill
    dedupe_key = Column(String(160), nullable=False, unique=True)
    created_at = _created()
    updated_at = _updated()
