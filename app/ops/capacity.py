"""
Team capacity: who is on the team, their weekly minutes, leave and planned work.

Weeks run Monday to Sunday in the organization's time zone (talent_settings.
timezone). Capacity is spread over the five working days, so a day of leave
takes a fifth of the week away. Only work data is read here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models.ops import RecruiterProfile, WorkAssignment, WorkPlanBlock
from app.models.user import User, UserRole
from app.ops.live import live_job_ids

DEFAULT_WEEKLY_MINUTES = 2400
WORKDAYS = 5


@dataclass
class Member:
    user_id: int
    name: str
    role: str
    can_allocate: bool
    weekly_minutes: int
    skills: List[str]
    leave: List[dict]
    is_allocatable: bool
    has_profile: bool
    leave_days: Set[date] = field(default_factory=set)
    available_minutes: int = 0
    planned_minutes: int = 0
    positions: int = 0

    @property
    def free_minutes(self) -> int:
        return max(0, self.available_minutes - self.planned_minutes)

    @property
    def over_capacity(self) -> bool:
        return self.planned_minutes >= self.available_minutes


def org_zone(db: Session, org_id: int) -> ZoneInfo:
    from app.talent.settings import get_settings, org_zone as _zone

    return _zone(get_settings(db, org_id))


def org_today(db: Session, org_id: int, now_utc: Optional[datetime] = None) -> date:
    now_utc = now_utc or datetime.utcnow()
    return now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(org_zone(db, org_id)).date()


def week_of(day: date) -> Tuple[date, date]:
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def local_day_bounds_utc(db: Session, org_id: int, start: date, end: date) -> Tuple[datetime, datetime]:
    """Naive-UTC [from, to) covering local days start..end inclusive."""
    zone = org_zone(db, org_id)
    lo = datetime(start.year, start.month, start.day, tzinfo=zone).astimezone(ZoneInfo("UTC"))
    nxt = end + timedelta(days=1)
    hi = datetime(nxt.year, nxt.month, nxt.day, tzinfo=zone).astimezone(ZoneInfo("UTC"))
    return lo.replace(tzinfo=None), hi.replace(tzinfo=None)


def _parse_day(value) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def leave_days_between(leave: Iterable[dict], start: date, end: date) -> Set[date]:
    """Working days (Mon-Fri) in [start, end] covered by any leave range."""
    days: Set[date] = set()
    for item in leave or []:
        lo = _parse_day((item or {}).get("start"))
        hi = _parse_day((item or {}).get("end")) or lo
        if lo is None or hi is None or hi < lo:
            continue
        d = max(lo, start)
        while d <= min(hi, end):
            if d.weekday() < WORKDAYS:
                days.add(d)
            d += timedelta(days=1)
    return days


def available_minutes(weekly_minutes: int, leave_days: int) -> int:
    return int(round(max(0, weekly_minutes) * max(0, WORKDAYS - leave_days) / WORKDAYS))


def team(db: Session, org_id: int, week_start: date, *, allocatable_only: bool = False,
         user_ids: Optional[Iterable[int]] = None) -> List[Member]:
    """Active members of the organization with this week's capacity, plan and
    active position count, ordered by name. Super admins are platform accounts,
    not desk staff: they are never listed (as in the admin's user list), so
    they can't be shown, planned or assigned even when attached to the org."""
    q = db.query(User).filter(User.organization_id == org_id, User.is_active.is_(True),
                              User.role != UserRole.super_admin)
    if user_ids is not None:
        q = q.filter(User.id.in_(list(user_ids) or [0]))
    users = q.order_by(sa.func.lower(User.name)).all()
    ids = [u.id for u in users]
    profiles = {p.user_id: p for p in db.query(RecruiterProfile).filter(
        RecruiterProfile.organization_id == org_id, RecruiterProfile.user_id.in_(ids or [0]))}
    week_end = week_start + timedelta(days=6)

    planned: Dict[int, int] = dict(
        db.query(WorkAssignment.user_id, sa.func.coalesce(sa.func.sum(WorkPlanBlock.minutes), 0))
        .join(WorkPlanBlock, WorkPlanBlock.assignment_id == WorkAssignment.id)
        .filter(WorkAssignment.organization_id == org_id, WorkAssignment.status == "active",
                WorkAssignment.user_id.in_(ids or [0]),
                WorkPlanBlock.work_date >= week_start, WorkPlanBlock.work_date <= week_end)
        .group_by(WorkAssignment.user_id).all()
    )
    positions: Dict[int, int] = dict(
        db.query(WorkAssignment.user_id, sa.func.count())
        .filter(WorkAssignment.organization_id == org_id, WorkAssignment.status == "active",
                WorkAssignment.user_id.in_(ids or [0]), WorkAssignment.job_id.in_(live_job_ids(org_id)))
        .group_by(WorkAssignment.user_id).all()
    )

    out: List[Member] = []
    for u in users:
        p = profiles.get(u.id)
        role = u.role.value if hasattr(u.role, "value") else str(u.role)
        allocatable = p.is_allocatable if p is not None else (u.role == UserRole.recruiter)
        if allocatable_only and not allocatable:
            continue
        weekly = p.weekly_minutes if p is not None else DEFAULT_WEEKLY_MINUTES
        leave = list(p.leave or []) if p is not None else []
        days = leave_days_between(leave, week_start, week_end)
        out.append(Member(
            user_id=u.id, name=u.name, role=role,
            can_allocate=u.role in (UserRole.admin, UserRole.super_admin) or bool(u.can_allocate),
            weekly_minutes=weekly, skills=list(p.skills or []) if p is not None else [], leave=leave,
            is_allocatable=allocatable, has_profile=p is not None, leave_days=days,
            available_minutes=available_minutes(weekly, len(days)),
            planned_minutes=int(planned.get(u.id, 0) or 0), positions=int(positions.get(u.id, 0) or 0),
        ))
    return out


def member(db: Session, org_id: int, user_id: int, week_start: date) -> Optional[Member]:
    found = team(db, org_id, week_start, user_ids=[user_id])
    return found[0] if found else None
