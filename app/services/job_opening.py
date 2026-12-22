"""
The one way a job opening is created.

Three paths open jobs: the Jobs page (POST /jobs), Ask Miraa
(POST /integrations/askmira/act, kind job.open) and email intake. They all
call open_job(), so every job gets the same treatment:

    1. the organization's job quota is claimed (one conditional UPDATE whose
       row lock serializes concurrent creates; max_jobs 0 = unlimited);
    2. the job and its skills, responsibilities and settings are inserted;
    3. its interview token is minted;
    4. the caller's own record is written by `link` (Ask Miraa's request key,
       an intake requirement's job id);
    5. an audit row records where the job came from;

all in ONE transaction, so a refused or failed create never uses a quota
slot and never leaves a job without its token or its caller's record. Then,
after the commit:

    6. JD metadata is built (fast keywords at once, an AI pass if available);
    7. the Talent Agent is told the job changed, so Loop B matches it when
       the organization runs matching (app.talent.hooks.job_changed).

Ask Miraa's path used to stop after step 3, so its jobs were never matched.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.interview import InterviewToken
from app.models.job import Job
from app.models.organization import Organization
from app.schemas.job import JobCreate
from app.services import job_service
from app.talent import hooks as talent_hooks
from app.talent.audit import audit

logger = logging.getLogger(__name__)

#: How work after the commit is run: BackgroundTasks.add_task in a request
#: (after the response), or None to run it now in the caller's thread.
Defer = Optional[Callable[..., Any]]

SOURCES = ("manual", "askmira", "mail")

_running: set = set()  # metadata tasks started inside an event loop


class JobQuotaExhausted(Exception):
    """The organization's plan has no job openings left. Nothing was written."""

    def __init__(self, used: int, limit: int):
        super().__init__(f"job quota used: {used} of {limit}")
        self.used = used
        self.limit = limit


@dataclass
class OpenedJob:
    job: Job
    interview_token: str


def _claim_quota(db: Session, org_id: int) -> bool:
    """Take one job slot, or return False. Not committed here: it lands with
    the job, so a failed create gives nothing back because it took nothing."""
    claimed = (
        db.query(Organization)
        .filter(
            Organization.id == org_id,
            or_(
                func.coalesce(Organization.max_jobs, 0) <= 0,
                func.coalesce(Organization.total_jobs_used, 0) < Organization.max_jobs,
            ),
        )
        .update(
            {Organization.total_jobs_used: func.coalesce(Organization.total_jobs_used, 0) + 1},
            synchronize_session=False,
        )
    )
    return bool(claimed)


def open_job(
    db: Session,
    payload: JobCreate,
    *,
    org_id: Optional[int],
    source: str,
    actor: str,
    key: Optional[str] = None,
    link: Optional[Callable[[Session, Job], None]] = None,
    defer: Defer = None,
) -> OpenedJob:
    """Create a job opening (steps 1-7 above) and return it with its token.

    org_id   the tenant; None only for a global super admin (no quota applies).
    source   "manual" | "askmira" | "mail" — recorded in the audit row.
    actor    who did it, as audit actors are written ("user:<id>", "agent").
    key      the caller's idempotency key, recorded with the audit row
             (Ask Miraa's request key, "mail:<requirement id>").
    link     writes the caller's own record in the same transaction.
    defer    how to run the after-commit work (see Defer).

    Raises JobQuotaExhausted (after rolling back) when the plan is used up.
    Any other failure rolls the whole thing back and propagates.
    """
    if source not in SOURCES:
        raise ValueError(f"unknown job source {source!r}")
    if org_id is not None and not _claim_quota(db, org_id):
        db.rollback()
        limit, used = (
            db.query(Organization.max_jobs, Organization.total_jobs_used)
            .filter(Organization.id == org_id)
            .one()
        )
        raise JobQuotaExhausted(int(used or 0), int(limit or 0))
    try:
        job = job_service.create_job(db, payload, org_id=org_id, commit=False)
        token = InterviewToken(job_id=job.id, token=uuid.uuid4().hex, is_active=True)
        db.add(token)
        if link is not None:
            link(db, job)
        audit(db, actor=actor, action="job.opened", subject_type="job", subject_id=job.id,
              organization_id=org_id, detail={"source": source, "key": key})
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(job)
    after_job_saved(job.id, defer=defer)
    return OpenedJob(job=job, interview_token=token.token)


def after_job_saved(job_id: int, *, defer: Defer = None) -> None:
    """After a job is created or edited: rebuild its JD metadata, then tell
    the Talent Agent (it matches open jobs of organizations that run Loop B).
    In this order on purpose: matching reads the metadata."""
    run = defer or (lambda fn, *args: fn(*args))
    run(build_metadata, job_id)
    run(talent_hooks.job_changed, job_id)


def build_metadata(job_id: int) -> None:
    """Extract JD metadata (fast version first, then an AI pass that may fail).
    Never raises: a metadata problem must not fail a job save."""
    from app.database import SessionLocal

    async def _run():
        db = SessionLocal()
        try:
            from app.services.jd_metadata_service import build_job_metadata

            await build_job_metadata(db, job_id)
            logger.info("JD metadata built for job %s", job_id)
        except Exception:
            logger.warning("Failed to build JD metadata for job %s", job_id, exc_info=True)
        finally:
            db.close()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        # Inside an event loop (an async caller): run alongside it, holding a
        # reference so the task isn't garbage-collected half way.
        task = loop.create_task(_run())
        _running.add(task)
        task.add_done_callback(_running.discard)
    else:
        # A worker thread (background task, threadpool): run to completion.
        asyncio.run(_run())
