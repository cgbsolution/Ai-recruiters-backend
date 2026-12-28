"""
Which positions are live: the job is Open and its card is not Closed.

The Control Center counts and lists only live positions, so its numbers match
the app's Active Jobs. A job that is Inactive, Draft or Finished shows as
Closed whatever column its card was in; the column is kept, not overwritten.
"""

from __future__ import annotations

from typing import Optional

import sqlalchemy as sa

from app.models.job import Job, JobStatus
from app.models.ops import JobOps


def shown_stage(job_status, stage: Optional[str]) -> Optional[str]:
    return stage if job_status == JobStatus.open else "closed"


def is_live():
    """SQL condition; the query must join Job and (outer) join JobOps."""
    return sa.and_(Job.status == JobStatus.open, sa.func.coalesce(JobOps.board_stage, "new") != "closed")


def live_job_ids(org_id: int):
    """Subquery of the organization's live job ids."""
    return (sa.select(Job.id).outerjoin(JobOps, JobOps.job_id == Job.id)
            .where(Job.organization_id == org_id, is_live()))
