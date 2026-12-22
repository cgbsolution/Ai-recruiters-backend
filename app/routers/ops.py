"""
Operations Control Center API (/ops).

Thin HTTP layer over app.ops: every handler resolves the caller's
organization (app.ops.access), loads objects only inside it (another tenant's
id answers 404) and calls the same service functions Ask Miraa uses.

Errors carry {"code", "message"} in `detail`. A stale `version` answers 409
with code "stale" and the card as it is now; assigning someone who is already
at capacity answers 409 with code "over_capacity" until the request says
confirm_over_capacity: true.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.authz import authorize_job
from app.database import get_db
from app.models.job import Job
from app.ops import board, setup, suggest
from app.ops.access import OpsCaller, admin_caller, allocator_caller, board_caller, ops_caller
from app.refs import JobId

router = APIRouter(dependencies=[Depends(get_current_user)])


def _job(db: Session, caller: OpsCaller, job_id: int) -> Job:
    job = authorize_job(db, job_id, caller.user)
    if job.organization_id != caller.org_id:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


# ── Switches ────────────────────────────────────────────────────────────────

class SwitchesIn(BaseModel):
    flags: Dict[str, bool]


@router.get("/settings", summary="Control Center switches and what the caller may do")
def get_settings(caller: OpsCaller = Depends(ops_caller), db: Session = Depends(get_db)):
    return setup.get_switches(db, caller)


@router.put("/settings", summary="Switch Control Center features on or off (admins)")
def put_settings(body: SwitchesIn, caller: OpsCaller = Depends(admin_caller), db: Session = Depends(get_db)):
    return setup.set_switches(db, caller, body.flags)


# ── Board ───────────────────────────────────────────────────────────────────

@router.get("/board", summary="Positions, lanes and clients for the workboard")
def get_board(
    client: Optional[str] = Query(None, description="Client id, or 'none'"),
    owner: Optional[str] = Query(None, description="User id, 'me' or 'none'"),
    stage: Optional[str] = Query(None),
    priority: Optional[int] = Query(None, ge=1, le=3),
    due: Optional[str] = Query(None, description="'overdue' or '48h'"),
    q: Optional[str] = Query(None, max_length=120),
    include_closed: bool = Query(False),
    caller: OpsCaller = Depends(board_caller),
    db: Session = Depends(get_db),
):
    out = board.board(db, caller, client=client, owner=owner, stage=stage, priority=priority, due=due, q=q,
                      include_closed=include_closed)
    db.commit()  # keeps job_ops rows created for jobs seen for the first time
    return out


@router.get("/jobs/{job_id}", summary="One position: card, job summary, people and history")
def get_position(job_id: JobId, caller: OpsCaller = Depends(board_caller), db: Session = Depends(get_db)):
    job = _job(db, caller, job_id)
    out = board.job_detail(db, caller, job)
    db.commit()
    return out


class JobOpsIn(BaseModel):
    version: int
    client_id: Optional[int] = None
    priority: Optional[int] = None
    received_at: Optional[datetime] = None
    first_profiles_due_at: Optional[datetime] = None
    target_close_date: Optional[date] = None
    expected_fee: Optional[float] = None


@router.patch("/jobs/{job_id}", summary="Set a position's client, priority, dates or expected fee (allocators)")
def patch_position(job_id: JobId, body: JobOpsIn, caller: OpsCaller = Depends(allocator_caller),
                   db: Session = Depends(get_db)):
    job = _job(db, caller, job_id)
    changes = body.model_dump(exclude_unset=True)
    version = changes.pop("version")
    for key in ("received_at", "first_profiles_due_at"):
        if key in changes:
            changes[key] = _utc(changes[key])
    return board.update_job(db, caller, job, changes, version=version)


@router.get("/jobs/{job_id}/suggestions", summary="Suggested owners with their score and reasons (allocators)")
def get_suggestions(job_id: JobId, caller: OpsCaller = Depends(allocator_caller), db: Session = Depends(get_db)):
    return suggest.suggestions(db, caller, _job(db, caller, job_id))


class AssignIn(BaseModel):
    user_id: int
    role: str = "owner"
    target: Optional[int] = None
    version: int
    confirm_over_capacity: bool = False


@router.post("/jobs/{job_id}/assign", summary="Give a position an owner or a supporter (allocators)")
def post_assign(job_id: JobId, body: AssignIn, caller: OpsCaller = Depends(allocator_caller),
                db: Session = Depends(get_db)):
    job = _job(db, caller, job_id)
    return board.assign(db, caller, job.id, user_id=body.user_id, role=body.role, target=body.target,
                        version=body.version, confirm_over_capacity=body.confirm_over_capacity)


class ReleaseIn(BaseModel):
    reason: str = Field(..., max_length=200)
    version: int
    user_id: Optional[int] = None


@router.post("/jobs/{job_id}/release", summary="Take a position off its owner, or off one supporter (allocators)")
def post_release(job_id: JobId, body: ReleaseIn, caller: OpsCaller = Depends(allocator_caller),
                 db: Session = Depends(get_db)):
    job = _job(db, caller, job_id)
    return board.release(db, caller, job.id, reason=body.reason, version=body.version, user_id=body.user_id)


class MoveIn(BaseModel):
    stage: str
    version: int
    before: Optional[JobId] = Field(None, description="The card this one now sits above (None: bottom)")
    after: Optional[JobId] = Field(None, description="The card this one now sits below (None: top)")


@router.post("/jobs/{job_id}/move", summary="Move a position to a stage and place in the column (allocators, owner)")
def post_move(job_id: JobId, body: MoveIn, caller: OpsCaller = Depends(board_caller), db: Session = Depends(get_db)):
    job = _job(db, caller, job_id)
    return board.move(db, caller, job.id, stage=body.stage, version=body.version, before=body.before,
                      after=body.after)


# ── Setup: clients and team (admins) ────────────────────────────────────────

class ClientIn(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    email_domains: Optional[List[str]] = Field(None, max_length=50)
    priority: Optional[int] = None
    first_profiles_sla_hours: Optional[int] = None
    is_active: Optional[bool] = None


@router.get("/clients", summary="Clients and their email domains (admins)")
def get_clients(caller: OpsCaller = Depends(admin_caller), db: Session = Depends(get_db)):
    return setup.list_clients(db, caller)


@router.post("/clients", status_code=201, summary="Add a client (admins)")
def post_client(body: ClientIn, caller: OpsCaller = Depends(admin_caller), db: Session = Depends(get_db)):
    return setup.create_client(db, caller, body.model_dump(exclude_unset=True))


@router.patch("/clients/{client_id}", summary="Change a client (admins)")
def patch_client(client_id: int, body: ClientIn, caller: OpsCaller = Depends(admin_caller),
                 db: Session = Depends(get_db)):
    return setup.update_client(db, caller, client_id, body.model_dump(exclude_unset=True))


class MemberIn(BaseModel):
    weekly_minutes: Optional[int] = None
    skills: Optional[List[str]] = Field(None, max_length=100)
    leave: Optional[List[Dict[str, str]]] = Field(None, max_length=100)
    is_allocatable: Optional[bool] = None
    can_allocate: Optional[bool] = None


@router.get("/team", summary="Team capacity, skills, leave and who can allocate (admins)")
def get_team(caller: OpsCaller = Depends(admin_caller), db: Session = Depends(get_db)):
    return setup.list_team(db, caller)


@router.put("/team/{user_id}", summary="Change a person's capacity, skills, leave or allocation rights (admins)")
def put_member(user_id: int, body: MemberIn, caller: OpsCaller = Depends(admin_caller),
               db: Session = Depends(get_db)):
    return setup.update_member(db, caller, user_id, body.model_dump(exclude_unset=True))
