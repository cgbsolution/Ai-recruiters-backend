"""
Output: work events counted by person, client or position, against plan.

Every number is a count of work_events in the period (local days in the
organization's time zone, from..to inclusive), so each total equals

    SELECT kind, count(*) FROM work_events
     WHERE organization_id = :org AND occurred_at >= :from AND occurred_at < :to
     GROUP BY kind

for an allocator, and the same restricted to user_id = :me for anyone else.
Each event belongs to exactly one row, so the rows add up to the totals.

The Talent Agent's work has its own line and work nobody is credited with
(an applicant who came through the job link) has another; neither is counted
in a person's numbers, the ratios or the targets.

Measure definitions live here (MEASURES) so the screen's tooltips and Ask
Miraa explain the numbers the same way.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from statistics import median
from typing import Dict, List, Optional, Tuple

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.job import Job
from app.models.ops import WORK_EVENT_KINDS, Client, JobOps, WorkAssignment, WorkEvent, WorkPlanBlock
from app.models.user import User
from app.ops import capacity
from app.ops.access import OpsCaller
from app.ops.board import cards, iso
from app.ops.live import live_job_ids, shown_stage
from app.refs import encode_ref

GROUPS = ("user", "client", "job")
MAX_DAYS = 366
AGENT = "agent"
NOBODY = "none"

MEASURES: Dict[str, Tuple[str, str]] = {
    "email_to_job": (
        "Email to job opened",
        "Median time from a client's email arriving to its job being opened, for jobs opened from email in "
        "this period. Shows once email intake is on."),
    "email_to_first_submission": (
        "Email to first submission",
        "Median time from a client's email arriving to the first candidate submitted on that job, for jobs "
        "whose first submission was in this period. Shows once email intake is on."),
    "submissions_vs_target": (
        "Submissions against target",
        "Candidates people submitted to clients in this period, against the weekly targets on their "
        "positions for the same days. The agent's submissions are not included."),
    "submission_to_interview": (
        "Submission to interview",
        "Client interviews recorded in this period divided by submissions recorded in this period. "
        "People only, not the agent."),
    "interview_to_offer": (
        "Interview to offer",
        "Offers recorded in this period divided by client interviews recorded in this period. "
        "People only, not the agent."),
    "unowned": (
        "Positions with no owner",
        "Open positions on the board that have no owner right now."),
    "due_48h": (
        "Due within 48 hours",
        "Positions in New or Sourcing whose first profiles are due in the next 48 hours, or are overdue, "
        "right now."),
    "planned_vs_capacity": (
        "Planned hours against capacity",
        "Hours planned on positions for the days in this period, against the working hours people have "
        "after leave (a fifth of their weekly hours per working day)."),
}


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _ratio(num: int, den: int) -> Optional[float]:
    return round(num / den, 3) if den else None


def _empty() -> Dict[str, int]:
    return {k: 0 for k in WORK_EVENT_KINDS}


def _overlap_days(lo: datetime, hi: datetime, start: Optional[datetime], end: Optional[datetime]) -> float:
    a = max(lo, start or lo)
    b = min(hi, end or hi)
    return max(0.0, (b - a).total_seconds() / 86400)


def _working_days(start: date, end: date) -> List[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < capacity.WORKDAYS:
            out.append(d)
        d += timedelta(days=1)
    return out


def output(db: Session, caller: OpsCaller, *, start: Optional[date] = None, end: Optional[date] = None,
           group: str = "user") -> dict:
    org = caller.org_id
    if group not in GROUPS:
        raise _err(422, "bad_group", "group is 'user', 'client' or 'job'.")
    today = capacity.org_today(db, org)
    if start is None and end is None:
        start, end = capacity.week_of(today)
    start = start or end
    end = end or start
    if end < start:
        raise _err(422, "bad_range", "'to' is before 'from'.")
    if (end - start).days + 1 > MAX_DAYS:
        raise _err(422, "bad_range", f"Ask for at most {MAX_DAYS} days at a time.")
    lo, hi = capacity.local_day_bounds_utc(db, org, start, end)
    me_only = not caller.can_allocate

    # ── Events ──────────────────────────────────────────────────────────────
    q = (db.query(WorkEvent.kind, WorkEvent.user_id, WorkEvent.source, WorkEvent.job_id, JobOps.client_id)
         .outerjoin(JobOps, JobOps.job_id == WorkEvent.job_id)
         .filter(WorkEvent.organization_id == org, WorkEvent.occurred_at >= lo, WorkEvent.occurred_at < hi))
    if me_only:
        q = q.filter(WorkEvent.user_id == caller.user_id)
    events = q.all()

    def line_of(user_id, source, job_id, client_id) -> str:
        if group == "user":
            if user_id is not None:
                return f"user:{user_id}"
            return AGENT if source == "agent" else NOBODY
        if group == "client":
            return f"client:{client_id}" if client_id is not None else "client:none"
        return f"job:{job_id}"

    counts: Dict[str, Dict[str, int]] = {}
    human: Dict[str, Dict[str, int]] = {}
    totals = _empty()
    for kind, user_id, source, job_id, client_id in events:
        key = line_of(user_id, source, job_id, client_id)
        counts.setdefault(key, _empty())[kind] += 1
        totals[kind] += 1
        if user_id is not None:
            human.setdefault(key, _empty())[kind] += 1

    # ── Assignments: targets and who is on what ─────────────────────────────
    aq = (db.query(WorkAssignment, JobOps.client_id)
          .outerjoin(JobOps, JobOps.job_id == WorkAssignment.job_id)
          .filter(WorkAssignment.organization_id == org, WorkAssignment.assigned_at < hi,
                  sa.or_(WorkAssignment.released_at.is_(None), WorkAssignment.released_at >= lo)))
    if me_only:
        aq = aq.filter(WorkAssignment.user_id == caller.user_id)
    assignments = aq.all()
    target_by: Dict[str, float] = {}
    positions_by: Dict[str, set] = {}
    live = {j for (j,) in db.execute(live_job_ids(org))}
    current = hi > datetime.utcnow()  # a past period keeps the targets of jobs that ended since
    for a, client_id in assignments:
        key = line_of(a.user_id, "manual", a.job_id, client_id)
        if a.status == "active" and a.job_id in live:
            positions_by.setdefault(key, set()).add(a.job_id)
        if a.target_submissions and (a.job_id in live or not current):
            share = a.target_submissions * _overlap_days(lo, hi, a.assigned_at, a.released_at) / 7
            target_by[key] = target_by.get(key, 0.0) + share

    # ── Plan blocks in the period ───────────────────────────────────────────
    bq = (db.query(WorkPlanBlock.minutes, WorkPlanBlock.work_date, WorkAssignment.user_id, WorkAssignment.job_id,
                   WorkAssignment.status, WorkAssignment.released_at, JobOps.client_id)
          .join(WorkAssignment, WorkAssignment.id == WorkPlanBlock.assignment_id)
          .outerjoin(JobOps, JobOps.job_id == WorkAssignment.job_id)
          .filter(WorkPlanBlock.organization_id == org, WorkPlanBlock.work_date >= start,
                  WorkPlanBlock.work_date <= end))
    if me_only:
        bq = bq.filter(WorkAssignment.user_id == caller.user_id)
    planned_by: Dict[str, int] = {}
    for minutes, day, user_id, job_id, status, released_at, client_id in bq.all():
        # Time planned after someone left the position never happened.
        if status != "active" and released_at is not None and day >= released_at.date():
            continue
        key = line_of(user_id, "manual", job_id, client_id)
        planned_by[key] = planned_by.get(key, 0) + minutes

    # ── Rows ────────────────────────────────────────────────────────────────
    rows: List[dict] = []
    if group == "user":
        team = capacity.team(db, org, capacity.week_of(start)[0],
                             user_ids=[caller.user_id] if me_only else None)
        members = {m.user_id: m for m in team}
        credited = {int(k[5:]) for k in counts if k.startswith("user:")}
        involved = credited | {int(k[5:]) for k in positions_by} | {int(k[5:]) for k in planned_by}
        extra = credited - set(members)
        names = dict(db.query(User.id, User.name).filter(User.id.in_(extra or {0})).all())
        for uid in sorted(set(members) | extra, key=lambda u: (members[u].name.lower() if u in members
                                                               else (names.get(u) or "").lower(), u)):
            m = members.get(uid)
            if m is not None and not (m.is_allocatable or uid in involved):
                continue
            capacity_minutes = _capacity_minutes(m, start, end) if m is not None else None
            rows.append(_row(f"user:{uid}", m.name if m else names.get(uid, "Former member"), "person",
                             counts, human, target_by, positions_by, planned_by, capacity_minutes,
                             user_id=uid))
        if not me_only:
            if AGENT in counts:
                rows.append(_row(AGENT, "Miraa (Talent Agent)", "agent", counts, human, {}, {}, {}, None))
            if NOBODY in counts:
                rows.append(_row(NOBODY, "Not credited to anyone", "none", counts, human, {}, {}, {}, None))
    elif group == "client":
        clients = {c.id: c for c in db.query(Client).filter(Client.organization_id == org)}
        keys = set(counts) | set(positions_by) | set(planned_by)
        if not me_only:
            keys |= {f"client:{cid}" for cid, c in clients.items() if c.is_active}
        def label(k: str) -> str:
            cid = k.split(":", 1)[1]
            return "No client" if cid == "none" else clients[int(cid)].name if int(cid) in clients else "Unknown"
        for k in sorted(keys, key=lambda k: (k == "client:none", label(k).lower())):
            cid = k.split(":", 1)[1]
            rows.append(_row(k, label(k), "client", counts, human, target_by, positions_by, planned_by, None,
                             client_id=None if cid == "none" else int(cid)))
    else:
        open_ids = set()
        if not me_only:
            open_ids = live
        keys = set(counts) | set(positions_by) | set(planned_by) | {f"job:{j}" for j in open_ids}
        job_ids = [int(k[4:]) for k in keys]
        jobs = {j.id: j for j in db.query(Job).filter(Job.id.in_(job_ids or [0]))}
        stages = dict(db.query(JobOps.job_id, JobOps.board_stage).filter(JobOps.job_id.in_(job_ids or [0])))
        for k in sorted(keys, key=lambda k: ((jobs.get(int(k[4:])).title or "").lower()
                                             if jobs.get(int(k[4:])) else "", int(k[4:]))):
            jid = int(k[4:])
            job = jobs.get(jid)
            rows.append(_row(k, job.title if job else "Deleted job", "job", counts, human, target_by, positions_by,
                             planned_by, None, job_ref=encode_ref("job", jid), 
                             stage=shown_stage(job.status, stages.get(jid)) if job else None))

    # ── Measures ────────────────────────────────────────────────────────────
    people = _empty()
    for key, c in human.items():
        for kind, n in c.items():
            people[kind] += n
    target_total = round(sum(target_by.values()), 1)
    planned_total = sum(planned_by.values())
    # Capacity of the people who take positions (or just me), the same for every grouping.
    capacity_total = sum(_capacity_minutes(m, start, end) for m in capacity.team(
        db, org, capacity.week_of(start)[0], allocatable_only=not me_only,
        user_ids=[caller.user_id] if me_only else None))

    all_cards = cards(db, caller)
    mine = {a.job_id for a, _ in assignments if a.status == "active"} if me_only else None
    now = datetime.utcnow()
    unowned = sum(1 for c in all_cards if c["owner"] is None and c["stage"] != "closed")
    due = sum(1 for c in all_cards if c["due_state"] in ("overdue", "soon") and (mine is None or c["id"] in mine))
    email_job, email_sub = _email_times(db, org, lo, hi, mine)

    measures = [
        _measure("email_to_job", email_job[0], "hours", count=email_job[1]),
        _measure("email_to_first_submission", email_sub[0], "hours", count=email_sub[1]),
        _measure("submissions_vs_target", people["submitted"], "count", target=target_total),
        _measure("submission_to_interview", _ratio(people["client_interview"], people["submitted"]), "ratio",
                 numerator=people["client_interview"], denominator=people["submitted"]),
        _measure("interview_to_offer", _ratio(people["offered"], people["client_interview"]), "ratio",
                 numerator=people["offered"], denominator=people["client_interview"]),
        _measure("unowned", unowned, "count"),
        _measure("due_48h", due, "count", overdue=sum(1 for c in all_cards if c["due_state"] == "overdue"
                                                    and (mine is None or c["id"] in mine))),
        _measure("planned_vs_capacity", round(planned_total / 60, 1), "hours",
                 target=round((capacity_total or 0) / 60, 1)),
    ]

    attention = []
    for c in all_cards:
        if c["stage"] == "closed" or (mine is not None and c["id"] not in mine):
            continue
        reasons = []
        if c["owner"] is None:
            reasons.append("no_owner")
        if c["due_state"] == "overdue":
            reasons.append("overdue")
        elif c["due_state"] == "soon":
            reasons.append("due_soon")
        if c["target"] and c["submitted_this_week"] < c["target"]:
            reasons.append("below_target")
        if reasons:
            attention.append({"ref": c["ref"], "title": c["title"], "client": c["client"], "owner": c["owner"],
                              "stage": c["stage"], "due_at": c["first_profiles_due_at"],
                              "submitted_this_week": c["submitted_this_week"], "target": c["target"],
                              "reasons": reasons})
    weight = {"overdue": 0, "no_owner": 1, "due_soon": 2, "below_target": 3}
    attention.sort(key=lambda a: (min(weight[r] for r in a["reasons"]), a["due_at"] or "9999", a["title"] or ""))

    return {
        "range": {"from": start.isoformat(), "to": end.isoformat(), "time_zone": str(capacity.org_zone(db, org)),
                  "from_utc": iso(lo), "to_utc": iso(hi)},
        "group": group,
        "scope": "me" if me_only else "all",
        "kinds": list(WORK_EVENT_KINDS),
        "rows": rows,
        "totals": {**totals, "target": target_total, "planned_minutes": planned_total,
                   "capacity_minutes": capacity_total},
        "people_totals": people,
        "measures": measures,
        "attention": attention[:100],
        "attention_total": len(attention),
        "generated_at": iso(now),
    }


def _capacity_minutes(m: capacity.Member, start: date, end: date) -> int:
    """Working minutes between start and end: a fifth of the weekly minutes per
    working day, none on leave."""
    leave = capacity.leave_days_between(m.leave, start, end)
    days = sum(1 for d in _working_days(start, end) if d not in leave)
    return int(round(m.weekly_minutes / capacity.WORKDAYS * days))


def _row(key: str, label: str, kind: str, counts, human, target_by, positions_by, planned_by,
         capacity_minutes: Optional[int], **extra) -> dict:
    c = counts.get(key, _empty())
    h = human.get(key, _empty())
    return {
        "key": key, "label": label, "line": kind, **extra,
        "counts": c,
        "target": round(target_by.get(key, 0.0), 1) if key in target_by else None,
        "submission_to_interview": _ratio(h["client_interview"], h["submitted"]),
        "interview_to_offer": _ratio(h["offered"], h["client_interview"]),
        "positions": len(positions_by.get(key, ())),
        "planned_minutes": planned_by.get(key, 0),
        "capacity_minutes": capacity_minutes,
    }


def _measure(key: str, value, unit: str, **extra) -> dict:
    label, definition = MEASURES[key]
    return {"key": key, "label": label, "definition": definition, "value": value, "unit": unit, **extra}


def _email_times(db: Session, org: int, lo: datetime, hi: datetime, mine: Optional[set]):
    """(median hours, n) from email received to job opened, and to first submission."""
    q = (db.query(Job.id, Job.created_at, JobOps.received_at)
         .join(JobOps, JobOps.job_id == Job.id)
         .filter(Job.organization_id == org, JobOps.received_at.isnot(None), JobOps.requirement_id.isnot(None)))
    if mine is not None:
        q = q.filter(Job.id.in_(list(mine) or [0]))
    rows = q.all()
    if not rows:
        return (None, 0), (None, 0)
    opened = [(c - r).total_seconds() / 3600 for _, c, r in rows if c and r and lo <= c < hi]
    first = dict(db.query(WorkEvent.job_id, sa.func.min(WorkEvent.occurred_at))
                 .filter(WorkEvent.organization_id == org, WorkEvent.kind == "submitted",
                         WorkEvent.job_id.in_([j for j, _, _ in rows]))
                 .group_by(WorkEvent.job_id).all())
    to_sub = [(first[j] - r).total_seconds() / 3600 for j, _, r in rows if j in first and lo <= first[j] < hi]
    pick = lambda xs: (round(median(xs), 1) if xs else None, len(xs))  # noqa: E731
    return pick(opened), pick(to_sub)
