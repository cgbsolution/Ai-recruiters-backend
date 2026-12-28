"""
The workboard: cards, moves, assignments and the desk's fields on a job.

Concurrency
-----------
Every write first runs

    UPDATE job_ops SET ..., version = version + 1
     WHERE job_id = :job AND version = :version_the_client_saw

If no row matches, someone else changed the card since the client drew it:
the transaction is rolled back and the caller gets 409 with the card as it is
now, so the screen can redraw it. On PostgreSQL the second of two concurrent
writers waits on the row lock, then finds the version moved on, so exactly one
of them wins. Assignment changes ride on the same claim, so they are
serialized per position too.

Permissions (app.ops.access): everyone in the organization reads the board;
allocators assign, release and edit; the owner of a position may also move it.
Every write is audited in the same transaction.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.job import Job, JobSkill, JobStatus
from app.models.ops import (
    ASSIGNMENT_ROLES,
    BOARD_STAGES,
    Client,
    JobOps,
    WorkAssignment,
    WorkEvent,
)
from app.models.talent import AuditLog, JobMatch
from app.models.user import User
from app.ops import capacity, notify, ranking
from app.ops.access import OpsCaller, require_allocator
from app.ops.live import shown_stage
from app.refs import encode_ref
from app.talent.audit import audit

ACTIVE_STAGES = tuple(s for s in BOARD_STAGES if s != "closed")
DUE_SOON = timedelta(hours=48)
# Stages where "first profiles due" still matters.
_DUE_STAGES = ("new", "sourcing")
EDITABLE_FIELDS = ("client_id", "priority", "received_at", "first_profiles_due_at", "target_close_date",
                   "expected_fee")


def _err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def iso(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat() + ("Z" if value.tzinfo is None else "")
    return value.isoformat()


def initial_stage(status) -> str:
    if status == JobStatus.finished:
        return "closed"
    if status == JobStatus.inactive:
        return "on_hold"
    return "new"


# ── job_ops rows ────────────────────────────────────────────────────────────

def _insert_ignore(db: Session, rows: List[dict]) -> None:
    table = JobOps.__table__
    dialect = db.get_bind().dialect.name
    if dialect in ("postgresql", "sqlite"):
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        db.execute(insert(table).values(rows).on_conflict_do_nothing(index_elements=["job_id"]))
        return
    for row in rows:  # pragma: no cover - other dialects are not deployed
        with db.begin_nested():
            try:
                db.execute(table.insert().values(**row))
            except sa.exc.IntegrityError:
                pass


def ensure_job_ops(db: Session, org_id: int, job_ids: Optional[Iterable[int]] = None) -> int:
    """Create the missing job_ops rows for the organization's jobs (all of
    them, or just `job_ids`). Safe to run any number of times, concurrently.
    Owners are never guessed: new rows are unassigned. Returns rows created."""
    _reopen_stuck(db, org_id)
    q = (db.query(Job.id, Job.status, Job.created_at)
         .outerjoin(JobOps, JobOps.job_id == Job.id)
         .filter(Job.organization_id == org_id, JobOps.job_id.is_(None)))
    if job_ids is not None:
        q = q.filter(Job.id.in_(list(job_ids) or [0]))
    missing = q.all()
    if not missing:
        return 0
    # A position whose profiles already went to the client starts there.
    sent = {r[0] for r in db.query(WorkEvent.job_id).filter(
        WorkEvent.organization_id == org_id, WorkEvent.kind == "submitted",
        WorkEvent.job_id.in_([m[0] for m in missing])).distinct()}

    def stage_of(job_id: int, status) -> str:
        first = initial_stage(status)
        return "submitted" if first == "new" and job_id in sent else first

    now = datetime.utcnow()
    _insert_ignore(db, [
        {"job_id": job_id, "organization_id": org_id, "priority": 2, "board_stage": stage_of(job_id, status),
         "board_rank": ranking.rank_for_time(created_at), "version": 1, "created_at": now, "updated_at": now}
        for job_id, status, created_at in missing
    ])
    return len(missing)


def _reopen_stuck(db: Session, org_id: int) -> None:
    """Cards that started Closed because the job was finished, and whose job
    was opened again before app.ops.events followed that. A card someone moved
    to Closed is left alone."""
    stuck = [j for (j,) in db.query(JobOps.job_id).join(Job, Job.id == JobOps.job_id).filter(
        JobOps.organization_id == org_id, JobOps.board_stage == "closed", Job.status == JobStatus.open)]
    if not stuck:
        return
    by_hand = {a.subject_id for a in db.query(AuditLog).filter(
        AuditLog.organization_id == org_id, AuditLog.action == "ops.job.moved", AuditLog.subject_type == "job",
        AuditLog.subject_id.in_([str(j) for j in stuck])) if (a.detail or {}).get("to") == "closed"}
    ids = [j for j in stuck if str(j) not in by_hand]
    if ids:
        db.execute(sa.update(JobOps).where(JobOps.job_id.in_(ids), JobOps.board_stage == "closed")
                   .values(board_stage="new", version=JobOps.version + 1, updated_at=datetime.utcnow())
                   .execution_options(synchronize_session=False))


def _claim(db: Session, job_id: int, version: int, **values) -> bool:
    values["version"] = JobOps.version + 1
    values["updated_at"] = datetime.utcnow()
    result = db.execute(
        sa.update(JobOps).where(JobOps.job_id == job_id, JobOps.version == version).values(**values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _stale(db: Session, caller: OpsCaller, job_id: int) -> HTTPException:
    db.rollback()
    return _err(409, "stale", "Someone else changed this position a moment ago. This is how it looks now.",
                card=card(db, caller, job_id))


# ── Reading ─────────────────────────────────────────────────────────────────

def _due_state(stage: str, due: Optional[datetime], now: datetime) -> Optional[str]:
    if due is None or stage not in _DUE_STAGES:
        return None
    if due < now:
        return "overdue"
    if due - now <= DUE_SOON:
        return "soon"
    return "later"


def _person(a: WorkAssignment, names: Dict[int, str]) -> dict:
    return {"assignment_id": a.id, "user_id": a.user_id, "name": names.get(a.user_id, "Former member"),
            "target": a.target_submissions}


def is_owner(db: Session, job_id: int, user_id: int) -> bool:
    return db.query(WorkAssignment.id).filter(
        WorkAssignment.job_id == job_id, WorkAssignment.user_id == user_id,
        WorkAssignment.role == "owner", WorkAssignment.status == "active").first() is not None


def cards(db: Session, caller: OpsCaller, job_ids: Optional[Iterable[int]] = None) -> List[dict]:
    """Cards for the organization's jobs that have a job_ops row."""
    org = caller.org_id
    q = (db.query(Job, JobOps).join(JobOps, JobOps.job_id == Job.id)
         .filter(Job.organization_id == org, JobOps.organization_id == org))
    if job_ids is not None:
        q = q.filter(Job.id.in_(list(job_ids) or [0]))
    rows = q.all()
    if not rows:
        return []
    ids = [job.id for job, _ in rows]

    clients = {c.id: c for c in db.query(Client).filter(Client.organization_id == org)}
    assignments = (db.query(WorkAssignment)
                   .filter(WorkAssignment.organization_id == org, WorkAssignment.job_id.in_(ids),
                           WorkAssignment.status == "active")
                   .order_by(WorkAssignment.assigned_at).all())
    user_ids = {a.user_id for a in assignments}
    names = dict(db.query(User.id, User.name).filter(User.id.in_(user_ids or {0})).all())

    week_start, week_end = capacity.week_of(capacity.org_today(db, org))
    lo, hi = capacity.local_day_bounds_utc(db, org, week_start, week_end)
    submitted = dict(
        db.query(WorkEvent.job_id, sa.func.count())
        .filter(WorkEvent.organization_id == org, WorkEvent.job_id.in_(ids), WorkEvent.kind == "submitted",
                WorkEvent.user_id.isnot(None), WorkEvent.occurred_at >= lo, WorkEvent.occurred_at < hi)
        .group_by(WorkEvent.job_id).all()
    )

    # Everything ever submitted, the Talent Agent's included.
    submitted_total = dict(
        db.query(WorkEvent.job_id, sa.func.count())
        .filter(WorkEvent.organization_id == org, WorkEvent.job_id.in_(ids), WorkEvent.kind == "submitted")
        .group_by(WorkEvent.job_id).all()
    )

    by_job: Dict[int, List[WorkAssignment]] = {}
    for a in assignments:
        by_job.setdefault(a.job_id, []).append(a)

    now = datetime.utcnow()
    out = []
    for job, ops in rows:
        held = by_job.get(job.id, [])
        owner = next((a for a in held if a.role == "owner"), None)
        client = clients.get(ops.client_id) if ops.client_id else None
        stage = shown_stage(job.status, ops.board_stage)
        item = {
            "ref": encode_ref("job", job.id),
            "id": job.id,
            "title": job.title,
            "location": job.location,
            "openings": job.openings or 1,
            "job_status": job.status.value if hasattr(job.status, "value") else str(job.status),
            "client": {"id": client.id, "name": client.name} if client else None,
            "priority": ops.priority,
            "stage": stage,
            "rank": ops.board_rank,
            "version": ops.version,
            "received_at": iso(ops.received_at),
            "first_profiles_due_at": iso(ops.first_profiles_due_at),
            "target_close_date": iso(ops.target_close_date),
            "due_state": _due_state(stage, ops.first_profiles_due_at, now),
            "owner": _person(owner, names) if owner else None,
            "support": [_person(a, names) for a in held if a.role == "support"],
            "submitted_this_week": int(submitted.get(job.id, 0)),
            "submitted_total": int(submitted_total.get(job.id, 0)),
            "target": owner.target_submissions if owner else None,
            "can_edit": caller.can_allocate or (owner is not None and owner.user_id == caller.user_id),
            "updated_at": iso(ops.updated_at),
        }
        if caller.is_admin:
            item["expected_fee"] = ops.expected_fee
        out.append(item)
    order = {s: i for i, s in enumerate(BOARD_STAGES)}
    out.sort(key=lambda c: (order.get(c["stage"], 99), c["rank"], c["id"]))
    return out


def card(db: Session, caller: OpsCaller, job_id: int) -> Optional[dict]:
    found = cards(db, caller, [job_id])
    return found[0] if found else None


def _matches(c: dict, *, client: Optional[str], owner: Optional[str], stage: Optional[str],
             priority: Optional[int], due: Optional[str], q: Optional[str], me: int, include_closed: bool) -> bool:
    if stage:
        if c["stage"] != stage:
            return False
    elif not include_closed and c["stage"] == "closed":
        return False
    if client:
        cid = (c["client"] or {}).get("id")
        if client == "none" and cid is not None:
            return False
        if client != "none" and str(cid) != client:
            return False
    if owner:
        oid = (c["owner"] or {}).get("user_id")
        want = str(me) if owner == "me" else owner
        if owner == "none" and oid is not None:
            return False
        if owner != "none" and str(oid) != want:
            return False
    if priority and c["priority"] != priority:
        return False
    if due == "overdue" and c["due_state"] != "overdue":
        return False
    if due == "48h" and c["due_state"] not in ("overdue", "soon"):
        return False
    if q:
        hay = " ".join([c["title"] or "", c["location"] or "", (c["client"] or {}).get("name") or ""]).lower()
        if q.strip().lower() not in hay:
            return False
    return True


def lane(m: capacity.Member, today: date) -> dict:
    return {
        "user_id": m.user_id, "name": m.name, "role": m.role,
        "weekly_minutes": m.weekly_minutes, "available_minutes": m.available_minutes,
        "planned_minutes": m.planned_minutes, "free_minutes": m.free_minutes, "positions": m.positions,
        "over_capacity": m.over_capacity, "on_leave_today": today in m.leave_days,
        "leave_days": sorted(d.isoformat() for d in m.leave_days),
    }


def board(db: Session, caller: OpsCaller, *, client: Optional[str] = None, owner: Optional[str] = None,
          stage: Optional[str] = None, priority: Optional[int] = None, due: Optional[str] = None,
          q: Optional[str] = None, include_closed: bool = False) -> dict:
    if stage and stage not in BOARD_STAGES:
        raise _err(422, "bad_stage", f"Unknown stage '{stage}'.")
    if due and due not in ("overdue", "48h"):
        raise _err(422, "bad_due", "due must be 'overdue' or '48h'.")
    ensure_job_ops(db, caller.org_id)
    db.flush()
    all_cards = cards(db, caller)
    shown = [c for c in all_cards if _matches(c, client=client, owner=owner, stage=stage, priority=priority,
                                               due=due, q=q, me=caller.user_id, include_closed=include_closed)]
    today = capacity.org_today(db, caller.org_id)
    week_start, week_end = capacity.week_of(today)
    lanes = [lane(m, today) for m in capacity.team(db, caller.org_id, week_start, allocatable_only=True)]
    clients = [{"id": c.id, "name": c.name, "priority": c.priority}
               for c in db.query(Client).filter(Client.organization_id == caller.org_id, Client.is_active.is_(True))
               .order_by(sa.func.lower(Client.name))]
    return {
        "cards": shown,
        "total": len(all_cards),
        "unallocated": sum(1 for c in all_cards if c["owner"] is None and c["stage"] != "closed"),
        "lanes": lanes,
        "clients": clients,
        "stages": list(BOARD_STAGES),
        "me": {"user_id": caller.user_id, "can_allocate": caller.can_allocate, "is_admin": caller.is_admin},
        "week": {"start": week_start.isoformat(), "end": week_end.isoformat()},
        "generated_at": iso(datetime.utcnow()),
    }


def job_detail(db: Session, caller: OpsCaller, job: Job) -> dict:
    ensure_job_ops(db, caller.org_id, [job.id])
    db.flush()
    c = card(db, caller, job.id)
    rows = (db.query(WorkAssignment).filter(WorkAssignment.organization_id == caller.org_id,
                                            WorkAssignment.job_id == job.id)
            .order_by(WorkAssignment.assigned_at.desc()).all())
    history = (db.query(AuditLog).filter(AuditLog.organization_id == caller.org_id, AuditLog.subject_type == "job",
                                         AuditLog.subject_id == str(job.id))
               .order_by(AuditLog.at.desc(), AuditLog.id.desc()).limit(100).all())
    actor_ids = {a.user_id for a in rows} | {a.assigned_by for a in rows if a.assigned_by}
    for h in history:
        if (h.actor or "").startswith("user:") and h.actor[5:].isdigit():
            actor_ids.add(int(h.actor[5:]))
    names = dict(db.query(User.id, User.name).filter(User.id.in_(actor_ids or {0})).all())

    def actor_name(actor: str) -> str:
        if actor.startswith("user:") and actor[5:].isdigit():
            return names.get(int(actor[5:]), "Former member")
        return "Miraa" if actor in ("system", "talent-agent", "agent") else actor

    skills = [s.skill or s.name for s in db.query(JobSkill).filter(JobSkill.job_id == job.id) if (s.skill or s.name)]
    match_counts = dict(db.query(JobMatch.status, sa.func.count()).filter(JobMatch.job_id == job.id)
                        .group_by(JobMatch.status).all())
    return {
        "card": c,
        "job": {
            "department": job.department, "job_type": job.job_type, "emp_type": job.emp_type,
            "experience_min": job.experience_min, "experience_max": job.experience_max,
            "skills": skills, "responsibilities": [r.description for r in job.responsibilities],
            "created_at": iso(job.created_at),
        },
        "assignments": [{
            "assignment_id": a.id, "user_id": a.user_id, "name": names.get(a.user_id, "Former member"),
            "role": a.role, "status": a.status, "target": a.target_submissions,
            "assigned_at": iso(a.assigned_at), "assigned_by": names.get(a.assigned_by) if a.assigned_by else None,
            "released_at": iso(a.released_at), "reason": a.reason,
        } for a in rows],
        "history": [{"at": iso(h.at), "action": h.action, "by": actor_name(h.actor or ""),
                     "detail": h.detail or {}} for h in history],
        "matches": {"counts": match_counts, "total": sum(match_counts.values())},
    }


# ── Writing ─────────────────────────────────────────────────────────────────

def _ops_row(db: Session, caller: OpsCaller, job_id: int) -> JobOps:
    ensure_job_ops(db, caller.org_id, [job_id])
    row = db.get(JobOps, job_id)
    if row is None or row.organization_id != caller.org_id:
        raise _err(404, "not_found", "Job not found")
    return row


def _require_editor(db: Session, caller: OpsCaller, job_id: int) -> None:
    if caller.can_allocate:
        return
    if not is_owner(db, job_id, caller.user_id):
        raise _err(403, "not_owner", "You can change only the positions you own.")


def _done(db: Session, caller: OpsCaller, job_id: int) -> dict:
    db.commit()
    return card(db, caller, job_id)


def move(db: Session, caller: OpsCaller, job_id: int, *, stage: str, version: int,
         before: Optional[int] = None, after: Optional[int] = None) -> dict:
    """Put the card in `stage`, below the card `after` and above the card
    `before` (either may be None: top or bottom of the column)."""
    if stage not in BOARD_STAGES:
        raise _err(422, "bad_stage", f"Unknown stage '{stage}'.")
    _require_editor(db, caller, job_id)
    row = _ops_row(db, caller, job_id)
    job = db.get(Job, job_id)
    if job is not None and job.status != JobStatus.open:
        raise _err(422, "job_not_open", f"This job is {job.status.value}. Set it to Open in Job Openings first.")
    neighbours = {}
    for key, other in (("before", before), ("after", after)):
        if other is None or other == job_id:
            continue
        n = db.get(JobOps, other)
        if n is None or n.organization_id != caller.org_id:
            raise _err(404, "not_found", "Job not found")
        neighbours[key] = n.board_rank if n.board_stage == stage else None
    old_stage = row.board_stage
    new_rank = ranking.place(neighbours.get("after"), neighbours.get("before"))
    renumber: Dict[int, str] = {}
    if len(new_rank) > ranking.MAX_LEN:
        new_rank, renumber = _renumbered(db, caller.org_id, stage, job_id,
                                         after if neighbours.get("after") else None,
                                         before if neighbours.get("before") else None)
    if not _claim(db, job_id, version, board_stage=stage, board_rank=new_rank):
        raise _stale(db, caller, job_id)
    if renumber:
        # Order only: other cards keep their version, so nobody gets a spurious 409.
        db.execute(sa.update(JobOps), [{"job_id": jid, "board_rank": rk} for jid, rk in renumber.items()])
    audit(db, actor=caller.actor, action="ops.job.moved", subject_type="job", subject_id=job_id,
          organization_id=caller.org_id, detail={"from": old_stage, "to": stage, "renumbered": len(renumber)})
    return _done(db, caller, job_id)


def _renumbered(db: Session, org_id: int, stage: str, job_id: int, after: Optional[int],
                before: Optional[int]) -> tuple:
    """Fresh evenly spaced ranks for the whole column with `job_id` dropped
    below `after` / above `before`. Returns (its rank, {other job: rank})."""
    others = sorted(
        db.query(JobOps.job_id, JobOps.board_rank)
        .filter(JobOps.organization_id == org_id, JobOps.board_stage == stage, JobOps.job_id != job_id).all(),
        key=lambda r: (r.board_rank, r.job_id),
    )
    order = [r.job_id for r in others]
    if after in order:
        idx = order.index(after) + 1
    elif before in order:
        idx = order.index(before)
    else:
        idx = 0 if after is None else len(order)
    order.insert(idx, job_id)
    fresh = ranking.spread(len(order))
    return fresh[idx], {jid: fresh[i] for i, jid in enumerate(order) if jid != job_id}


def assign(db: Session, caller: OpsCaller, job_id: int, *, user_id: int, role: str, version: int,
           target: Optional[int] = None, confirm_over_capacity: bool = False) -> dict:
    require_allocator(caller)
    if role not in ASSIGNMENT_ROLES:
        raise _err(422, "bad_role", "role must be 'owner' or 'support'.")
    if target is not None and not 0 <= target <= 200:
        raise _err(422, "bad_target", "The weekly target must be between 0 and 200 submissions.")
    _ops_row(db, caller, job_id)
    week_start, _ = capacity.week_of(capacity.org_today(db, caller.org_id))
    person = capacity.member(db, caller.org_id, user_id, week_start)
    if person is None:
        raise _err(404, "not_found", "Person not found")
    if not person.is_allocatable:
        raise _err(422, "not_allocatable",
                   f"{person.name} is not taking positions. An admin can change that in Setup → Team.")

    if not _claim(db, job_id, version):
        raise _stale(db, caller, job_id)

    active = db.query(WorkAssignment).filter(WorkAssignment.job_id == job_id,
                                             WorkAssignment.status == "active").all()
    mine = next((a for a in active if a.user_id == user_id), None)
    old_role = mine.role if mine is not None else None
    if mine is None and person.over_capacity and not confirm_over_capacity:
        db.rollback()
        hours = lambda m: round(m / 60, 1)  # noqa: E731
        raise _err(409, "over_capacity",
                   f"{person.name} has {hours(person.planned_minutes)} h planned of {hours(person.available_minutes)} h "
                   "available this week. Assign anyway?",
                   person={"user_id": person.user_id, "name": person.name,
                           "planned_minutes": person.planned_minutes,
                           "available_minutes": person.available_minutes})

    now = datetime.utcnow()
    released_from = None
    if role == "owner":
        current = next((a for a in active if a.role == "owner"), None)
        if current is not None and current.user_id == user_id:
            if target is not None:
                current.target_submissions = target
        else:
            if current is not None:
                current.status, current.released_at, current.reason = "released", now, "Reassigned"
                released_from = current.user_id
                db.flush()  # free the one-active-owner slot before taking it
            if mine is not None:  # a supporter becomes the owner
                mine.role, mine.assigned_by, mine.assigned_at = "owner", caller.user_id, now
                if target is not None:
                    mine.target_submissions = target
            else:
                db.add(WorkAssignment(organization_id=caller.org_id, job_id=job_id, user_id=user_id, role="owner",
                                      target_submissions=target, status="active", assigned_by=caller.user_id,
                                      assigned_at=now))
    else:
        if mine is not None and mine.role == "owner":
            db.rollback()
            raise _err(422, "already_owner", f"{person.name} already owns this position.")
        if mine is not None:
            if target is not None:
                mine.target_submissions = target
        else:
            db.add(WorkAssignment(organization_id=caller.org_id, job_id=job_id, user_id=user_id, role="support",
                                  target_submissions=target, status="active", assigned_by=caller.user_id,
                                  assigned_at=now))
    db.flush()
    audit(db, actor=caller.actor, action="ops.job.assigned", subject_type="job", subject_id=job_id,
          organization_id=caller.org_id,
          detail={"user_id": user_id, "role": role, "target": target, "replaced_user_id": released_from,
                  "over_capacity": bool(person.over_capacity and mine is None)})
    if mine is None or role != old_role:  # not for a changed weekly target
        notify.position_assigned(db, org_id=caller.org_id, job_id=job_id, user_id=user_id, role=role,
                                 by=caller.user, target=target)
    return _done(db, caller, job_id)


def release(db: Session, caller: OpsCaller, job_id: int, *, reason: str, version: int,
            user_id: Optional[int] = None) -> dict:
    """Release the owner (or, with user_id, that person's assignment)."""
    require_allocator(caller)
    reason = (reason or "").strip()[:200]
    if not reason:
        raise _err(422, "reason_required", "Say why the position is being released.")
    _ops_row(db, caller, job_id)
    if not _claim(db, job_id, version):
        raise _stale(db, caller, job_id)
    q = db.query(WorkAssignment).filter(WorkAssignment.job_id == job_id, WorkAssignment.status == "active")
    q = q.filter(WorkAssignment.user_id == user_id) if user_id is not None else q.filter(
        WorkAssignment.role == "owner")
    held = q.first()
    if held is None:
        db.rollback()
        raise _err(422, "nothing_to_release",
                   "No one holds this position." if user_id is None else "That person is not on this position.")
    held.status, held.released_at, held.reason = "released", datetime.utcnow(), reason
    audit(db, actor=caller.actor, action="ops.job.released", subject_type="job", subject_id=job_id,
          organization_id=caller.org_id, detail={"user_id": held.user_id, "role": held.role, "reason": reason})
    return _done(db, caller, job_id)


def update_job(db: Session, caller: OpsCaller, job: Job, changes: Dict[str, Any], *, version: int) -> dict:
    """Client, priority, dates and (admins only) the expected fee."""
    require_allocator(caller)
    changes = {k: v for k, v in changes.items() if k in EDITABLE_FIELDS}
    if "expected_fee" in changes and not caller.is_admin:
        raise _err(403, "not_admin", "Only admins can see or set the expected fee.")
    if "priority" in changes and changes["priority"] not in (1, 2, 3):
        raise _err(422, "bad_priority", "Priority is 1 (high), 2 (normal) or 3 (low).")
    if changes.get("expected_fee") is not None and changes["expected_fee"] < 0:
        raise _err(422, "bad_fee", "The expected fee can't be negative.")
    row = _ops_row(db, caller, job.id)
    client = None
    if changes.get("client_id") is not None:
        client = db.get(Client, changes["client_id"])
        if client is None or client.organization_id != caller.org_id:
            raise _err(404, "not_found", "Client not found")
    # A client's first-profiles SLA sets the due time when nobody has set one.
    if (client is not None and "first_profiles_due_at" not in changes and row.first_profiles_due_at is None):
        start = changes.get("received_at") or row.received_at or job.created_at or datetime.utcnow()
        changes["first_profiles_due_at"] = start + timedelta(hours=client.first_profiles_sla_hours or 48)
    if not changes:
        return card(db, caller, job.id)
    if not _claim(db, job.id, version, **changes):
        raise _stale(db, caller, job.id)
    audit(db, actor=caller.actor, action="ops.job.updated", subject_type="job", subject_id=job.id,
          organization_id=caller.org_id, detail={"changed": sorted(changes)})
    return _done(db, caller, job.id)
