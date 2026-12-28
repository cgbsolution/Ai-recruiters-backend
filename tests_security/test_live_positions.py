"""The Control Center counts only Open jobs, the same number as the dashboard's Active Jobs."""
import secrets
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Job, Organization, User, UserRole
from app.models.job import JobStatus
from app.models.ops import Client, JobOps, WorkAssignment, WorkPlanBlock
from app.refs import encode_ref


@pytest.fixture()
def desk(client, world):
    tag = secrets.token_hex(3)
    d = SimpleNamespace(jobs={})
    with SessionLocal() as db:
        org = Organization(name=f"Live {tag}", domain=f"l{tag}.test", is_active=True)
        db.add(org)
        db.flush()
        admin, rec = (User(name=n, email=f"{n}.{tag}@l{tag}.test", role=r, organization_id=org.id, is_active=True,
                           password_hash=hash_password("correct-horse-battery"), is_email_verified=True)
                      for n, r in (("Asha", UserRole.admin), ("Ravi", UserRole.recruiter)))
        acme = Client(organization_id=org.id, name="Acme")
        db.add_all([admin, rec, acme])
        db.flush()
        late = datetime.utcnow() - timedelta(days=1)
        # Every card sits in an open column, whatever happened to its job.
        for name, status in (("open", JobStatus.open), ("owned", JobStatus.open), ("inactive", JobStatus.inactive),
                             ("finished", JobStatus.finished), ("draft", JobStatus.draft)):
            j = Job(title=name, department="IT", location="Pune", job_type="Full-time", status=status,
                    organization_id=org.id, openings=1)
            db.add(j)
            db.flush()
            db.add(JobOps(job_id=j.id, organization_id=org.id, client_id=acme.id, board_rank="m",
                          board_stage="sourcing", first_profiles_due_at=late))
            d.jobs[name] = j.id
            if name in ("owned", "finished"):
                a = WorkAssignment(organization_id=org.id, job_id=j.id, user_id=rec.id, role="owner",
                                   target_submissions=7, assigned_at=datetime.utcnow() - timedelta(days=30))
                db.add(a)
                db.flush()
                d.last_assignment = a.id
        db.commit()
        d.org, d.rec = org.id, rec.id
        d.h = {"Authorization": f"Bearer {create_access_token(admin.id, 'admin', org.id)}"}
    d.get = lambda path: client.get(path, headers=d.h).json()
    d.ref = lambda name: encode_ref("job", d.jobs[name])
    d.titles = lambda path="/ops/board": {c["title"] for c in d.get(path)["cards"]}

    def status(name, value):
        r = client.patch(f"/jobs/{d.ref(name)}/status?new_status={value}", headers=d.h)
        assert r.status_code == 200, r.text
    d.status = status
    return d


def test_only_open_jobs_are_positions(client, desk):
    board = desk.get("/ops/board")
    assert {c["title"] for c in board["cards"]} == {"open", "owned"} and board["unallocated"] == 1
    assert desk.titles("/ops/board?include_closed=true") == {"open", "owned", "inactive", "finished", "draft"}
    active = next(x for x in desk.get("/jobs/stats") if x["label"] == "Active Jobs")
    assert active["value"] == len(board["cards"]) == 2


def test_every_other_count_agrees(client, desk):
    out = desk.get("/ops/output")
    m = {x["key"]: x for x in out["measures"]}
    assert m["unowned"]["value"] == 1 and m["due_48h"]["overdue"] == 2
    assert {a["title"] for a in out["attention"]} == {"open", "owned"}
    ravi = next(r for r in out["rows"] if r.get("user_id") == desk.rec)
    assert ravi["positions"] == 1 and ravi["target"] == 7  # not the finished job's target too
    assert {r["label"] for r in desk.get("/ops/output?group=job")["rows"]} == {"open", "owned"}
    assert desk.get("/ops/clients")[0]["open_positions"] == 2
    assert next(t for t in desk.get("/ops/team") if t["user_id"] == desk.rec)["positions"] == 1
    past = date.today() - timedelta(days=14)
    old = desk.get(f"/ops/output?from={past}&to={past + timedelta(days=6)}")
    assert next(r for r in old["rows"] if r.get("user_id") == desk.rec)["target"] == 14  # history is kept


def test_the_plan_drops_ended_jobs_but_keeps_planned_time(client, desk):
    def mine():
        plan = desk.get("/ops/plan")
        return {a["title"] for p in plan["people"] if p["user_id"] == desk.rec for a in p["assignments"]}, plan
    titles, plan = mine()
    assert titles == {"owned"}
    with SessionLocal() as db:
        db.add(WorkPlanBlock(organization_id=desk.org, assignment_id=desk.last_assignment, minutes=60,
                             activity="sourcing", work_date=date.fromisoformat(plan["days"][0])))
        db.commit()
    titles, plan = mine()
    assert titles == {"owned", "finished"} and len(plan["blocks"]) == 1


def test_finishing_hides_a_position_and_reopening_brings_it_back(client, desk):
    desk.status("open", "Finished")
    assert desk.titles() == {"owned"}
    card = desk.get(f"/ops/jobs/{desk.ref('open')}")["card"]
    assert card["stage"] == "closed" and card["due_state"] is None
    r = client.post(f"/ops/jobs/{desk.ref('open')}/move", headers=desk.h, json={"stage": "new", "version": card["version"]})
    assert r.status_code == 422 and "Finished" in r.json()["detail"]["message"]
    desk.status("open", "Open")
    card = desk.get(f"/ops/jobs/{desk.ref('open')}")["card"]
    assert card["stage"] == "sourcing"  # back in its column

    # Closed by hand stays closed, until the job itself is opened again.
    client.post(f"/ops/jobs/{desk.ref('open')}/move", headers=desk.h, json={"stage": "closed", "version": card["version"]})
    assert desk.titles() == {"owned"}
    desk.status("open", "Inactive")
    desk.status("open", "Open")
    assert desk.titles() == {"open", "owned"}


def test_a_card_stuck_closed_on_a_reopened_job_recovers(client, desk):
    with SessionLocal() as db:
        db.get(JobOps, desk.jobs["open"]).board_stage = "closed"  # as left by older versions: no move recorded
        db.commit()
    assert desk.titles() == {"open", "owned"}
