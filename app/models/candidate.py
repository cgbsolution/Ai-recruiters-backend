import enum
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Session, attributes

from app.database import Base


class CandidateStatus(str, enum.Enum):
    applied = "Applied"
    interview = "Interview"
    offered = "Offered"
    selected = "Selected"
    hired = "Hired"
    rejected = "Rejected"


class Candidate(Base):
    __tablename__ = "candidates"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    role = Column(String(255), nullable=True)
    email = Column(String(255), nullable=False, index=True)
    phone = Column(String(50), nullable=True)
    location = Column(String(255), nullable=True)
    status = Column(Enum(CandidateStatus), default=CandidateStatus.applied, index=True)
    image = Column(String(500), nullable=True)
    resume_path = Column(String(500), nullable=True)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=True, index=True)
    applied_date = Column(DateTime, default=datetime.utcnow)
    pre_interview_responses = Column(Text, nullable=True)

    # ── Resume Fit Score ─────────────────────────────────────────────────────
    resume_fit_score = Column(String(20), nullable=True)      # "low" | "medium" | "high"
    fit_score_reasoning = Column(Text, nullable=True)         # JSON: {summary, skills_match, exp_match, ...}
    fit_score_details = Column(Text, nullable=True)           # JSON: detailed breakdown points

    # ── Stage Tracking ───────────────────────────────────────────────────────
    # "Candidates" | "AI Round" | "Client Submission" | "Panel Round" | "Offer-Made" | "Rejected"
    candidate_stage = Column(String(50), nullable=True, default="Candidates")

    # ── Interview Scheduling ─────────────────────────────────────────────────
    # "New" | "Scheduled" | "Completed" | "Cancelled" | "Ended by Candidate"
    # "Disconnected – Network Issue" | "Candidate Terminated Prematurely"
    # "Terminated – Cheating Detected"
    interview_status = Column(String(60), nullable=True, default="New")
    interview_date = Column(DateTime, nullable=True)
    interview_timezone = Column(String(100), nullable=True)
    interview_link = Column(String(500), nullable=True)
    # Secret for the candidate's personal interview link (?invite=…). NULL for
    # candidates scheduled before personal links existed — see app.invites.
    invite_token = Column(String(64), nullable=True, unique=True, index=True)
    allow_candidate_reschedule = Column(Boolean, nullable=True, default=False)
    allow_joining_early = Column(Boolean, nullable=True, default=False)
    # "scheduled_time" | "anytime"
    joining_flexibility = Column(String(30), nullable=True, default="anytime")
    schedule_email_template = Column(Text, nullable=True)    # JSON with subject + body overrides

    # ── Post-Interview Scores ────────────────────────────────────────────────
    score = Column(Float, nullable=True)
    trust_score = Column(Float, nullable=True)
    grammar_score = Column(Float, nullable=True)
    confidence_score = Column(Float, nullable=True)
    clarity_score = Column(Float, nullable=True)
    pronunciation_score = Column(Float, nullable=True)
    enthusiasm_score = Column(Float, nullable=True)
    conciseness_score = Column(Float, nullable=True)
    ai_cheating_score = Column(Float, nullable=True)

    # ── Recording ────────────────────────────────────────────────────────────
    recording_link = Column(String(500), nullable=True)
    video_duration = Column(String(50), nullable=True)

    # ── Resume Metadata Link ──────────────────────────────────────────────────
    resume_metadata_id = Column(Integer, ForeignKey("resume_metadata.id"), nullable=True, index=True)
    parsing_status = Column(String(20), nullable=True, default=None)  # "pending"|"processing"|"completed"|"failed"
    parsing_error = Column(Text, nullable=True)  # stores actual exception message on failure

    # ── Contact History ──────────────────────────────────────────────────────
    mail_contact_history = Column(Boolean, nullable=True, default=False)

    # ── Added By (email of the user who added this candidate) ────────────
    added_by = Column(String(255), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # ── Candidate ID (shown as CAND-00042) ─────────────────────────────────
    # Numbered per tenant: each organization counts 1, 2, 3… on its own, and a
    # number is never handed out twice — not after a delete, not to the same
    # person applying for a second job. Set automatically on insert (see
    # _number_candidates below); never write these by hand.
    candidate_seq = Column(Integer, nullable=True)
    # The organization the number was issued in (NULL = a candidate with no
    # tenant: no job, or a job without an organization).
    candidate_seq_org_id = Column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint('email', 'job_id', name='uq_candidate_email_job'),
        Index(
            "uq_candidates_seq_per_org",
            func.coalesce(candidate_seq_org_id, 0),
            candidate_seq,
            unique=True,
        ),
    )

    @property
    def candidate_code(self) -> Optional[str]:
        return format_candidate_code(self.candidate_seq)


CANDIDATE_CODE_PREFIX = "CAND-"


def format_candidate_code(seq: Optional[int]) -> Optional[str]:
    """CAND-00042. Widens past 99999 rather than wrapping."""
    return f"{CANDIDATE_CODE_PREFIX}{seq:05d}" if seq is not None else None


def parse_candidate_code(value: Optional[str]) -> Optional[int]:
    """The number in "CAND-00042" / "cand-42" / "00042", else None."""
    raw = (value or "").strip().upper()
    if raw.startswith(CANDIDATE_CODE_PREFIX):
        raw = raw[len(CANDIDATE_CODE_PREFIX):]
    return int(raw) if raw.isdigit() and 0 < len(raw) <= 9 else None


class CandidateCodeCounter(Base):
    """Last candidate number issued per tenant. Only ever goes up, so a deleted
    candidate's number is never issued again. scope_id = organization id, or 0
    for candidates that belong to no tenant."""
    __tablename__ = "candidate_code_counters"

    scope_id = Column(Integer, primary_key=True, autoincrement=False)
    last_number = Column(Integer, nullable=False)


# Atomic: concurrent inserts in one tenant queue on this row (released when
# their transaction ends) and each gets the next number. The first number in a
# scope starts after any number already used there, so a lost counter row can
# never make it repeat one. Same SQL on Postgres and SQLite (the unit tests).
_NEXT_NUMBER = text(
    """
    INSERT INTO candidate_code_counters (scope_id, last_number)
    SELECT :scope, COALESCE(MAX(candidate_seq), 0) + 1
      FROM candidates
     WHERE COALESCE(candidate_seq_org_id, 0) = :scope
    ON CONFLICT (scope_id)
    DO UPDATE SET last_number = candidate_code_counters.last_number + 1
    RETURNING last_number
    """
)


def _tenant_of(connection, job_id: Optional[int]) -> Optional[int]:
    """A candidate's tenant is its job's organization (same rule as app.authz)."""
    if job_id is None:
        return None
    return connection.execute(
        text("SELECT organization_id FROM jobs WHERE id = :j"), {"j": job_id}
    ).scalar()


def assign_candidate_number(session: Session, candidate: "Candidate") -> None:
    """Give `candidate` a number in its tenant unless it already has one there."""
    connection = session.connection()
    org_id = _tenant_of(connection, candidate.job_id)
    if candidate.candidate_seq is not None and candidate.candidate_seq_org_id == org_id:
        return
    candidate.candidate_seq = connection.execute(_NEXT_NUMBER, {"scope": org_id or 0}).scalar_one()
    candidate.candidate_seq_org_id = org_id


@event.listens_for(Session, "before_flush")
def _number_candidates(session, flush_context, instances):
    """Every path that saves a candidate (manual add, resume upload, apply link,
    hire into another job, talent agent, scripts) goes through a flush, so the
    number is set here once instead of in each of them. A candidate moved to a
    job in ANOTHER tenant gets a new number from that tenant; a move within the
    tenant keeps its number."""
    moved = [
        obj
        for obj in session.dirty
        if isinstance(obj, Candidate)
        and (obj.candidate_seq is None or attributes.get_history(obj, "job_id").has_changes())
    ]
    # New rows in the order they were added, so a batch is numbered in order.
    added = sorted(
        (obj for obj in session.new if isinstance(obj, Candidate)),
        key=lambda obj: attributes.instance_state(obj).insert_order or 0,
    )
    for candidate in sorted(moved, key=lambda c: c.id or 0) + added:
        assign_candidate_number(session, candidate)


def number_unnumbered(session: Session, candidates) -> None:
    """Self-heal for rows saved without a number (for example by an instance
    still running the old code during a deploy). Cheap when all are numbered."""
    missing = {
        c.id: c
        for c in candidates
        if isinstance(c, Candidate) and c.id is not None and c.candidate_seq is None
    }
    if not missing:
        return
    # Numbered in a session of its own, so a failure here can't roll back or
    # expire the caller's rows (get_candidates builds its response from
    # candidate.__dict__, which is empty on an expired instance).
    numbered = {}
    try:
        with Session(bind=session.get_bind()) as side:
            rows = (
                side.query(Candidate)
                .filter(Candidate.id.in_(list(missing)), Candidate.candidate_seq.is_(None))
                .order_by(Candidate.id)
                .all()
            )
            for row in rows:
                assign_candidate_number(side, row)
                numbered[row.id] = (row.candidate_seq, row.candidate_seq_org_id)
            side.commit()
    except Exception:  # a read must never fail over this; the next read retries
        logging.getLogger(__name__).exception("numbering unnumbered candidates failed")
        return
    for cid, (seq, org_id) in numbered.items():
        attributes.set_committed_value(missing[cid], "candidate_seq", seq)
        attributes.set_committed_value(missing[cid], "candidate_seq_org_id", org_id)


class EmailLog(Base):
    """Tracks every email sent to a candidate."""
    __tablename__ = "email_logs"

    id = Column(Integer, primary_key=True, index=True)
    # ON DELETE CASCADE: an email log is meaningless once its candidate is gone,
    # and without it every DELETE /candidates/{id} for a candidate who was ever
    # emailed fails with a ForeignKeyViolation.
    candidate_id = Column(
        Integer, ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subject = Column(String(500), nullable=False)
    triggered_by = Column(String(100), nullable=True, default="SYSTEM")  # "SYSTEM" | user email
    trigger_event = Column(String(100), nullable=True)  # "schedule" | "reschedule" | "cancel" | "candidate-end" | "drop" | "complete"
    sent_at = Column(DateTime, default=datetime.utcnow)
    status = Column(String(20), nullable=True, default="sent")  # "sent" | "failed"
