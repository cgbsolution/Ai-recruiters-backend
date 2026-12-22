"""
Backfill the Control Center from what happened before it existed.

* a job_ops row for every job (unassigned: owners are never guessed),
* a `sourced` work event for every candidate on a job, credited to the person
  whose email is in Candidate.added_by (the Talent Agent for "talent-agent",
  nobody when the email is not a member of the organization or is missing),
* a `submitted` work event for every approved Talent Agent submission
  (talent_approvals kind "submit"), credited to the agent.

It uses the same dedupe keys as live recording (app.ops.events), so it can be
run any number of times, and after go-live, without counting anything twice:
a second run changes nothing.

    python -m app.ops.backfill            # every organization
    python -m app.ops.backfill --org 12   # one organization
"""

from __future__ import annotations

import argparse
from datetime import datetime
from typing import Dict, Iterable, List, Optional

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models.candidate import Candidate
from app.models.job import Job
from app.models.talent import JobMatch, TalentApproval
from app.models.user import User
from app.ops import events
from app.ops.board import ensure_job_ops

BATCH = 1000


def _orgs(db: Session, org_id: Optional[int]) -> List[int]:
    if org_id is not None:
        return [org_id]
    return [o for (o,) in db.query(Job.organization_id).filter(Job.organization_id.isnot(None)).distinct()]


def _emails(db: Session, org_id: int) -> Dict[str, int]:
    return {(email or "").strip().lower(): uid for uid, email in
            db.query(User.id, User.email).filter(User.organization_id == org_id)}


def _sourced(db: Session, org_id: int) -> int:
    emails = _emails(db, org_id)
    q = (db.query(Candidate.id, Candidate.job_id, Candidate.added_by, Candidate.created_at, Candidate.applied_date)
         .join(Job, Job.id == Candidate.job_id)
         .filter(Job.organization_id == org_id)
         .order_by(Candidate.id))
    inserted, rows = 0, []
    for cid, job_id, added_by, created_at, applied in q.all():
        who = (added_by or "").strip().lower()
        if who == events.AGENT_ADDED_BY:
            user_id, source = None, "agent"
        else:
            user_id, source = emails.get(who) if who else None, "backfill"
        rows.append(events.event_row(org_id=org_id, job_id=job_id, kind="sourced", user_id=user_id, source=source,
                                candidate_id=cid, occurred_at=created_at or applied or datetime.utcnow()))
        if len(rows) >= BATCH:
            inserted += events.insert_rows(db.connection(), rows)
            rows = []
    inserted += events.insert_rows(db.connection(), rows)
    return inserted


def _submitted(db: Session, org_id: int) -> int:
    q = (db.query(TalentApproval.match_id, TalentApproval.decided_at, TalentApproval.requested_at,
                  sa.func.coalesce(TalentApproval.job_id, JobMatch.job_id))
         .join(JobMatch, JobMatch.id == TalentApproval.match_id)
         .filter(TalentApproval.organization_id == org_id, TalentApproval.kind == "submit",
                 TalentApproval.status == "approved")
         .order_by(TalentApproval.requested_at))
    rows = [events.event_row(org_id=org_id, job_id=job_id, kind="submitted", user_id=None, source="agent",
                        match_id=match_id, occurred_at=decided or requested or datetime.utcnow())
            for match_id, decided, requested, job_id in q.all() if job_id is not None]
    return events.insert_rows(db.connection(), rows)


def run(db: Session, org_id: Optional[int] = None) -> Dict[str, int]:
    """Backfill one organization or all of them, in the caller's transaction
    (the caller commits). Returns what was added."""
    out = {"organizations": 0, "job_ops": 0, "sourced": 0, "submitted": 0}
    for org in _orgs(db, org_id):
        out["organizations"] += 1
        out["job_ops"] += ensure_job_ops(db, org)
        db.flush()
        out["sourced"] += _sourced(db, org)
        out["submitted"] += _submitted(db, org)
    return out


def main(argv: Optional[Iterable[str]] = None) -> None:  # pragma: no cover - thin CLI
    parser = argparse.ArgumentParser(description="Backfill Control Center job_ops and work events.")
    parser.add_argument("--org", type=int, default=None, help="Only this organization id")
    args = parser.parse_args(list(argv) if argv is not None else None)
    from app.database import SessionLocal

    with SessionLocal() as db:
        result = run(db, args.org)
        db.commit()
    print(", ".join(f"{k}: {v}" for k, v in result.items()))


if __name__ == "__main__":  # pragma: no cover
    main()
