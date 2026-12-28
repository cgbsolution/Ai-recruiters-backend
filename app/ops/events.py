"""
Work events: who did what on a position, recorded in the same transaction as
the change it records (work_events is append-only).

    candidate added to a job               -> sourced
    stage -> Client Submission             -> submitted (the person)
    stage -> Panel Round                   -> client_interview
    stage Offer-Made with an offer status  -> offered
    status -> Hired                        -> joined
    stage or status -> Rejected            -> rejected
    POST /ops/candidates/{id}/submitted    -> submitted (the person)
    decisions.submit_to_client             -> submitted (the Talent Agent)

The candidate kinds are written by an after_flush hook, so every path that
saves a candidate (manual add, resume upload, apply link, hire into another
job, the agent, scripts) is covered without touching each of them. Bulk
query.update() calls bypass the ORM; none of them change a stage or status.

Credit
------
* The signed-in person: app.auth.get_current_user marks the request's session
  with the user (credit_session). A person from another organization is never
  credited in this one.
* For a new candidate with no signed-in person (a background import), the
  person whose email is in Candidate.added_by.
* The Talent Agent (added_by "talent-agent", or decisions.submit_to_client):
  user_id NULL and source "agent". Agent work is reported on its own line and
  never added to a person's numbers.
* Otherwise nobody (user_id NULL, source "manual"), e.g. a candidate who
  applied through the job link.

"Offered" needs the offer status as well as the stage: hiring someone moves
their other applications in the organization to Offer-Made without making
them offers, and those must not count as offers.

dedupe_key makes each event happen once per candidate and job, so moving a
candidate back and forth between stages counts once. The backfill uses the
same keys, so history and live events never double count.

The first submission on a position also moves its card from New or Sourcing to
Submitted on the workboard. Only the first: if someone moves the card back to
look for more people, later submissions leave it where they put it.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session, attributes

from app.models.candidate import Candidate
from app.models.job import Job, JobStatus
from app.models.ops import WORK_EVENT_KINDS, JobOps, WorkEvent
from app.models.talent import AuditLog
from app.models.user import User
from app.ops.credit import session_actor

logger = logging.getLogger(__name__)

AGENT_ADDED_BY = "talent-agent"
SUBMISSION_STAGE = "Client Submission"  # Candidate.candidate_stage
OFFER_STATUSES = ("Offered", "Selected", "Hired")
_COLUMNS = ("organization_id", "job_id", "user_id", "candidate_id", "match_id", "kind", "occurred_at", "source",
            "dedupe_key", "created_at", "updated_at")


def dedupe_key(kind: str, *, job_id: int, candidate_id: Optional[int] = None, match_id=None) -> str:
    if match_id is not None:
        return f"{kind}:m:{match_id}"
    return f"{kind}:j{job_id}:c{candidate_id}"


def event_row(*, org_id: int, job_id: int, kind: str, user_id: Optional[int], source: str,
         candidate_id: Optional[int] = None, match_id=None, occurred_at: Optional[datetime] = None) -> dict:
    if kind not in WORK_EVENT_KINDS:
        raise ValueError(f"unknown work event kind {kind!r}")
    now = datetime.utcnow()
    return {
        "organization_id": org_id, "job_id": job_id, "user_id": user_id, "candidate_id": candidate_id,
        "match_id": match_id, "kind": kind, "occurred_at": occurred_at or now, "source": source,
        "dedupe_key": dedupe_key(kind, job_id=job_id, candidate_id=candidate_id, match_id=match_id),
        "created_at": now, "updated_at": now,
    }


def insert_rows(conn, rows: List[dict]) -> int:
    """Insert, skipping any dedupe_key already there. Returns rows inserted."""
    if not rows:
        return 0
    table = WorkEvent.__table__
    name = conn.dialect.name
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover - other dialects are not deployed
        raise RuntimeError(f"work events need PostgreSQL or SQLite, not {name}")
    inserted = 0
    for start in range(0, len(rows), 500):
        chunk = [{c: r.get(c) for c in _COLUMNS} for r in rows[start:start + 500]]
        # RETURNING counts what was really inserted (rowcount is not reliable for INSERT).
        stmt = insert(table).values(chunk).on_conflict_do_nothing(index_elements=["dedupe_key"]).returning(table.c.id)
        inserted += len(conn.execute(stmt).fetchall())
    return inserted


def record(db: Session, *, org_id: int, job_id: int, kind: str, user_id: Optional[int], source: str,
           candidate_id: Optional[int] = None, match_id=None, occurred_at: Optional[datetime] = None) -> bool:
    """Record one event in the caller's transaction. False if it was already recorded."""
    row = event_row(org_id=org_id, job_id=job_id, kind=kind, user_id=user_id, source=source,
               candidate_id=candidate_id, match_id=match_id, occurred_at=occurred_at)
    conn = db.connection()
    if kind == "submitted":
        move_card_on_first_submission(conn, [row])
    return insert_rows(conn, [row]) == 1


def move_card_on_first_submission(conn, rows: List[dict]) -> None:
    """Call before inserting `rows`: positions with no submission yet go to Submitted."""
    ops, ev = JobOps.__table__, WorkEvent.__table__
    for job_id, row in {r["job_id"]: r for r in rows if r["kind"] == "submitted"}.items():
        if conn.execute(sa.select(ev.c.id).where(ev.c.job_id == job_id, ev.c.kind == "submitted").limit(1)).first():
            continue
        old = conn.execute(sa.select(ops.c.board_stage).where(ops.c.job_id == job_id).with_for_update()).scalar()
        if old not in ("new", "sourcing"):
            continue
        now = datetime.utcnow()
        conn.execute(ops.update().where(ops.c.job_id == job_id)
                     .values(board_stage="submitted", version=ops.c.version + 1, updated_at=now))
        conn.execute(AuditLog.__table__.insert().values(
            at=now, organization_id=row["organization_id"], action="ops.job.moved", subject_type="job",
            subject_id=str(job_id), actor=f"user:{row['user_id']}" if row["user_id"] else "system",
            detail={"from": old, "to": "submitted", "via": "first submission"}))


def submitted_by_agent(db: Session, match) -> bool:
    """decisions.submit_to_client: the agent's submission, never a person's."""
    if match.organization_id is None:
        return False
    return record(db, org_id=match.organization_id, job_id=match.job_id, kind="submitted", user_id=None,
                  source="agent", match_id=match.id)


# ── The candidate hook ──────────────────────────────────────────────────────

def _value(v) -> Optional[str]:
    if v is None:
        return None
    return str(getattr(v, "value", v))


def _changed_to(obj, name: str) -> Optional[str]:
    """The new value when this flush changed attribute `name`, else None."""
    hist = attributes.get_history(obj, name)
    if not hist.added:
        return None
    new = _value(hist.added[0])
    old = _value(hist.deleted[0]) if hist.deleted else None
    return new if new != old else None


def _kinds(obj: Candidate, is_new: bool) -> List[str]:
    stage = _value(obj.candidate_stage)
    status = _value(obj.status)
    if is_new:
        stage_new, status_new = stage, status
        kinds = ["sourced"]
    else:
        stage_new, status_new = _changed_to(obj, "candidate_stage"), _changed_to(obj, "status")
        kinds = ["sourced"] if _changed_to(obj, "job_id") is not None else []
    if stage_new == SUBMISSION_STAGE:
        kinds.append("submitted")
    if stage_new == "Panel Round":
        kinds.append("client_interview")
    if (stage_new or status_new) and stage == "Offer-Made" and status in OFFER_STATUSES:
        kinds.append("offered")
    if status_new == "Hired":
        kinds.append("joined")
    if stage_new == "Rejected" or status_new == "Rejected":
        kinds.append("rejected")
    return kinds


_table_ready: Dict[str, bool] = {}


def _ready(conn) -> bool:
    """work_events exists (a deploy whose migration has not run yet must not
    break saving candidates). Checked once per database."""
    url = str(conn.engine.url)
    if url not in _table_ready:
        _table_ready[url] = sa.inspect(conn).has_table("work_events")
        if not _table_ready[url]:
            logger.warning("work_events table missing: run the migrations; work is not being recorded")
    return _table_ready[url]


@event.listens_for(Session, "after_flush")
def _reopen_card_with_its_job(session: Session, flush_context) -> None:
    """A job set back to Open is live again, so its card can't stay Closed."""
    ids = []
    for obj in session.dirty:
        if isinstance(obj, Job) and attributes.get_history(obj, "status").deleted and \
                _changed_to(obj, "status") == JobStatus.open.value:
            ids.append(obj.id)
    if not ids:
        return
    conn, ops = session.connection(), JobOps.__table__
    if _ready(conn):
        conn.execute(ops.update().where(ops.c.job_id.in_(ids), ops.c.board_stage == "closed")
                     .values(board_stage="new", version=ops.c.version + 1, updated_at=datetime.utcnow()))


@event.listens_for(Session, "after_flush")
def _record_candidate_events(session: Session, flush_context) -> None:
    pending: List[Tuple[Candidate, List[str], bool]] = []
    for obj in session.new:
        if isinstance(obj, Candidate) and obj.job_id is not None:
            pending.append((obj, _kinds(obj, True), True))
    for obj in session.dirty:
        if isinstance(obj, Candidate) and obj.job_id is not None and obj not in session.new:
            kinds = _kinds(obj, False)
            if kinds:
                pending.append((obj, kinds, False))
    if not pending:
        return
    conn = session.connection()
    if not _ready(conn):
        return

    job_ids = {obj.job_id for obj, _, _ in pending}
    orgs = dict(conn.execute(sa.select(Job.id, Job.organization_id).where(Job.id.in_(job_ids))).all())
    actor = session_actor(session)
    actor_org = (conn.execute(sa.select(User.organization_id).where(User.id == actor)).scalar()
                 if actor is not None else None)
    by_email: Dict[Tuple[int, str], Optional[int]] = {}

    def from_email(org_id: int, email: str) -> Optional[int]:
        k = (org_id, email)
        if k not in by_email:
            by_email[k] = conn.execute(
                sa.select(User.id).where(User.organization_id == org_id, sa.func.lower(User.email) == email)
            ).scalar()
        return by_email[k]

    rows: List[dict] = []
    for obj, kinds, is_new in pending:
        org_id = orgs.get(obj.job_id)
        if org_id is None:
            continue  # a job outside any organization has no Control Center
        person = actor if actor is not None and actor_org == org_id else None
        added_by = (obj.added_by or "").strip().lower()
        for kind in kinds:
            if kind == "sourced" and added_by == AGENT_ADDED_BY:
                user_id, source = None, "agent"
            elif kind == "sourced" and person is None and added_by:
                user_id, source = from_email(org_id, added_by), "manual"
            else:
                user_id, source = person, "manual"
            rows.append(event_row(org_id=org_id, job_id=obj.job_id, kind=kind, user_id=user_id, source=source,
                             candidate_id=obj.id))
    move_card_on_first_submission(conn, rows)
    insert_rows(conn, rows)
