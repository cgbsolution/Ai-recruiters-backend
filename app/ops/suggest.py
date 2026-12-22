"""
Suggested owner for a position: a 0-100 score per allocatable person,
computed in code (no model call) from work data only.

    45  share of the position's must-have skills found in the person's skills
        or in positions they submitted to in the last 180 days
    30  free time this week after planned blocks and leave
    15  submissions to this client in the last 180 days (full marks at 5)
    10  submission-to-interview rate; neutral (5) under 10 submissions

Never reads age, gender or any other personal attribute: only recruiter
profiles (capacity, skills, leave), assignments, plan blocks and work events.
It suggests; a person assigns.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set

from sqlalchemy.orm import Session

from app.models.job import Job, JobSkill, SkillCriteria
from app.models.ops import Client, JobOps, WorkAssignment, WorkEvent
from app.models.talent import TalentJobSettings
from app.ops import capacity
from app.ops.access import OpsCaller, require_allocator

LOOKBACK = timedelta(days=180)
WEIGHTS = {"skills": 45, "time": 30, "client": 15, "rate": 10}
CLIENT_FULL_AT = 5
RATE_MIN_SUBMISSIONS = 10


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _covers(have: Set[str], need: str) -> bool:
    """A must-have is covered when a skill equals it or appears in it as a
    whole word or phrase ("python" covers "5+ years python")."""
    if need in have:
        return True
    for h in have:
        if not h:
            continue
        if re.search(rf"(?<![\w+#.]){re.escape(h)}(?![\w+#])", need) or \
                re.search(rf"(?<![\w+#.]){re.escape(need)}(?![\w+#])", h):
            return True
    return False


def must_have_skills(db: Session, job: Job) -> List[str]:
    rows = db.query(JobSkill).filter(JobSkill.job_id == job.id).all()
    names = [(s.skill or s.name or "").strip() for s in rows]
    mandatory = [(s.skill or s.name or "").strip() for s in rows
                 if s.skill_criteria in (None, SkillCriteria.all_mandatory)]
    picked = [n for n in (mandatory or names) if n]
    js = db.get(TalentJobSettings, job.id)  # read only: never create settings here
    picked += [str(m) for m in (js.must_haves or [])] if js is not None else []
    out: List[str] = []
    for n in picked:
        if _norm(n) and _norm(n) not in {_norm(x) for x in out}:
            out.append(n)
    return out


def suggestions(db: Session, caller: OpsCaller, job: Job, *, now: Optional[datetime] = None) -> dict:
    require_allocator(caller)
    org = caller.org_id
    now = now or datetime.utcnow()
    since = now - LOOKBACK
    today = capacity.org_today(db, org, now)
    week_start, _ = capacity.week_of(today)
    members = capacity.team(db, org, week_start, allocatable_only=True)
    ids = [m.user_id for m in members]

    must = must_have_skills(db, job)
    must_norm = [_norm(m) for m in must]
    ops = db.get(JobOps, job.id)
    client_id = ops.client_id if ops is not None and ops.organization_id == org else None
    client = db.get(Client, client_id) if client_id else None

    events = (db.query(WorkEvent.user_id, WorkEvent.kind, WorkEvent.job_id, JobOps.client_id)
              .outerjoin(JobOps, JobOps.job_id == WorkEvent.job_id)
              .filter(WorkEvent.organization_id == org, WorkEvent.user_id.in_(ids or [0]),
                      WorkEvent.kind.in_(("submitted", "client_interview")), WorkEvent.occurred_at >= since)
              .all())
    subs: Dict[int, int] = {}
    interviews: Dict[int, int] = {}
    to_client: Dict[int, int] = {}
    jobs_by_user: Dict[int, Set[int]] = {}
    for uid, kind, jid, cid in events:
        if kind == "submitted":
            subs[uid] = subs.get(uid, 0) + 1
            jobs_by_user.setdefault(uid, set()).add(jid)
            if client_id is not None and cid == client_id:
                to_client[uid] = to_client.get(uid, 0) + 1
        else:
            interviews[uid] = interviews.get(uid, 0) + 1

    all_jobs = set().union(*jobs_by_user.values()) if jobs_by_user else set()
    job_skills: Dict[int, Set[str]] = {}
    for jid, skill, name in db.query(JobSkill.job_id, JobSkill.skill, JobSkill.name).filter(
            JobSkill.job_id.in_(all_jobs or {0})):
        job_skills.setdefault(jid, set()).add(_norm(skill or name or ""))

    on_job = {a.user_id: a.role for a in db.query(WorkAssignment).filter(
        WorkAssignment.job_id == job.id, WorkAssignment.status == "active")}

    out = []
    for m in members:
        reasons: List[str] = []
        have = {_norm(s) for s in m.skills if _norm(s)}
        for jid in jobs_by_user.get(m.user_id, ()):
            have |= job_skills.get(jid, set())

        if must_norm:
            covered = [must[i] for i, n in enumerate(must_norm) if _covers(have, n)]
            skills_part = WEIGHTS["skills"] * len(covered) / len(must_norm)
            reasons.append(f"Covers {len(covered)} of {len(must_norm)} must-have skills"
                           + (f" ({', '.join(covered[:4])})" if covered else ""))
        else:
            skills_part = WEIGHTS["skills"] / 2
            reasons.append("The position lists no must-have skills yet, so skills count as neutral")

        if m.available_minutes > 0:
            time_part = WEIGHTS["time"] * m.free_minutes / m.available_minutes
            reasons.append(f"{round(m.free_minutes / 60, 1)} h free of {round(m.available_minutes / 60, 1)} h this week")
        else:
            time_part = 0.0
            reasons.append("No working time left this week (leave or zero capacity)")

        if client is None:
            client_part = 0.0
            reasons.append("No client is set on this position")
        else:
            n = to_client.get(m.user_id, 0)
            client_part = WEIGHTS["client"] * min(n, CLIENT_FULL_AT) / CLIENT_FULL_AT
            reasons.append(f"{n} submission{'s' if n != 1 else ''} to {client.name} in the last 180 days")

        s, i = subs.get(m.user_id, 0), interviews.get(m.user_id, 0)
        if s < RATE_MIN_SUBMISSIONS:
            rate_part = WEIGHTS["rate"] / 2
            reasons.append(f"{s} submission{'s' if s != 1 else ''} in 180 days: too few to use the interview rate")
        else:
            rate = min(1.0, i / s)
            rate_part = WEIGHTS["rate"] * rate
            reasons.append(f"Interview rate {round(rate * 100)}% ({i} of {s} submissions)")

        parts = {"skills": round(skills_part, 1), "time": round(time_part, 1), "client": round(client_part, 1),
                 "rate": round(rate_part, 1)}
        out.append({
            "user_id": m.user_id, "name": m.name,
            "score": int(round(skills_part + time_part + client_part + rate_part)),
            "parts": parts, "reasons": reasons,
            "free_minutes": m.free_minutes, "available_minutes": m.available_minutes,
            "planned_minutes": m.planned_minutes, "positions": m.positions, "over_capacity": m.over_capacity,
            "on_position": on_job.get(m.user_id),
        })
    out.sort(key=lambda r: (-r["score"], r["name"].lower()))
    return {"job_id": job.id, "must_haves": must, "weights": WEIGHTS, "suggestions": out}
