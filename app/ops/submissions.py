"""
The "submitted to client" step.

Two ways in, one result. "Mark submitted" in the position drawer moves the
candidate to the Client Submission stage; choosing that stage on the
Candidates page records the submission (app.ops.events). Either way there is
one `submitted` work event per candidate and job, credited to the person.
A candidate already past that stage keeps their stage.

Allowed: allocators, and the position's owner and supporters. While nobody is
on the position, anyone in the organization may use the stage.
"""

from __future__ import annotations

from typing import Dict, List, Optional

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.authz import authorize_candidate
from app.models.candidate import Candidate
from app.models.job import Job
from app.models.ops import WorkAssignment, WorkEvent
from app.models.user import User
from app.ops import events
from app.ops.access import ADMIN_ROLES, OpsCaller
from app.ops.board import iso
from app.refs import encode_ref
from app.talent.audit import audit


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def on_position(db: Session, job_id: int, user_id: int) -> bool:
    return db.query(WorkAssignment.id).filter(
        WorkAssignment.job_id == job_id, WorkAssignment.user_id == user_id,
        WorkAssignment.status == "active").first() is not None


def may_use_stage(db: Session, user: User, job_id: int) -> bool:
    """May this person put a candidate of the job in Client Submission?"""
    if user.role in ADMIN_ROLES or getattr(user, "can_allocate", False) or on_position(db, job_id, user.id):
        return True
    return db.query(WorkAssignment.id).filter(
        WorkAssignment.job_id == job_id, WorkAssignment.status == "active").first() is None


def _submissions(db: Session, org_id: int, job_id: int) -> Dict[int, WorkEvent]:
    rows = (db.query(WorkEvent).filter(WorkEvent.organization_id == org_id, WorkEvent.job_id == job_id,
                                       WorkEvent.kind == "submitted", WorkEvent.candidate_id.isnot(None))
            .order_by(WorkEvent.occurred_at).all())
    out: Dict[int, WorkEvent] = {}
    for r in rows:
        out.setdefault(r.candidate_id, r)
    return out


def job_candidates(db: Session, caller: OpsCaller, job: Job) -> dict:
    """The position's candidates with whether and when each was submitted."""
    rows: List[Candidate] = (db.query(Candidate).filter(Candidate.job_id == job.id)
                             .order_by(Candidate.created_at.desc(), Candidate.id.desc()).limit(500).all())
    subs = _submissions(db, caller.org_id, job.id)
    user_ids = {e.user_id for e in subs.values() if e.user_id}
    names = dict(db.query(User.id, User.name).filter(User.id.in_(user_ids or {0})).all())
    may_submit = caller.can_allocate or on_position(db, job.id, caller.user_id)
    return {
        "can_mark_submitted": may_submit,
        "candidates": [{
            "ref": encode_ref("candidate", c.id),
            "code": c.candidate_code,
            "name": c.name,
            "stage": c.candidate_stage,
            "status": c.status.value if hasattr(c.status, "value") else c.status,
            "added_at": iso(c.created_at),
            "submitted": None if c.id not in subs else {
                "at": iso(subs[c.id].occurred_at),
                "by": names.get(subs[c.id].user_id) if subs[c.id].user_id else None,
            },
        } for c in rows],
    }


def mark_submitted(db: Session, caller: OpsCaller, candidate_id: int) -> dict:
    cand = authorize_candidate(db, candidate_id, caller.user)
    job = db.get(Job, cand.job_id) if cand.job_id is not None else None
    if job is None or job.organization_id != caller.org_id:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if not (caller.can_allocate or on_position(db, job.id, caller.user_id)):
        raise _err(403, "not_on_position", "Only the position's owner, its supporters and allocators can do this.")
    new = events.record(db, org_id=caller.org_id, job_id=job.id, kind="submitted", user_id=caller.user_id,
                        source="manual", candidate_id=cand.id)
    if cand.candidate_stage in (None, "", "Candidates", "AI Round"):
        cand.candidate_stage = events.SUBMISSION_STAGE
    if new:
        audit(db, actor=caller.actor, action="ops.candidate.submitted", subject_type="candidate",
              subject_id=cand.id, organization_id=caller.org_id, detail={"job_id": job.id})
    db.commit()
    first = _submissions(db, caller.org_id, job.id).get(cand.id)
    by: Optional[str] = None
    if first is not None and first.user_id:
        by = db.query(User.name).filter(User.id == first.user_id).scalar()
    return {
        "ref": encode_ref("candidate", cand.id),
        "recorded": new,
        "submitted": {"at": iso(first.occurred_at), "by": by} if first is not None else None,
        "submitted_this_week": _week_count(db, caller, job.id),
    }


def _week_count(db: Session, caller: OpsCaller, job_id: int) -> int:
    from app.ops import capacity

    start, end = capacity.week_of(capacity.org_today(db, caller.org_id))
    lo, hi = capacity.local_day_bounds_utc(db, caller.org_id, start, end)
    return int(db.query(sa.func.count(WorkEvent.id)).filter(
        WorkEvent.organization_id == caller.org_id, WorkEvent.job_id == job_id, WorkEvent.kind == "submitted",
        WorkEvent.user_id.isnot(None), WorkEvent.occurred_at >= lo, WorkEvent.occurred_at < hi).scalar() or 0)
