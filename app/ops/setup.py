"""
Control Center setup: clients and their email domains, team capacity and
skills, and the per-organization switches. Admins only (checked by callers
through app.ops.access); every write is audited in the same transaction.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.job import Job
from app.models.ops import Client, JobOps, RecruiterProfile
from app.models.user import User, UserRole
from app.ops import capacity
from app.ops.access import OpsCaller, ops_flags, require_admin, set_ops_flags
from app.ops.live import is_live
from app.ops.domains import DomainError, clean_domains
from app.talent.audit import audit

MAX_SKILLS = 60
MAX_LEAVE_RANGES = 60


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


# ── Clients ─────────────────────────────────────────────────────────────────

def client_out(c: Client, open_positions: int = 0) -> dict:
    return {"id": c.id, "name": c.name, "email_domains": list(c.email_domains or []), "priority": c.priority,
            "first_profiles_sla_hours": c.first_profiles_sla_hours, "is_active": c.is_active,
            "open_positions": open_positions}


def list_clients(db: Session, caller: OpsCaller) -> List[dict]:
    require_admin(caller)
    counts = dict(db.query(JobOps.client_id, sa.func.count()).join(Job, Job.id == JobOps.job_id)
                  .filter(JobOps.organization_id == caller.org_id, JobOps.client_id.isnot(None),
                          is_live())
                  .group_by(JobOps.client_id).all())
    rows = (db.query(Client).filter(Client.organization_id == caller.org_id)
            .order_by(Client.is_active.desc(), sa.func.lower(Client.name)).all())
    return [client_out(c, int(counts.get(c.id, 0))) for c in rows]


def _client_or_404(db: Session, caller: OpsCaller, client_id: int) -> Client:
    c = db.get(Client, client_id)
    if c is None or c.organization_id != caller.org_id:
        raise _err(404, "not_found", "Client not found")
    return c


def _check_client(db: Session, caller: OpsCaller, data: Dict[str, Any], current: Optional[Client]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if "name" in data:
        name = " ".join(str(data["name"] or "").split())
        if not name or len(name) > 200:
            raise _err(422, "bad_name", "A client needs a name of up to 200 characters.")
        clash = db.query(Client.id).filter(Client.organization_id == caller.org_id,
                                           sa.func.lower(Client.name) == name.lower())
        if current is not None:
            clash = clash.filter(Client.id != current.id)
        if clash.first():
            raise _err(409, "duplicate_name", f"There is already a client called {name}.")
        out["name"] = name
    if "email_domains" in data:
        try:
            domains = clean_domains(data["email_domains"] or [])
        except DomainError as e:
            raise _err(422, "bad_domain", str(e))
        others = db.query(Client).filter(Client.organization_id == caller.org_id)
        if current is not None:
            others = others.filter(Client.id != current.id)
        for other in others:
            taken = set(domains) & set(other.email_domains or [])
            if taken:
                raise _err(409, "domain_taken", f"{sorted(taken)[0]} already belongs to {other.name}. "
                                                "A domain can identify only one client.")
        out["email_domains"] = domains
    if "priority" in data:
        if data["priority"] not in (1, 2, 3):
            raise _err(422, "bad_priority", "Priority is 1 (high), 2 (normal) or 3 (low).")
        out["priority"] = data["priority"]
    if "first_profiles_sla_hours" in data:
        hours = data["first_profiles_sla_hours"]
        if not isinstance(hours, int) or not 1 <= hours <= 720:
            raise _err(422, "bad_sla", "The first-profiles SLA is between 1 and 720 hours.")
        out["first_profiles_sla_hours"] = hours
    if "is_active" in data:
        out["is_active"] = bool(data["is_active"])
    return out


def create_client(db: Session, caller: OpsCaller, data: Dict[str, Any]) -> dict:
    require_admin(caller)
    if not data.get("name"):
        raise _err(422, "bad_name", "A client needs a name.")
    values = _check_client(db, caller, data, None)
    c = Client(organization_id=caller.org_id, name=values["name"], email_domains=values.get("email_domains", []),
               priority=values.get("priority", 2), first_profiles_sla_hours=values.get("first_profiles_sla_hours", 48),
               is_active=values.get("is_active", True))
    db.add(c)
    db.flush()
    audit(db, actor=caller.actor, action="ops.client.created", subject_type="client", subject_id=c.id,
          organization_id=caller.org_id, detail={"domains": len(c.email_domains or [])})
    db.commit()
    return client_out(c)


def update_client(db: Session, caller: OpsCaller, client_id: int, data: Dict[str, Any]) -> dict:
    require_admin(caller)
    c = _client_or_404(db, caller, client_id)
    values = _check_client(db, caller, data, c)
    for k, v in values.items():
        setattr(c, k, v)
    audit(db, actor=caller.actor, action="ops.client.updated", subject_type="client", subject_id=c.id,
          organization_id=caller.org_id, detail={"changed": sorted(values)})
    db.commit()
    return client_out(c)


# ── Team ────────────────────────────────────────────────────────────────────

def member_out(m: capacity.Member) -> dict:
    return {"user_id": m.user_id, "name": m.name, "role": m.role, "can_allocate": m.can_allocate,
            "weekly_minutes": m.weekly_minutes, "skills": m.skills, "leave": m.leave,
            "is_allocatable": m.is_allocatable, "has_profile": m.has_profile,
            "available_minutes": m.available_minutes, "planned_minutes": m.planned_minutes,
            "positions": m.positions}


def list_team(db: Session, caller: OpsCaller) -> List[dict]:
    require_admin(caller)
    week_start, _ = capacity.week_of(capacity.org_today(db, caller.org_id))
    return [member_out(m) for m in capacity.team(db, caller.org_id, week_start)]


def _clean_leave(items: Any) -> List[dict]:
    out = []
    for item in items or []:
        try:
            start = date.fromisoformat(str(item.get("start"))[:10])
            end = date.fromisoformat(str(item.get("end") or item.get("start"))[:10])
        except (AttributeError, TypeError, ValueError):
            raise _err(422, "bad_leave", "Leave needs a start and end date (YYYY-MM-DD).")
        if end < start:
            raise _err(422, "bad_leave", "Leave can't end before it starts.")
        if (end - start).days > 366:
            raise _err(422, "bad_leave", "A single leave range can't be longer than a year.")
        out.append({"start": start.isoformat(), "end": end.isoformat()})
    if len(out) > MAX_LEAVE_RANGES:
        raise _err(422, "bad_leave", f"Keep it to {MAX_LEAVE_RANGES} leave ranges.")
    return sorted(out, key=lambda r: r["start"])


def _clean_skills(items: Any) -> List[str]:
    out: List[str] = []
    for s in items or []:
        s = " ".join(str(s or "").split())[:60]
        if s and s.lower() not in {x.lower() for x in out}:
            out.append(s)
    if len(out) > MAX_SKILLS:
        raise _err(422, "bad_skills", f"Keep it to {MAX_SKILLS} skills.")
    return out


def update_member(db: Session, caller: OpsCaller, user_id: int, data: Dict[str, Any]) -> dict:
    require_admin(caller)
    user = db.get(User, user_id)
    if (user is None or user.organization_id != caller.org_id or not user.is_active
            or user.role == UserRole.super_admin):
        raise _err(404, "not_found", "Person not found")
    changed: List[str] = []
    if "can_allocate" in data:
        user.can_allocate = bool(data["can_allocate"])
        changed.append("can_allocate")
    profile_fields = {k for k in ("weekly_minutes", "skills", "leave", "is_allocatable") if k in data}
    if profile_fields:
        p = db.query(RecruiterProfile).filter(RecruiterProfile.user_id == user.id).first()
        if p is None:
            # Defaults must match capacity.team() so creating the row changes nothing unasked.
            p = RecruiterProfile(organization_id=caller.org_id, user_id=user.id,
                                 weekly_minutes=capacity.DEFAULT_WEEKLY_MINUTES, skills=[], leave=[],
                                 is_allocatable=user.role == UserRole.recruiter)
            db.add(p)
        if "weekly_minutes" in data:
            minutes = data["weekly_minutes"]
            if not isinstance(minutes, int) or not 0 <= minutes <= 6000:
                raise _err(422, "bad_minutes", "Weekly capacity is between 0 and 6000 minutes (100 hours).")
            p.weekly_minutes = minutes
        if "skills" in data:
            p.skills = _clean_skills(data["skills"])
        if "leave" in data:
            p.leave = _clean_leave(data["leave"])
        if "is_allocatable" in data:
            p.is_allocatable = bool(data["is_allocatable"])
        changed += sorted(profile_fields)
    db.flush()
    audit(db, actor=caller.actor, action="ops.team.updated", subject_type="user", subject_id=user.id,
          organization_id=caller.org_id, detail={"changed": changed})
    db.commit()
    week_start, _ = capacity.week_of(capacity.org_today(db, caller.org_id))
    m = capacity.member(db, caller.org_id, user.id, week_start)
    return member_out(m)


# ── Switches ────────────────────────────────────────────────────────────────

def get_switches(db: Session, caller: OpsCaller) -> dict:
    return {"flags": ops_flags(db, caller.org_id),
            "me": {"user_id": caller.user_id, "is_admin": caller.is_admin, "can_allocate": caller.can_allocate}}


def set_switches(db: Session, caller: OpsCaller, changes: Dict[str, bool]) -> dict:
    require_admin(caller)
    flags = set_ops_flags(db, caller.org_id, changes)
    audit(db, actor=caller.actor, action="ops.settings.updated", subject_type="org", subject_id=caller.org_id,
          organization_id=caller.org_id, detail={"flags": {k: bool(v) for k, v in changes.items()}})
    db.commit()
    return {"flags": flags,
            "me": {"user_id": caller.user_id, "is_admin": caller.is_admin, "can_allocate": caller.can_allocate}}
