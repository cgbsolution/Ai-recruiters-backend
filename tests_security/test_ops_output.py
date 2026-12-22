"""
Operations Control Center, phase 2: work events, the submitted step, the week
plan, output and the backfill.

Acceptance: output totals equal a direct SQL count on seeded data, and running
the backfill twice changes nothing.

Also: candidate changes are credited to whoever made them, once; the agent's
work stays on its own line; plan edits respect owners, capacity and leave;
every new endpoint answers 404 to another tenant and refuses the wrong role.

Uses its own organizations so other modules' tenants stay untouched.
"""
import random
import secrets
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Candidate, Job, Organization, User, UserRole
from app.models.job import JobStatus
from app.models.ops import JobOps, WorkAssignment, WorkEvent, WorkPlanBlock
from app.models.resume_metadata import ResumeMetadata
from app.models.talent import AuditLog, JobMatch, TalentApproval
from app.ops import backfill, events
from app.ops.credit import credit_session
from app.refs import encode_ref

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")


def _headers(u):
    return {"Authorization": f"Bearer {create_access_token(u.id, u.role.value, u.organization_id)}"}


class W:
    pass


@pytest.fixture(scope="module")
def desk(client, world):
    tag = secrets.token_hex(3)
    with SessionLocal() as db:
        org_e = Organization(name=f"Desk Org {tag}", domain=f"desk{tag}.test", is_active=True)
        org_f = Organization(name=f"Far Org {tag}", domain=f"far{tag}.test", is_active=True)
        db.add_all([org_e, org_f])
        db.flush()

        def user(name, role, org, **kw):
            u = User(name=name, email=f"{name.lower()}.{tag}@{org.domain}", role=role, organization_id=org.id,
                     password_hash=hash_password("correct-horse-battery"), is_active=True, is_email_verified=True,
                     **kw)
            db.add(u)
            db.flush()
            return u

        people = dict(
            admin_e=user("Asha", UserRole.admin, org_e),
            lead_e=user("Lena", UserRole.recruiter, org_e, can_allocate=True),
            rec1=user("Ravi", UserRole.recruiter, org_e),
            rec2=user("Rina", UserRole.recruiter, org_e),
            outsider=user("Omar", UserRole.recruiter, org_e),
            admin_f=user("Faye", UserRole.admin, org_f),
            rec_f=user("Fred", UserRole.recruiter, org_f),
        )

        def job(title, org):
            j = Job(title=title, department="Delivery", location="Pune", job_type="Full-time",
                    status=JobStatus.open, organization_id=org.id, openings=1)
            db.add(j)
            db.flush()
            return j

        jobs = dict(job_a=job("Salesforce Developer", org_e), job_b=job("Java Lead", org_e),
                    job_c=job("Data Engineer", org_e), job_f=job("Their Job", org_f))
        db.commit()
        w = W()
        for k, v in {**people, **jobs}.items():
            setattr(w, k, v.id)
        w.emails = {k: v.email for k, v in people.items()}
        w.org_e, w.org_f = org_e.id, org_f.id
    for name in w.emails:
        with SessionLocal() as db:
            setattr(w, f"h_{name}", _headers(db.get(User, getattr(w, name))))
    for name in ("job_a", "job_b", "job_c", "job_f"):
        setattr(w, f"{name}_ref", encode_ref("job", getattr(w, name)))
    w.tag = tag

    # Positions: job_a owned by Ravi (target 4) with Rina supporting (target 2), job_b owned by Lena.
    assert client.get("/ops/board", headers=w.h_admin_e).status_code == 200
    assert client.get("/ops/board", headers=w.h_admin_f).status_code == 200
    r = client.post("/ops/clients", headers=w.h_admin_e, json={"name": f"Acme {tag}"})
    assert r.status_code == 201, r.text
    w.client_e = r.json()["id"]
    v = _card(client, w, w.job_a_ref)["version"]
    assert client.patch(f"/ops/jobs/{w.job_a_ref}", headers=w.h_admin_e,
                        json={"client_id": w.client_e, "version": v}).status_code == 200
    for ref, uid, role, target in ((w.job_a_ref, w.rec1, "owner", 4), (w.job_a_ref, w.rec2, "support", 2),
                                   (w.job_b_ref, w.lead_e, "owner", None)):
        v = _card(client, w, ref)["version"]
        r = client.post(f"/ops/jobs/{ref}/assign", headers=w.h_admin_e,
                        json={"user_id": uid, "role": role, "target": target, "version": v})
        assert r.status_code == 200, r.text
    with SessionLocal() as db:
        w.asg = {(a.job_id, a.user_id): a.id for a in db.query(WorkAssignment).filter(
            WorkAssignment.organization_id == w.org_e, WorkAssignment.status == "active")}
    w.week_start = _monday(_today_ist())
    return w


def _today_ist() -> date:
    return datetime.now(UTC).astimezone(IST).date()


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _bounds(start: date, end: date):
    """Naive-UTC [from, to) for IST local days, computed independently of app code."""
    lo = datetime(start.year, start.month, start.day, tzinfo=IST).astimezone(UTC).replace(tzinfo=None)
    n = end + timedelta(days=1)
    hi = datetime(n.year, n.month, n.day, tzinfo=IST).astimezone(UTC).replace(tzinfo=None)
    return lo, hi


def _card(client, w, ref, headers=None):
    r = client.get(f"/ops/jobs/{ref}", headers=headers or w.h_admin_e)
    assert r.status_code == 200, r.text
    return r.json()["card"]


def _add(client, headers, job_ref, name=None, email=None):
    name = name or f"Person {secrets.token_hex(3)}"
    email = email or f"{secrets.token_hex(5)}@mailbox.co"
    r = client.post("/candidates/", json={"name": name, "email": email, "job_id": job_ref}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _events(**filters):
    with SessionLocal() as db:
        q = db.query(WorkEvent)
        for k, v in filters.items():
            q = q.filter(getattr(WorkEvent, k) == v) if v is not None else q.filter(getattr(WorkEvent, k).is_(None))
        return [(e.kind, e.user_id, e.source, e.job_id, e.candidate_id) for e in q.order_by(WorkEvent.id)]


def _promote(client, headers, cand_id, stage):
    r = client.post(f"/candidates/{encode_ref('candidate', cand_id)}/promote", headers=headers, json={"stage": stage})
    assert r.status_code == 200, r.text


# ── Work events from candidate changes ──────────────────────────────────────

def test_adding_a_candidate_credits_the_person_who_added_it(client, desk):
    cid = _add(client, desk.h_lead_e, desk.job_b_ref)
    assert _events(candidate_id=cid) == [("sourced", desk.lead_e, "manual", desk.job_b, cid)]


def test_stage_changes_are_credited_and_moving_back_and_forth_counts_once(client, desk):
    cid = _add(client, desk.h_rec1, desk.job_a_ref)
    _promote(client, desk.h_rec1, cid, "Panel Round")
    _promote(client, desk.h_rec1, cid, "Candidates")
    _promote(client, desk.h_rec2, cid, "Panel Round")  # back again, by someone else: still one interview
    _promote(client, desk.h_rec1, cid, "Offer-Made")
    r = client.post(f"/candidates/{encode_ref('candidate', cid)}/hire", headers=desk.h_rec1, json={})
    assert r.status_code == 200, r.text
    got = _events(candidate_id=cid)
    assert [k for k, *_ in got] == ["sourced", "client_interview", "offered", "joined"]
    assert {u for _, u, *_ in got} == {desk.rec1}
    assert {s for _, _, s, *_ in got} == {"manual"}

    other = _add(client, desk.h_rec2, desk.job_a_ref)
    _promote(client, desk.h_rec2, other, "Rejected")
    _promote(client, desk.h_rec2, other, "Candidates")
    _promote(client, desk.h_rec2, other, "Rejected")
    assert [k for k, *_ in _events(candidate_id=other)] == ["sourced", "rejected"]


def test_hiring_someone_does_not_turn_their_other_applications_into_offers(client, desk):
    email = f"{secrets.token_hex(5)}@mailbox.co"
    in_a = _add(client, desk.h_rec1, desk.job_a_ref, email=email)
    in_b = _add(client, desk.h_lead_e, desk.job_b_ref, email=email)
    r = client.post(f"/candidates/{encode_ref('candidate', in_a)}/hire", headers=desk.h_rec1,
                    json={"job_id": desk.job_a_ref})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.get(Candidate, in_b).candidate_stage == "Offer-Made"  # what the hire endpoint does
    assert [k for k, *_ in _events(candidate_id=in_b)] == ["sourced"]
    assert [k for k, *_ in _events(candidate_id=in_a)] == ["sourced", "offered", "joined"]


def test_work_saved_without_a_signed_in_person_is_credited_from_added_by(client, desk):
    with SessionLocal() as db:
        imported = Candidate(name="Imported", email=f"{secrets.token_hex(4)}@mailbox.co", job_id=desk.job_a,
                             added_by=desk.emails["rec2"].upper())  # emails match case-insensitively
        by_agent = Candidate(name="Found", email=f"{secrets.token_hex(4)}@mailbox.co", job_id=desk.job_a,
                             added_by="talent-agent")
        stranger = Candidate(name="Stranger", email=f"{secrets.token_hex(4)}@mailbox.co", job_id=desk.job_a,
                             added_by="someone@elsewhere.co")
        foreign = Candidate(name="Foreign", email=f"{secrets.token_hex(4)}@mailbox.co", job_id=desk.job_a,
                            added_by=desk.emails["rec_f"])
        applicant = Candidate(name="Applicant", email=f"{secrets.token_hex(4)}@mailbox.co", job_id=desk.job_a)
        db.add_all([imported, by_agent, stranger, foreign, applicant])
        db.commit()
        ids = [c.id for c in (imported, by_agent, stranger, foreign, applicant)]
    got = [_events(candidate_id=i) for i in ids]
    assert got[0] == [("sourced", desk.rec2, "manual", desk.job_a, ids[0])]
    assert got[1] == [("sourced", None, "agent", desk.job_a, ids[1])]
    assert got[2] == [("sourced", None, "manual", desk.job_a, ids[2])]
    assert got[3] == [("sourced", None, "manual", desk.job_a, ids[3])]  # another tenant's person: nobody
    assert got[4] == [("sourced", None, "manual", desk.job_a, ids[4])]


def test_a_person_from_another_organization_is_never_credited(client, desk):
    with SessionLocal() as db:
        credit_session(db, desk.rec_f)
        c = Candidate(name="Cross", email=f"{secrets.token_hex(4)}@mailbox.co", job_id=desk.job_a)
        db.add(c)
        db.commit()
        cid = c.id
    assert _events(candidate_id=cid) == [("sourced", None, "manual", desk.job_a, cid)]


# ── The submitted step ──────────────────────────────────────────────────────

def test_marking_submitted_credits_the_person_once_and_counts_on_the_card(client, desk):
    before = _card(client, desk, desk.job_a_ref)["submitted_this_week"]
    cid = _add(client, desk.h_rec1, desk.job_a_ref)
    ref = encode_ref("candidate", cid)
    first = client.post(f"/ops/candidates/{ref}/submitted", headers=desk.h_rec1)
    again = client.post(f"/ops/candidates/{ref}/submitted", headers=desk.h_rec2)
    assert first.status_code == 200, first.text
    assert first.json()["recorded"] is True and first.json()["submitted"]["by"] == "Ravi"
    assert again.status_code == 200 and again.json()["recorded"] is False
    assert again.json()["submitted"]["by"] == "Ravi"  # still credited to who did it first
    assert [(k, u) for k, u, *_ in _events(candidate_id=cid)] == [("sourced", desk.rec1), ("submitted", desk.rec1)]
    assert _card(client, desk, desk.job_a_ref)["submitted_this_week"] == before + 1
    with SessionLocal() as db:
        n = db.query(AuditLog).filter(AuditLog.action == "ops.candidate.submitted",
                                      AuditLog.subject_id == str(cid)).count()
    assert n == 1

    listed = client.get(f"/ops/jobs/{desk.job_a_ref}/candidates", headers=desk.h_outsider)
    assert listed.status_code == 200
    assert listed.json()["can_mark_submitted"] is False
    row = next(c for c in listed.json()["candidates"] if c["ref"] == ref)
    assert row["submitted"]["by"] == "Ravi"


def test_only_the_position_people_and_allocators_can_mark_submitted(client, desk):
    def mark(headers, job_ref):
        cid = _add(client, desk.h_admin_e, job_ref)
        return client.post(f"/ops/candidates/{encode_ref('candidate', cid)}/submitted", headers=headers)

    assert mark(desk.h_rec2, desk.job_a_ref).status_code == 200  # supporter
    assert mark(desk.h_lead_e, desk.job_a_ref).status_code == 200  # allocator
    refused = mark(desk.h_outsider, desk.job_a_ref)
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "not_on_position"
    assert mark(desk.h_rec1, desk.job_b_ref).status_code == 403  # owns job_a, not job_b


def test_the_agents_submission_is_its_own_line_and_never_a_persons(client, desk):
    from app.talent import decisions

    before = _card(client, desk, desk.job_b_ref)["submitted_this_week"]

    def lines():
        rows = client.get("/ops/output", headers=desk.h_admin_e).json()["rows"]
        agent = next((r for r in rows if r["line"] == "agent"), None)
        lena = next(r for r in rows if r.get("user_id") == desk.lead_e)
        return (agent["counts"]["submitted"] if agent else 0), lena["counts"]["submitted"]

    agent_before, lena_before = lines()
    with SessionLocal() as db:
        profile = ResumeMetadata(organization_id=desk.org_e, candidate_email=f"{secrets.token_hex(4)}@mailbox.co",
                                 candidate_name="Agent Find")
        db.add(profile)
        db.flush()
        match = JobMatch(job_id=desk.job_b, profile_id=profile.id, organization_id=desk.org_e, status="ranked")
        db.add(match)
        db.commit()
        decisions.submit_to_client(db, match, db.get(User, desk.lead_e), note=None)
        match_id = match.id
    got = _events(match_id=match_id)
    assert got == [("submitted", None, "agent", desk.job_b, None)]
    assert _card(client, desk, desk.job_b_ref)["submitted_this_week"] == before  # people only
    # Lena approved it, but the agent did the work: it goes on the agent's line, not hers.
    assert lines() == (agent_before + 1, lena_before)


# ── Output: acceptance ──────────────────────────────────────────────────────

def _seed_events(w):
    """60 events over the last nine weeks, credited to people, the agent and nobody,
    on positions with a client, without one, and without a job_ops row."""
    rng = random.Random(7)
    with SessionLocal() as db:
        bare = Job(title="No Desk Row", department="Delivery", location="Pune", job_type="Full-time",
                   status=JobStatus.open, organization_id=w.org_e, openings=1)
        db.add(bare)
        db.commit()
        w.job_bare = bare.id
        now = datetime.utcnow()
        rows = []
        for i in range(60):
            who = rng.choice([w.rec1, w.rec2, w.lead_e, "agent", None])
            row = events.event_row(
                org_id=w.org_e, job_id=rng.choice([w.job_a, w.job_b, w.job_c, w.job_bare]),
                kind=rng.choice(["sourced", "submitted", "submitted", "client_interview", "offered", "rejected"]),
                user_id=who if isinstance(who, int) else None, source="agent" if who == "agent" else "manual",
                occurred_at=now - timedelta(minutes=rng.randint(0, 63 * 24 * 60)))
            row["dedupe_key"] = f"seed:{w.tag}:{i}"
            rows.append(row)
        events.insert_rows(db.connection(), rows)
        db.commit()


def _sql_counts(org_id, lo, hi, user_id=None):
    sql = ("SELECT kind, count(*) FROM work_events WHERE organization_id = :o "
           "AND occurred_at >= :lo AND occurred_at < :hi")
    params = {"o": org_id, "lo": lo, "hi": hi}
    if user_id is not None:
        sql += " AND user_id = :u"
        params["u"] = user_id
    with SessionLocal() as db:
        return dict(db.execute(sa.text(sql + " GROUP BY kind"), params).all())


def test_output_totals_equal_a_direct_sql_count(client, desk):
    _seed_events(desk)
    today = _today_ist()
    ranges = [(desk.week_start, desk.week_start + timedelta(days=6)),           # this week
              (desk.week_start - timedelta(days=7), desk.week_start - timedelta(days=1)),  # last week
              (today.replace(day=1), today),                                         # month to date
              (today - timedelta(days=70), today)]                                   # everything seeded
    checked = 0
    for start, end in ranges:
        lo, hi = _bounds(start, end)
        for headers, me in ((desk.h_admin_e, None), (desk.h_rec1, desk.rec1)):
            want = _sql_counts(desk.org_e, lo, hi, me)
            for group in ("user", "client", "job"):
                r = client.get("/ops/output", headers=headers,
                               params={"from": start.isoformat(), "to": end.isoformat(), "group": group})
                assert r.status_code == 200, r.text
                body = r.json()
                for kind in body["kinds"]:
                    assert body["totals"][kind] == want.get(kind, 0), (start, end, group, me, kind)
                    # every event sits in exactly one row
                    assert sum(row["counts"][kind] for row in body["rows"]) == body["totals"][kind]
                checked += 1
    assert checked == 24
    assert sum(_sql_counts(desk.org_e, *_bounds(today - timedelta(days=70), today)).values()) > 60


def test_weeks_follow_the_organizations_time_zone(client, desk):
    # Sunday 7 June 2026 23:30 in India is 18:00 UTC; Monday 00:30 is 19:00 UTC.
    with SessionLocal() as db:
        rows = []
        for i, at in enumerate((datetime(2026, 6, 7, 18, 0), datetime(2026, 6, 7, 19, 0))):
            row = events.event_row(org_id=desk.org_e, job_id=desk.job_c, kind="sourced", user_id=desk.rec2,
                                   source="manual", occurred_at=at)
            row["dedupe_key"] = f"tz:{desk.tag}:{i}"
            rows.append(row)
        events.insert_rows(db.connection(), rows)
        db.commit()

    def count(start, end):
        body = client.get("/ops/output", headers=desk.h_admin_e,
                          params={"from": start, "to": end, "group": "job"}).json()
        return next(r for r in body["rows"] if r["job_ref"] == desk.job_c_ref)["counts"]["sourced"]

    assert count("2026-06-01", "2026-06-07") == 1
    assert count("2026-06-08", "2026-06-14") == 1
    assert count("2026-06-07", "2026-06-07") == 1
    assert count("2026-06-08", "2026-06-08") == 1


def test_recruiters_see_only_their_own_work(client, desk):
    body = client.get("/ops/output", headers=desk.h_rec2, params={"group": "user"}).json()
    assert body["scope"] == "me"
    assert [r["user_id"] for r in body["rows"]] == [desk.rec2]
    assert not any(r["line"] in ("agent", "none") for r in body["rows"])
    for group in ("client", "job"):
        body = client.get("/ops/output", headers=desk.h_rec2, params={"group": group}).json()
        lo, hi = _bounds(desk.week_start, desk.week_start + timedelta(days=6))
        assert body["totals"]["sourced"] == _sql_counts(desk.org_e, lo, hi, desk.rec2).get("sourced", 0)


def test_measures_explain_themselves_and_count_people_only(client, desk):
    body = client.get("/ops/output", headers=desk.h_admin_e).json()
    measures = {m["key"]: m for m in body["measures"]}
    assert set(measures) == {"email_to_job", "email_to_first_submission", "submissions_vs_target",
                             "submission_to_interview", "interview_to_offer", "unowned", "due_48h",
                             "planned_vs_capacity"}
    assert all(m["definition"] for m in measures.values())
    assert measures["email_to_job"]["value"] is None  # no email intake yet
    people = body["people_totals"]
    agent = next((r for r in body["rows"] if r["line"] == "agent"), None)
    assert measures["submissions_vs_target"]["value"] == people["submitted"]
    assert people["submitted"] + (agent["counts"]["submitted"] if agent else 0) + sum(
        r["counts"]["submitted"] for r in body["rows"] if r["line"] == "none") == body["totals"]["submitted"]
    # Weekly targets 4 (Ravi) and 2 (Rina) on job_a, prorated by the days they held it this week.
    ravi = next(r for r in body["rows"] if r.get("user_id") == desk.rec1)
    assert 0 < ravi["target"] <= 4
    assert body["attention"] and all(a["reasons"] for a in body["attention"])


def test_output_checks_its_inputs(client, desk):
    bad = [{"group": "team"}, {"from": "2026-06-10", "to": "2026-06-01"}, {"from": "2024-01-01", "to": "2026-01-01"}]
    for params in bad:
        assert client.get("/ops/output", headers=desk.h_admin_e, params=params).status_code == 422, params


# ── Week plan ───────────────────────────────────────────────────────────────

def _plan(client, headers, asg, blocks, week_start, **kw):
    return client.put(f"/ops/assignments/{asg}/plan", headers=headers,
                      json={"week_start": week_start.isoformat(), "blocks": blocks, **kw})


def _block(day, minutes=120, activity="sourcing", note=None):
    return {"work_date": day.isoformat(), "minutes": minutes, "activity": activity, "note": note}


def test_the_owner_plans_time_on_their_position_and_others_cannot(client, desk):
    wk = desk.week_start
    ravi, rina = desk.asg[(desk.job_a, desk.rec1)], desk.asg[(desk.job_a, desk.rec2)]
    assert _plan(client, desk.h_rec1, ravi, [_block(wk), _block(wk + timedelta(days=1), 60, "screening")],
                 wk).status_code == 200
    assert _plan(client, desk.h_rec1, rina, [_block(wk + timedelta(days=2), 90)], wk).status_code == 200
    for headers in (desk.h_rec2, desk.h_outsider):
        r = _plan(client, headers, ravi, [_block(wk)], wk)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "not_owner"
    body = client.get("/ops/plan", headers=desk.h_outsider, params={"week": wk.isoformat()}).json()
    mine = [b for b in body["blocks"] if b["assignment_id"] == ravi]
    assert sorted((b["work_date"], b["minutes"], b["activity"]) for b in mine) == [
        (wk.isoformat(), 120, "sourcing"), ((wk + timedelta(days=1)).isoformat(), 60, "screening")]
    assert all(not b["can_edit"] for b in body["blocks"])
    ravi_row = next(p for p in body["people"] if p["user_id"] == desk.rec1)
    assert ravi_row["planned_minutes"] == 180
    assert ravi_row["days"][0]["planned_minutes"] == 120


def test_plan_blocks_are_checked(client, desk):
    wk, asg = desk.week_start, desk.asg[(desk.job_b, desk.lead_e)]
    cases = [([_block(wk + timedelta(days=7))], "bad_date"), ([_block(wk, minutes=10)], "bad_minutes"),
             ([_block(wk, minutes=721)], "bad_minutes"), ([_block(wk, activity="lunch")], "bad_activity"),
             ([_block(wk), _block(wk, minutes=30)], "duplicate_block")]
    for blocks, code in cases:
        r = _plan(client, desk.h_lead_e, asg, blocks, wk)
        assert r.status_code == 422 and r.json()["detail"]["code"] == code, (blocks, r.text)


def test_planning_past_capacity_needs_confirmation(client, desk):
    wk, asg = desk.week_start, desk.asg[(desk.job_b, desk.lead_e)]
    assert client.put(f"/ops/team/{desk.lead_e}", headers=desk.h_admin_e,
                      json={"weekly_minutes": 300}).status_code == 200
    blocks = [_block(wk + timedelta(days=i), 120) for i in range(3)]
    refused = _plan(client, desk.h_lead_e, asg, blocks, wk)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "over_capacity"
    ok = _plan(client, desk.h_lead_e, asg, blocks, wk, confirm_over_capacity=True)
    assert ok.status_code == 200
    lena = next(p for p in ok.json()["people"] if p["user_id"] == desk.lead_e)
    assert lena["planned_minutes"] == 360 and lena["over_capacity"] is True
    # Taking time away never needs confirming.
    assert _plan(client, desk.h_lead_e, asg, blocks[:1], wk).status_code == 200
    assert client.put(f"/ops/team/{desk.lead_e}", headers=desk.h_admin_e,
                      json={"weekly_minutes": 2400}).status_code == 200


def test_moving_a_block_between_days_and_people(client, desk):
    wk = desk.week_start
    ravi = desk.asg[(desk.job_a, desk.rec1)]
    body = _plan(client, desk.h_rec1, ravi, [_block(wk, 60, "follow_up"), _block(wk + timedelta(days=3), 30,
                                                                                   "follow_up")], wk).json()
    first = next(b for b in body["blocks"] if b["assignment_id"] == ravi and b["work_date"] == wk.isoformat()
                 and b["activity"] == "follow_up")

    moved = client.post(f"/ops/plan-blocks/{first['id']}/move", headers=desk.h_rec1,
                        json={"work_date": (wk + timedelta(days=3)).isoformat()})
    assert moved.status_code == 200, moved.text
    merged = [b for b in moved.json()["blocks"] if b["assignment_id"] == ravi and b["activity"] == "follow_up"]
    assert [(b["work_date"], b["minutes"]) for b in merged] == [((wk + timedelta(days=3)).isoformat(), 90)]

    target = merged[0]["id"]
    to_rina = client.post(f"/ops/plan-blocks/{target}/move", headers=desk.h_rec1,
                          json={"work_date": (wk + timedelta(days=4)).isoformat(), "user_id": desk.rec2})
    assert to_rina.status_code == 200, to_rina.text
    assert any(b["user_id"] == desk.rec2 and b["minutes"] == 90 and b["activity"] == "follow_up"
               for b in to_rina.json()["blocks"])

    block = next(b for b in to_rina.json()["blocks"] if b["user_id"] == desk.rec2 and b["activity"] == "follow_up")
    off = client.post(f"/ops/plan-blocks/{block['id']}/move", headers=desk.h_lead_e,
                      json={"work_date": wk.isoformat(), "user_id": desk.outsider})
    assert off.status_code == 422 and off.json()["detail"]["code"] == "not_on_position"
    # The owner is not an allocator, so they can't add a supporter on the way.
    owner_try = client.post(f"/ops/plan-blocks/{block['id']}/move", headers=desk.h_rec1,
                            json={"work_date": wk.isoformat(), "user_id": desk.outsider, "add_support": True})
    assert owner_try.status_code == 403
    version = _card(client, desk, desk.job_a_ref)["version"]
    added = client.post(f"/ops/plan-blocks/{block['id']}/move", headers=desk.h_lead_e,
                        json={"work_date": wk.isoformat(), "user_id": desk.outsider, "add_support": True})
    assert added.status_code == 200, added.text
    card = _card(client, desk, desk.job_a_ref)
    assert card["version"] == version + 1
    assert desk.outsider in {s["user_id"] for s in card["support"]}
    # Omar stays a plain recruiter with no positions for the role tests below.
    assert client.post(f"/ops/jobs/{desk.job_a_ref}/release", headers=desk.h_admin_e,
                       json={"reason": "Test over", "version": card["version"], "user_id": desk.outsider}
                       ).status_code == 200


def test_the_week_plan_shows_leave_and_daily_capacity(client, desk):
    wk = desk.week_start
    wednesday = wk + timedelta(days=2)
    assert client.put(f"/ops/team/{desk.rec2}", headers=desk.h_admin_e, json={
        "leave": [{"start": wednesday.isoformat(), "end": wednesday.isoformat()}]}).status_code == 200
    body = client.get("/ops/plan", headers=desk.h_rec2, params={"week": wednesday.isoformat()}).json()
    assert body["week"]["start"] == wk.isoformat()
    rina = next(p for p in body["people"] if p["user_id"] == desk.rec2)
    days = {d["date"]: d for d in rina["days"]}
    assert days[wednesday.isoformat()] == {**days[wednesday.isoformat()], "on_leave": True, "available_minutes": 0}
    assert days[wk.isoformat()]["available_minutes"] == 480
    assert days[(wk + timedelta(days=5)).isoformat()]["available_minutes"] == 0  # Saturday
    assert rina["available_minutes"] == 1920
    assert client.put(f"/ops/team/{desk.rec2}", headers=desk.h_admin_e, json={"leave": []}).status_code == 200


def test_a_released_assignment_cannot_be_planned(client, desk):
    v = _card(client, desk, desk.job_c_ref)["version"]
    assert client.post(f"/ops/jobs/{desk.job_c_ref}/assign", headers=desk.h_admin_e,
                       json={"user_id": desk.rec2, "role": "owner", "version": v}).status_code == 200
    v = _card(client, desk, desk.job_c_ref)["version"]
    assert client.post(f"/ops/jobs/{desk.job_c_ref}/release", headers=desk.h_admin_e,
                       json={"reason": "Client paused", "version": v}).status_code == 200
    with SessionLocal() as db:
        asg = db.query(WorkAssignment.id).filter(WorkAssignment.job_id == desk.job_c,
                                                 WorkAssignment.user_id == desk.rec2).scalar()
    r = _plan(client, desk.h_admin_e, asg, [_block(desk.week_start)], desk.week_start)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "released"


# ── Backfill: acceptance ────────────────────────────────────────────────────

def _snapshot(db, org_id):
    ev = db.execute(sa.select(WorkEvent.dedupe_key, WorkEvent.kind, WorkEvent.user_id, WorkEvent.source,
                              WorkEvent.job_id, WorkEvent.candidate_id, WorkEvent.match_id, WorkEvent.occurred_at)
                    .where(WorkEvent.organization_id == org_id).order_by(WorkEvent.dedupe_key)).all()
    ops = db.execute(sa.select(JobOps.job_id, JobOps.board_stage, JobOps.board_rank, JobOps.version)
                     .where(JobOps.organization_id == org_id).order_by(JobOps.job_id)).all()
    asg = db.query(WorkAssignment).filter(WorkAssignment.organization_id == org_id).count()
    return ev, ops, asg


def test_backfill_adds_history_once_and_a_second_run_changes_nothing(client, desk):
    tag = secrets.token_hex(3)
    with SessionLocal() as db:
        org = Organization(name=f"History Org {tag}", domain=f"hist{tag}.test", is_active=True)
        db.add(org)
        db.flush()
        admin = User(name="Hana", email=f"hana.{tag}@hist{tag}.test", role=UserRole.admin, organization_id=org.id,
                     password_hash=hash_password("correct-horse-battery"), is_active=True, is_email_verified=True)
        rec = User(name="Hugo", email=f"hugo.{tag}@hist{tag}.test", role=UserRole.recruiter, organization_id=org.id,
                   password_hash=hash_password("correct-horse-battery"), is_active=True, is_email_verified=True)
        db.add_all([admin, rec])
        db.flush()
        old = Job(title="Old Hire", department="D", location="Pune", job_type="Full-time", status=JobStatus.finished,
                  organization_id=org.id, openings=1, created_at=datetime(2026, 3, 2))
        live = Job(title="Live Role", department="D", location="Pune", job_type="Full-time", status=JobStatus.open,
                   organization_id=org.id, openings=1)
        db.add_all([old, live])
        db.flush()
        # Candidates saved before the Control Center existed: written below the ORM, so no hook ran.
        t = Candidate.__table__
        history = [("Hugo's pick", rec.email, old.id), ("Agent's pick", "talent-agent", old.id),
                   ("Stranger's pick", "nobody@else.co", live.id), ("Applicant", None, live.id)]
        for i, (name, added_by, job_id) in enumerate(history):
            db.execute(t.insert().values(name=name, email=f"h{i}.{tag}@mailbox.co", job_id=job_id, added_by=added_by,
                                         created_at=datetime(2026, 3, 3 + i, 10), status="Applied",
                                         candidate_stage="Candidates"))
        matches = []
        for i in range(3):
            profile = ResumeMetadata(organization_id=org.id, candidate_email=f"p{i}.{tag}@mailbox.co",
                                     candidate_name=f"P{i}")
            db.add(profile)
            db.flush()
            m = JobMatch(job_id=live.id, profile_id=profile.id, organization_id=org.id, status="submitted")
            db.add(m)
            db.flush()
            matches.append(m)
        db.add_all([
            TalentApproval(kind="submit", organization_id=org.id, job_id=live.id, match_id=matches[0].id,
                           status="approved", decided_by=admin.id, decided_at=datetime(2026, 3, 10, 9)),
            TalentApproval(kind="submit", organization_id=org.id, job_id=live.id, match_id=matches[1].id,
                           status="pending"),
            TalentApproval(kind="submit", organization_id=org.id, job_id=live.id, match_id=matches[2].id,
                           status="declined", decided_by=admin.id, decided_at=datetime(2026, 3, 11, 9)),
            TalentApproval(kind="invite", organization_id=org.id, job_id=live.id, match_id=matches[2].id,
                           status="approved", decided_by=admin.id, decided_at=datetime(2026, 3, 11, 9)),
        ])
        db.commit()
        org_id, rec_id, admin_id, old_id, live_id = org.id, rec.id, admin.id, old.id, live.id
        admin_headers = _headers(admin)

    with SessionLocal() as db:
        first = backfill.run(db, org_id)
        db.commit()
        snap = _snapshot(db, org_id)
    assert first == {"organizations": 1, "job_ops": 2, "sourced": 4, "submitted": 1}
    ev, ops_rows, assignments = snap
    assert assignments == 0  # owners are never guessed
    assert {(j, s) for j, s, *_ in ops_rows} == {(old_id, "closed"), (live_id, "new")}
    order = lambda t: (t[0], t[1] or 0, t[2])  # noqa: E731
    by_source = sorted(((k, u, s) for _, k, u, s, *_ in ev), key=order)
    assert by_source == sorted([("sourced", rec_id, "backfill"), ("sourced", None, "agent"),
                                ("sourced", None, "backfill"), ("sourced", None, "backfill"),
                                ("submitted", None, "agent")], key=order)
    assert min(at for *_, at in ev) == datetime(2026, 3, 3, 10)

    with SessionLocal() as db:
        second = backfill.run(db, org_id)
        db.commit()
        assert _snapshot(db, org_id) == snap
    assert second == {"organizations": 1, "job_ops": 0, "sourced": 0, "submitted": 0}

    # Live events and the backfill share keys: work recorded live is never added twice.
    r = client.post("/candidates/", headers=admin_headers,
                    json={"name": "Live", "email": f"live.{tag}@mailbox.co", "job_id": encode_ref("job", live_id)})
    assert r.status_code == 201, r.text
    again = client.post("/ops/backfill", headers=admin_headers)
    assert again.status_code == 200, again.text
    assert again.json() == {"organizations": 1, "job_ops": 0, "sourced": 0, "submitted": 0}
    with SessionLocal() as db:
        assert db.query(WorkEvent).filter(WorkEvent.organization_id == org_id).count() == len(ev) + 1
        runs = db.query(AuditLog).filter(AuditLog.organization_id == org_id,
                                         AuditLog.action == "ops.backfill.run").all()
        assert [r.actor for r in runs] == [f"user:{admin_id}"]


# ── Every new endpoint: another tenant gets 404, the wrong role gets 403 ────

def _endpoints(client, w):
    cid = _add(client, w.h_admin_e, w.job_a_ref)
    asg = w.asg[(w.job_a, w.rec1)]
    wk = w.week_start
    w.calls = getattr(w, "calls", 0) + 1
    day = wk + timedelta(days=28 + w.calls)  # a fresh day per use: one block per day and activity
    with SessionLocal() as db:
        block = WorkPlanBlock(organization_id=w.org_e, assignment_id=asg, work_date=day, minutes=30,
                              activity="submission")
        db.add(block)
        db.commit()
        block_id = block.id
    same_place = {"work_date": day.isoformat()}
    return [
        ("GET", f"/ops/jobs/{w.job_a_ref}/candidates", None, "none"),
        ("POST", f"/ops/candidates/{encode_ref('candidate', cid)}/submitted", None, "owner"),
        ("GET", "/ops/plan", None, "none"),
        ("PUT", f"/ops/assignments/{asg}/plan",
         {"week_start": (wk + timedelta(days=21)).isoformat(), "blocks": []}, "owner"),
        ("POST", f"/ops/plan-blocks/{block_id}/move", same_place, "owner"),
        ("GET", "/ops/output", None, "none"),
        ("POST", "/ops/backfill", None, "admin"),
    ]


def test_every_new_endpoint_answers_404_to_another_tenant(client, desk):
    for method, path, body, _ in _endpoints(client, desk):
        if path.count("/") > 2:  # an object in this tenant
            r = client.request(method, path, headers=desk.h_admin_f, json=body)
        else:  # organization-level: asking for this tenant by id
            r = client.request(method, path, headers=desk.h_admin_f, json=body,
                               params={"organization_id": desk.org_e})
        assert r.status_code == 404, (method, path, r.status_code, r.text)


def test_every_new_endpoint_refuses_the_wrong_role(client, desk):
    ranks = {"none": 0, "owner": 1, "allocator": 2, "admin": 3}
    for method, path, body, needs in _endpoints(client, desk):
        for who, level in (("outsider", 0), ("lead_e", 2)):
            r = client.request(method, path, headers=getattr(desk, f"h_{who}"), json=body)
            if level >= ranks[needs]:
                assert r.status_code not in (401, 403), (who, method, path, r.text)
            else:
                assert r.status_code == 403, (who, method, path, r.status_code, r.text)


def test_every_phase_two_write_is_audited_without_email_text(client, desk):
    with SessionLocal() as db:
        rows = db.query(AuditLog).filter(AuditLog.organization_id == desk.org_e,
                                         AuditLog.action.like("ops.%")).all()
    actions = {r.action for r in rows}
    assert {"ops.candidate.submitted", "ops.plan.updated", "ops.plan.moved"} <= actions
    assert any(r.action == "ops.job.assigned" and (r.detail or {}).get("via") == "plan" for r in rows)
    assert all("@" not in str(r.detail or {}) for r in rows)
