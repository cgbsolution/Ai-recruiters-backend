"""
The week plan: hours per person, per position, per day.

A plan block is time one person means to spend on one position on one day,
for one activity (sourcing, screening, submission, follow-up). Blocks belong
to an assignment, so a person can only plan time on positions they are on.

* Allocators plan anyone's time; the owner of a position plans the time on it
  (their own and their supporters').
* Saving an assignment's week replaces that week's blocks for it, in one
  transaction.
* Moving a block to another day or person keeps its minutes and activity; it
  merges into a block that person already has for the same position, day and
  activity. Moving it to someone not on the position needs an allocator, who
  adds them as support in the same step.
* Going over a person's weekly capacity is allowed but needs
  confirm_over_capacity, like assigning.

Capacity per working day is a fifth of the weekly minutes; leave days and
weekends have none (app.ops.capacity). Every change is audited.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.job import Job
from app.models.ops import PLAN_ACTIVITIES, Client, JobOps, WorkAssignment, WorkPlanBlock
from app.ops import capacity, notify
from app.ops.access import OpsCaller, require_allocator
from app.ops.board import ensure_job_ops, is_owner
from app.ops.live import live_job_ids
from app.refs import encode_ref
from app.talent.audit import audit

MIN_BLOCK_MINUTES = 15
MAX_BLOCK_MINUTES = 720


def _err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _hours(minutes: int) -> str:
    return f"{round(minutes / 60, 1):g} h"


def day_available(m: capacity.Member, day: date) -> int:
    if day.weekday() >= capacity.WORKDAYS or day in m.leave_days:
        return 0
    return int(round(m.weekly_minutes / capacity.WORKDAYS))


def _can_edit(db: Session, caller: OpsCaller, job_id: int, owners: Optional[Dict[int, int]] = None) -> bool:
    if caller.can_allocate:
        return True
    if owners is not None:
        return owners.get(job_id) == caller.user_id
    return is_owner(db, job_id, caller.user_id)


def _require_editor(db: Session, caller: OpsCaller, job_id: int) -> None:
    if not _can_edit(db, caller, job_id):
        raise _err(403, "not_owner", "You can plan time only on the positions you own.")


def _assignment(db: Session, caller: OpsCaller, assignment_id: int) -> WorkAssignment:
    a = db.get(WorkAssignment, assignment_id)
    if a is None or a.organization_id != caller.org_id:
        raise _err(404, "not_found", "Assignment not found")
    if a.status != "active":
        raise _err(422, "released", "This person is no longer on the position, so their time can't be planned.")
    return a


def _over(person: capacity.Member, planned_after: int) -> HTTPException:
    return _err(409, "over_capacity",
                f"{person.name} would have {_hours(planned_after)} planned of {_hours(person.available_minutes)} "
                "available that week. Plan it anyway?",
                person={"user_id": person.user_id, "name": person.name, "planned_minutes": planned_after,
                        "available_minutes": person.available_minutes})


# ── Reading ─────────────────────────────────────────────────────────────────

def week_plan(db: Session, caller: OpsCaller, day: date) -> dict:
    start, end = capacity.week_of(day)
    org = caller.org_id
    live = {j for (j,) in db.execute(live_job_ids(org))}
    active = (db.query(WorkAssignment, Job.title, JobOps.client_id)
              .join(Job, Job.id == WorkAssignment.job_id)
              .outerjoin(JobOps, JobOps.job_id == WorkAssignment.job_id)
              .filter(WorkAssignment.organization_id == org, WorkAssignment.status == "active")
              .order_by(sa.func.lower(Job.title), WorkAssignment.id).all())
    owners = {a.job_id: a.user_id for a, _, _ in active if a.role == "owner"}
    on_positions = {a.user_id for a, _, _ in active if a.job_id in live}
    clients = dict(db.query(Client.id, Client.name).filter(Client.organization_id == org).all())
    by_id = {a.id: (a, title, client_id) for a, title, client_id in active}

    blocks = (db.query(WorkPlanBlock)
              .filter(WorkPlanBlock.organization_id == org, WorkPlanBlock.assignment_id.in_(list(by_id) or [0]),
                      WorkPlanBlock.work_date >= start, WorkPlanBlock.work_date <= end)
              .order_by(WorkPlanBlock.work_date, WorkPlanBlock.id).all())
    # Ended jobs stay only where time was planned on them this week.
    planned_ids = {b.assignment_id for b in blocks}
    on_positions |= {by_id[i][0].user_id for i in planned_ids}
    active = [row for row in active if row[0].job_id in live or row[0].id in planned_ids]
    per_day: Dict[tuple, int] = {}
    for b in blocks:
        a = by_id[b.assignment_id][0]
        per_day[(a.user_id, b.work_date)] = per_day.get((a.user_id, b.work_date), 0) + b.minutes

    members = [m for m in capacity.team(db, org, start)
               if m.is_allocatable or m.user_id in on_positions]
    days = [start + timedelta(days=i) for i in range(7)]
    people = []
    for m in members:
        mine = [(a, title, cid) for a, title, cid in active if a.user_id == m.user_id]
        people.append({
            "user_id": m.user_id, "name": m.name, "weekly_minutes": m.weekly_minutes,
            "available_minutes": m.available_minutes, "planned_minutes": m.planned_minutes,
            "over_capacity": m.planned_minutes > m.available_minutes,
            "is_allocatable": m.is_allocatable,
            "leave_days": sorted(d.isoformat() for d in m.leave_days),
            "days": [{"date": d.isoformat(), "available_minutes": day_available(m, d),
                      "planned_minutes": per_day.get((m.user_id, d), 0), "on_leave": d in m.leave_days}
                     for d in days],
            "assignments": [{
                "assignment_id": a.id, "job_ref": encode_ref("job", a.job_id), "title": title,
                "client": clients.get(cid) if cid else None, "role": a.role,
                "can_edit": _can_edit(db, caller, a.job_id, owners),
            } for a, title, cid in mine],
        })
    out_blocks = []
    for b in blocks:
        a, title, cid = by_id[b.assignment_id]
        out_blocks.append({
            "id": b.id, "assignment_id": a.id, "user_id": a.user_id, "job_ref": encode_ref("job", a.job_id),
            "title": title, "client": clients.get(cid) if cid else None, "role": a.role,
            "work_date": b.work_date.isoformat(), "minutes": b.minutes, "activity": b.activity, "note": b.note,
            "can_edit": _can_edit(db, caller, a.job_id, owners),
        })
    return {
        "week": {"start": start.isoformat(), "end": end.isoformat()},
        "today": capacity.org_today(db, org).isoformat(),
        "days": [d.isoformat() for d in days],
        "activities": list(PLAN_ACTIVITIES),
        "people": people,
        "blocks": out_blocks,
        "me": {"user_id": caller.user_id, "can_allocate": caller.can_allocate, "is_admin": caller.is_admin},
    }


# ── Writing ─────────────────────────────────────────────────────────────────

def _clean_blocks(raw: List[dict], start: date, end: date) -> List[dict]:
    seen = set()
    out = []
    for item in raw:
        day = item.get("work_date")
        if isinstance(day, str):
            try:
                day = date.fromisoformat(day[:10])
            except ValueError:
                day = None
        if not isinstance(day, date) or not start <= day <= end:
            raise _err(422, "bad_date", f"Every block must fall in the week of {start.isoformat()}.")
        minutes = item.get("minutes")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not (
                MIN_BLOCK_MINUTES <= minutes <= MAX_BLOCK_MINUTES):
            raise _err(422, "bad_minutes", "A block is between 15 minutes and 12 hours.")
        activity = item.get("activity")
        if activity not in PLAN_ACTIVITIES:
            raise _err(422, "bad_activity", f"Activity is one of: {', '.join(PLAN_ACTIVITIES)}.")
        note = (item.get("note") or "").strip()[:300] or None
        if (day, activity) in seen:
            raise _err(422, "duplicate_block", "One block per day and activity: add the minutes together instead.")
        seen.add((day, activity))
        out.append({"work_date": day, "minutes": minutes, "activity": activity, "note": note})
    return out


def set_plan(db: Session, caller: OpsCaller, assignment_id: int, *, week_start: date, blocks: List[dict],
             confirm_over_capacity: bool = False) -> dict:
    """Replace one assignment's blocks for the week of `week_start`."""
    a = _assignment(db, caller, assignment_id)
    _require_editor(db, caller, a.job_id)
    start, end = capacity.week_of(week_start)
    clean = _clean_blocks(blocks, start, end)
    existing = (db.query(WorkPlanBlock)
                .filter(WorkPlanBlock.assignment_id == a.id, WorkPlanBlock.work_date >= start,
                        WorkPlanBlock.work_date <= end).all())
    before = sum(b.minutes for b in existing)
    after = sum(b["minutes"] for b in clean)
    person = capacity.member(db, caller.org_id, a.user_id, start)
    if person is not None:
        planned_after = person.planned_minutes - before + after
        if after > before and planned_after > person.available_minutes and not confirm_over_capacity:
            raise _over(person, planned_after)
    for b in existing:
        db.delete(b)
    db.flush()
    for b in clean:
        db.add(WorkPlanBlock(organization_id=caller.org_id, assignment_id=a.id, **b))
    audit(db, actor=caller.actor, action="ops.plan.updated", subject_type="job", subject_id=a.job_id,
          organization_id=caller.org_id,
          detail={"assignment_id": a.id, "user_id": a.user_id, "week": start.isoformat(),
                  "minutes_before": before, "minutes_after": after})
    db.commit()
    return week_plan(db, caller, start)


def move_block(db: Session, caller: OpsCaller, block_id: int, *, work_date: date, user_id: Optional[int] = None,
               add_support: bool = False, confirm_over_capacity: bool = False) -> dict:
    """Move a block to another day and/or person on the same position."""
    b = db.get(WorkPlanBlock, block_id)
    if b is None or b.organization_id != caller.org_id:
        raise _err(404, "not_found", "Plan block not found")
    source = _assignment(db, caller, b.assignment_id)
    _require_editor(db, caller, source.job_id)
    target_user = user_id if user_id is not None else source.user_id
    start, _ = capacity.week_of(work_date)
    person = capacity.member(db, caller.org_id, target_user, start)
    if person is None:
        raise _err(404, "not_found", "Person not found")

    target = source
    added_support = False
    if target_user != source.user_id:
        target = db.query(WorkAssignment).filter(
            WorkAssignment.job_id == source.job_id, WorkAssignment.user_id == target_user,
            WorkAssignment.status == "active").first()
        if target is None:
            if not add_support:
                raise _err(422, "not_on_position",
                           f"{person.name} isn't on this position. Add them as support to move the time to them.",
                           person={"user_id": person.user_id, "name": person.name})
            require_allocator(caller)
            if not person.is_allocatable:
                raise _err(422, "not_allocatable",
                           f"{person.name} is not taking positions. An admin can change that in Setup → Team.")
            target = WorkAssignment(organization_id=caller.org_id, job_id=source.job_id, user_id=target_user,
                                    role="support", status="active", assigned_by=caller.user_id,
                                    assigned_at=datetime.utcnow())
            db.add(target)
            ensure_job_ops(db, caller.org_id, [source.job_id])
            # The card's people changed: anyone holding the old version must refresh.
            db.execute(sa.update(JobOps).where(JobOps.job_id == source.job_id)
                       .values(version=JobOps.version + 1, updated_at=datetime.utcnow())
                       .execution_options(synchronize_session=False))
            db.flush()
            added_support = True
            audit(db, actor=caller.actor, action="ops.job.assigned", subject_type="job", subject_id=source.job_id,
                  organization_id=caller.org_id,
                  detail={"user_id": target_user, "role": "support", "target": None, "via": "plan"})
            notify.position_assigned(db, org_id=caller.org_id, job_id=source.job_id, user_id=target_user,
                                     role="support", by=caller.user)

    same_person_week = target_user == source.user_id and capacity.week_of(b.work_date)[0] == start
    if not same_person_week:
        planned_after = person.planned_minutes + b.minutes
        if planned_after > person.available_minutes and not confirm_over_capacity:
            db.rollback()
            raise _over(person, planned_after)

    origin = {"user_id": source.user_id, "work_date": b.work_date.isoformat()}
    twin = db.query(WorkPlanBlock).filter(
        WorkPlanBlock.assignment_id == target.id, WorkPlanBlock.work_date == work_date,
        WorkPlanBlock.activity == b.activity, WorkPlanBlock.id != b.id).first()
    minutes = b.minutes
    if twin is not None:
        if twin.minutes + b.minutes > MAX_BLOCK_MINUTES:
            db.rollback()
            raise _err(422, "bad_minutes", "That day would have more than 12 hours of this activity on the position.")
        twin.minutes += b.minutes
        db.delete(b)
    else:
        b.assignment_id, b.work_date = target.id, work_date
    audit(db, actor=caller.actor, action="ops.plan.moved", subject_type="job", subject_id=source.job_id,
          organization_id=caller.org_id,
          detail={"block_id": block_id, "from": origin,
                  "to": {"user_id": target_user, "work_date": work_date.isoformat()},
                  "minutes": minutes, "merged": twin is not None, "added_support": added_support})
    db.commit()
    return week_plan(db, caller, start)
