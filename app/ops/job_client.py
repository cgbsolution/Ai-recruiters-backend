"""
The client an opening is for, as picked on the job form.

It is stored on the job's desk record (job_ops.client_id), the same field the
Control Center edits, so the board, plan and output all see it at once.

Anyone who can open or edit a job may name its client while it has none.
Replacing or removing a client follows the board's rule: allocators only.
Nothing here commits; the caller's transaction carries the change.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import List, Optional

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.job import Job
from app.models.ops import Client, JobOps
from app.models.user import User
from app.ops.access import ADMIN_ROLES
from app.ops.board import ensure_job_ops
from app.talent.audit import audit


def options(db: Session, org_id: Optional[int]) -> List[dict]:
    """Active clients to pick from: names only, no domains or terms."""
    if org_id is None:
        return []
    rows = (db.query(Client.id, Client.name)
            .filter(Client.organization_id == org_id, Client.is_active.is_(True))
            .order_by(sa.func.lower(Client.name)).all())
    return [{"id": cid, "name": name} for cid, name in rows]


def _may_replace(user: User) -> bool:
    return user.role in ADMIN_ROLES or bool(user.can_allocate)


def describe(db: Session, job: Job, user: User) -> dict:
    """The JobRead fields about the job's client."""
    row = (db.query(Client.id, Client.name).join(JobOps, JobOps.client_id == Client.id)
           .filter(JobOps.job_id == job.id).first())
    if row is None:
        return {"client_id": None, "client_name": None, "client_locked": False}
    return {"client_id": row.id, "client_name": row.name, "client_locked": not _may_replace(user)}


def set_client(db: Session, job: Job, client_id: Optional[int], user: User) -> None:
    """Link the job to a client of its own organization (None unlinks it)."""
    current = db.query(JobOps.client_id).filter(JobOps.job_id == job.id).scalar()
    if client_id == current:
        return
    if current is not None and not _may_replace(user):
        raise HTTPException(status_code=403, detail="Only admins and people who can allocate positions "
                                                    "can change the client of an opening.")
    client = None
    if client_id is not None:
        client = db.query(Client).filter(Client.id == client_id, Client.organization_id == job.organization_id,
                                         Client.is_active.is_(True)).first()
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")

    ensure_job_ops(db, job.organization_id, [job.id])
    received, due = (db.query(JobOps.received_at, JobOps.first_profiles_due_at)
                     .filter(JobOps.job_id == job.id).one())
    values = {"client_id": client_id, "version": JobOps.version + 1, "updated_at": datetime.utcnow()}
    # As on the board: the client's SLA sets the due time when nobody has.
    if client is not None and due is None:
        start = received or job.created_at or datetime.utcnow()
        values["first_profiles_due_at"] = start + timedelta(hours=client.first_profiles_sla_hours or 48)
    db.execute(sa.update(JobOps).where(JobOps.job_id == job.id).values(**values)
               .execution_options(synchronize_session=False))
    audit(db, actor=f"user:{user.id}", action="ops.job.updated", subject_type="job", subject_id=job.id,
          organization_id=job.organization_id, detail={"changed": sorted(set(values) - {"version", "updated_at"})})
