"""
Operations Control Center, phase 1: clients, job_ops, assignments, team and
the board API.

Acceptance: two people moving the same card — one wins, the other gets 409
and the card as it is now. Also: every /ops endpoint answers 404 to another
tenant and refuses the wrong role; the database allows one active owner per
position; every write is audited.

Uses its own two organizations so the shared `world` tenants stay untouched.
"""
import secrets
import threading
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Job, JobSkill, Organization, User, UserRole
from app.models.job import JobStatus
from app.models.ops import JobOps, WorkAssignment
from app.models.talent import AuditLog
from app.refs import encode_ref


def _headers(u):
    return {"Authorization": f"Bearer {create_access_token(u.id, u.role.value, u.organization_id)}"}


@pytest.fixture(scope="module")
def ops(client, world):
    tag = secrets.token_hex(3)
    with SessionLocal() as db:
        org_c = Organization(name=f"Ops Org {tag}", domain=f"ops{tag}.test", is_active=True)
        org_d = Organization(name=f"Other Org {tag}", domain=f"other{tag}.test", is_active=True)
        db.add_all([org_c, org_d])
        db.flush()

        def user(name, role, org, **kw):
            u = User(name=name, email=f"{name.lower()}.{tag}@{org.domain}", role=role, organization_id=org.id,
                     password_hash=hash_password("correct-horse-battery"), is_active=True, is_email_verified=True,
                     **kw)
            db.add(u)
            db.flush()
            return u

        admin_c = user("Asha", UserRole.admin, org_c)
        lead_c = user("Lena", UserRole.recruiter, org_c, can_allocate=True)
        rec1 = user("Ravi", UserRole.recruiter, org_c)
        rec2 = user("Rina", UserRole.recruiter, org_c)
        outsider = user("Omar", UserRole.recruiter, org_c)  # never assigned: role checks
        admin_d = user("Dev", UserRole.admin, org_d)
        rec_d = user("Dia", UserRole.recruiter, org_d)

        def job(title, org, status=JobStatus.open, skills=()):
            j = Job(title=title, department="Delivery", location="Pune", job_type="Full-time", status=status,
                    organization_id=org.id, openings=2)
            db.add(j)
            db.flush()
            for s in skills:
                db.add(JobSkill(job_id=j.id, name=s, skill=s))
            return j

        job1 = job("Salesforce Developer", org_c, skills=("Salesforce", "Apex"))
        job2 = job("Java Lead", org_c, skills=("Java",))
        job3 = job("Old Role", org_c, status=JobStatus.finished)
        job4 = job("Rank Test A", org_c)
        job5 = job("Rank Test B", org_c)
        job_d = job("Their Job", org_d)
        db.commit()
        named = dict(org_c=org_c, org_d=org_d, admin_c=admin_c, lead_c=lead_c, rec1=rec1, rec2=rec2,
                     outsider=outsider, admin_d=admin_d, rec_d=rec_d, job1=job1, job2=job2, job3=job3, job4=job4,
                     job5=job5, job_d=job_d)
        ids = {k: v.id for k, v in named.items()}

    class W:
        pass

    w = W()
    for k, v in ids.items():
        setattr(w, k, v)
    for name in ("admin_c", "lead_c", "rec1", "rec2", "outsider", "admin_d", "rec_d"):
        with SessionLocal() as db:
            setattr(w, f"h_{name}", _headers(db.get(User, ids[name])))
    for name in ("job1", "job2", "job3", "job4", "job5", "job_d"):
        setattr(w, f"{name}_ref", encode_ref("job", ids[name]))
    w.root = world.root
    # Draw the board once so every job has its job_ops row.
    assert client.get("/ops/board", headers=w.h_admin_c).status_code == 200
    assert client.get("/ops/board", headers=w.h_admin_d).status_code == 200
    resp = client.post("/ops/clients", headers=w.h_admin_c,
                       json={"name": f"Acme {tag}", "email_domains": [f"acme{tag}.test"],
                             "first_profiles_sla_hours": 24})
    assert resp.status_code == 201, resp.text
    w.client_c = resp.json()["id"]
    w.tag = tag
    return w


def _card(client, w, ref, headers=None):
    resp = client.get(f"/ops/jobs/{ref}", headers=headers or w.h_admin_c)
    assert resp.status_code == 200, resp.text
    return resp.json()["card"]


def _move(client, headers, ref, stage, version, **kw):
    return client.post(f"/ops/jobs/{ref}/move", headers=headers, json={"stage": stage, "version": version, **kw})


# ── Acceptance ──────────────────────────────────────────────────────────────

def test_two_people_moving_the_same_card_one_wins_the_other_gets_409_and_the_fresh_card(client, ops):
    seen = _card(client, ops, ops.job2_ref)
    first = _move(client, ops.h_admin_c, ops.job2_ref, "sourcing", seen["version"])
    second = _move(client, ops.h_lead_c, ops.job2_ref, "on_hold", seen["version"])

    assert first.status_code == 200, first.text
    assert first.json()["stage"] == "sourcing"
    assert second.status_code == 409, second.text
    detail = second.json()["detail"]
    assert detail["code"] == "stale"
    assert detail["card"]["ref"] == ops.job2_ref
    assert detail["card"]["stage"] == "sourcing"  # the winner's move, not the loser's
    assert detail["card"]["version"] == seen["version"] + 1

    # With the refreshed card the second person can make their move.
    retry = _move(client, ops.h_lead_c, ops.job2_ref, "on_hold", detail["card"]["version"])
    assert retry.status_code == 200, retry.text
    assert retry.json()["stage"] == "on_hold"
    assert retry.json()["version"] == seen["version"] + 2


def test_two_moves_racing_on_the_database_exactly_one_wins(client, ops):
    from app.ops import board
    from app.ops.access import caller_for

    version = _card(client, ops, ops.job2_ref)["version"]
    barrier = threading.Barrier(2)
    results = {}

    def run(name, user_id, stage):
        with SessionLocal() as db:
            caller = caller_for(db.get(User, user_id), db)
            barrier.wait(timeout=10)
            try:
                results[name] = ("ok", board.move(db, caller, ops.job2, stage=stage, version=version))
            except HTTPException as e:
                results[name] = (e.status_code, e.detail)

    threads = [threading.Thread(target=run, args=("a", ops.admin_c, "interview")),
               threading.Thread(target=run, args=("b", ops.lead_c, "offer"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(str(r[0]) for r in results.values()) == ["409", "ok"], results
    winner = next(r[1] for r in results.values() if r[0] == "ok")
    loser = next(r[1] for r in results.values() if r[0] == 409)
    assert loser["code"] == "stale"
    assert loser["card"]["stage"] == winner["stage"]
    assert loser["card"]["version"] == version + 1
    assert _card(client, ops, ops.job2_ref)["version"] == version + 1


# ── Database rules ──────────────────────────────────────────────────────────

def test_the_database_allows_one_active_owner_per_position(client, ops):
    with SessionLocal() as db:
        db.add(WorkAssignment(organization_id=ops.org_c, job_id=ops.job5, user_id=ops.rec1, role="owner",
                              status="active", assigned_at=datetime.utcnow()))
        db.commit()
        db.add(WorkAssignment(organization_id=ops.org_c, job_id=ops.job5, user_id=ops.rec2, role="owner",
                              status="active", assigned_at=datetime.utcnow()))
        with pytest.raises(sa.exc.IntegrityError):
            db.commit()
        db.rollback()
        # One active assignment per person per position, too.
        db.add(WorkAssignment(organization_id=ops.org_c, job_id=ops.job5, user_id=ops.rec1, role="support",
                              status="active", assigned_at=datetime.utcnow()))
        with pytest.raises(sa.exc.IntegrityError):
            db.commit()
        db.rollback()
        # Released rows don't count.
        db.query(WorkAssignment).filter(WorkAssignment.job_id == ops.job5).update({"status": "released"})
        db.add(WorkAssignment(organization_id=ops.org_c, job_id=ops.job5, user_id=ops.rec2, role="owner",
                              status="active", assigned_at=datetime.utcnow()))
        db.commit()
        db.query(WorkAssignment).filter(WorkAssignment.job_id == ops.job5).delete()
        db.commit()


def test_the_board_creates_one_job_ops_row_per_job_and_never_guesses_owners(client, ops):
    client.get("/ops/board", headers=ops.h_admin_c)
    with SessionLocal() as db:
        jobs = db.query(sa.func.count(Job.id)).filter(Job.organization_id == ops.org_c).scalar()
        rows = db.query(JobOps).filter(JobOps.organization_id == ops.org_c).all()
        assert len(rows) == jobs
        assert {r.job_id: r.board_stage for r in rows}[ops.job3] == "closed"  # a finished job starts closed
    board = client.get("/ops/board", headers=ops.h_admin_c, params={"include_closed": "true"}).json()
    assert ops.job3_ref in {c["ref"] for c in board["cards"]}
    assert ops.job3_ref not in {c["ref"] for c in client.get("/ops/board", headers=ops.h_admin_c).json()["cards"]}
    assert all(c["owner"] is None for c in board["cards"] if c["ref"] in (ops.job3_ref, ops.job4_ref))


# ── Board and permissions ───────────────────────────────────────────────────

def test_everyone_sees_the_whole_board_and_lanes_are_people_taking_positions(client, ops):
    for h in (ops.h_admin_c, ops.h_lead_c, ops.h_outsider):
        resp = client.get("/ops/board", headers=h)
        assert resp.status_code == 200, resp.text
        refs = {c["ref"] for c in resp.json()["cards"]}
        assert {ops.job1_ref, ops.job2_ref} <= refs
        assert ops.job_d_ref not in refs
    board = client.get("/ops/board", headers=ops.h_outsider).json()
    lanes = {l["user_id"] for l in board["lanes"]}
    assert {ops.rec1, ops.rec2, ops.lead_c, ops.outsider} <= lanes
    assert ops.admin_c not in lanes  # admins take positions only when Setup says so
    assert board["me"] == {"user_id": ops.outsider, "can_allocate": False, "is_admin": False}
    assert not any(c["can_edit"] for c in board["cards"])


def test_an_allocator_assigns_and_the_owner_can_then_move_their_own_position(client, ops):
    v = _card(client, ops, ops.job1_ref)["version"]
    resp = client.post(f"/ops/jobs/{ops.job1_ref}/assign", headers=ops.h_lead_c,
                       json={"user_id": ops.rec1, "role": "owner", "target": 5, "version": v})
    assert resp.status_code == 200, resp.text
    card = resp.json()
    assert card["owner"]["user_id"] == ops.rec1 and card["target"] == 5 and card["version"] == v + 1

    mine = _card(client, ops, ops.job1_ref, ops.h_rec1)
    assert mine["can_edit"] is True
    moved = _move(client, ops.h_rec1, ops.job1_ref, "sourcing", mine["version"])
    assert moved.status_code == 200, moved.text
    # Another recruiter can't move it.
    other = _move(client, ops.h_rec2, ops.job1_ref, "new", moved.json()["version"])
    assert other.status_code == 403
    assert other.json()["detail"]["code"] == "not_owner"


def test_reassigning_the_owner_releases_the_previous_owner(client, ops):
    v = _card(client, ops, ops.job1_ref)["version"]
    resp = client.post(f"/ops/jobs/{ops.job1_ref}/assign", headers=ops.h_admin_c,
                       json={"user_id": ops.rec2, "role": "owner", "version": v})
    assert resp.status_code == 200, resp.text
    assert resp.json()["owner"]["user_id"] == ops.rec2
    detail = client.get(f"/ops/jobs/{ops.job1_ref}", headers=ops.h_admin_c).json()
    prev = [a for a in detail["assignments"] if a["user_id"] == ops.rec1]
    assert prev and prev[0]["status"] == "released" and prev[0]["reason"] == "Reassigned"
    assert [a for a in detail["assignments"] if a["status"] == "active"][0]["user_id"] == ops.rec2
    assert any(h["action"] == "ops.job.assigned" for h in detail["history"])


def test_a_supporter_promoted_to_owner_keeps_one_assignment(client, ops):
    v = _card(client, ops, ops.job4_ref)["version"]
    sup = client.post(f"/ops/jobs/{ops.job4_ref}/assign", headers=ops.h_admin_c,
                      json={"user_id": ops.rec1, "role": "support", "version": v})
    assert sup.status_code == 200, sup.text
    assert [s["user_id"] for s in sup.json()["support"]] == [ops.rec1]
    own = client.post(f"/ops/jobs/{ops.job4_ref}/assign", headers=ops.h_admin_c,
                      json={"user_id": ops.rec1, "role": "owner", "version": sup.json()["version"]})
    assert own.status_code == 200, own.text
    assert own.json()["owner"]["user_id"] == ops.rec1 and own.json()["support"] == []
    with SessionLocal() as db:
        assert db.query(WorkAssignment).filter(WorkAssignment.job_id == ops.job4,
                                               WorkAssignment.status == "active").count() == 1


def test_release_needs_a_reason_and_something_to_release(client, ops):
    v = _card(client, ops, ops.job4_ref)["version"]
    assert client.post(f"/ops/jobs/{ops.job4_ref}/release", headers=ops.h_admin_c,
                       json={"reason": " ", "version": v}).status_code == 422
    resp = client.post(f"/ops/jobs/{ops.job4_ref}/release", headers=ops.h_admin_c,
                       json={"reason": "Client paused hiring", "version": v})
    assert resp.status_code == 200, resp.text
    assert resp.json()["owner"] is None
    again = client.post(f"/ops/jobs/{ops.job4_ref}/release", headers=ops.h_admin_c,
                        json={"reason": "again", "version": resp.json()["version"]})
    assert again.status_code == 422 and again.json()["detail"]["code"] == "nothing_to_release"
    assert _card(client, ops, ops.job4_ref)["version"] == resp.json()["version"]  # refusal changed nothing


def test_going_over_capacity_needs_confirmation(client, ops):
    from app.ops import capacity

    with SessionLocal() as db:
        monday, sunday = capacity.week_of(capacity.org_today(db, ops.org_c))
    leave = client.put(f"/ops/team/{ops.rec2}", headers=ops.h_admin_c,
                       json={"leave": [{"start": monday.isoformat(), "end": sunday.isoformat()}]})
    assert leave.status_code == 200, leave.text
    assert leave.json()["available_minutes"] == 0
    try:
        v = _card(client, ops, ops.job4_ref)["version"]
        refused = client.post(f"/ops/jobs/{ops.job4_ref}/assign", headers=ops.h_admin_c,
                              json={"user_id": ops.rec2, "role": "owner", "version": v})
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "over_capacity"
        assert _card(client, ops, ops.job4_ref)["version"] == v  # nothing written
        ok = client.post(f"/ops/jobs/{ops.job4_ref}/assign", headers=ops.h_admin_c,
                         json={"user_id": ops.rec2, "role": "owner", "version": v, "confirm_over_capacity": True})
        assert ok.status_code == 200, ok.text
        assert ok.json()["owner"]["user_id"] == ops.rec2
    finally:
        client.put(f"/ops/team/{ops.rec2}", headers=ops.h_admin_c, json={"leave": []})


def test_only_allocatable_people_in_the_same_organization_can_be_assigned(client, ops):
    v = _card(client, ops, ops.job2_ref)["version"]
    cross = client.post(f"/ops/jobs/{ops.job2_ref}/assign", headers=ops.h_admin_c,
                        json={"user_id": ops.rec_d, "role": "owner", "version": v})
    assert cross.status_code == 404
    assert client.put(f"/ops/team/{ops.outsider}", headers=ops.h_admin_c,
                      json={"is_allocatable": False}).status_code == 200
    try:
        resp = client.post(f"/ops/jobs/{ops.job2_ref}/assign", headers=ops.h_admin_c,
                           json={"user_id": ops.outsider, "role": "owner", "version": v})
        assert resp.status_code == 422 and resp.json()["detail"]["code"] == "not_allocatable"
    finally:
        client.put(f"/ops/team/{ops.outsider}", headers=ops.h_admin_c, json={"is_allocatable": True})


def test_expected_fee_is_for_admins_only(client, ops):
    v = _card(client, ops, ops.job2_ref)["version"]
    resp = client.patch(f"/ops/jobs/{ops.job2_ref}", headers=ops.h_admin_c,
                        json={"expected_fee": 150000, "version": v})
    assert resp.status_code == 200, resp.text
    assert resp.json()["expected_fee"] == 150000
    lead = client.patch(f"/ops/jobs/{ops.job2_ref}", headers=ops.h_lead_c,
                        json={"expected_fee": 1, "version": resp.json()["version"]})
    assert lead.status_code == 403
    for h in (ops.h_lead_c, ops.h_rec1):
        board = client.get("/ops/board", headers=h).json()
        assert all("expected_fee" not in c for c in board["cards"])
        assert "expected_fee" not in client.get(f"/ops/jobs/{ops.job2_ref}", headers=h).json()["card"]


def test_setting_a_client_sets_the_first_profiles_due_time_from_its_sla(client, ops):
    v = _card(client, ops, ops.job5_ref)["version"]
    resp = client.patch(f"/ops/jobs/{ops.job5_ref}", headers=ops.h_lead_c,
                        json={"client_id": ops.client_c, "priority": 1, "version": v})
    assert resp.status_code == 200, resp.text
    card = resp.json()
    assert card["client"]["id"] == ops.client_c and card["priority"] == 1
    with SessionLocal() as db:
        created = db.get(Job, ops.job5).created_at
    due = datetime.fromisoformat(card["first_profiles_due_at"].rstrip("Z"))
    assert abs(due - (created + timedelta(hours=24))) < timedelta(seconds=2)
    filtered = client.get("/ops/board", headers=ops.h_rec1, params={"client": str(ops.client_c)}).json()
    assert [c["ref"] for c in filtered["cards"]] == [ops.job5_ref]


def test_clients_refuse_free_mail_duplicates_and_shared_domains(client, ops):
    free = client.post("/ops/clients", headers=ops.h_admin_c, json={"name": "Gmail Co", "email_domains": ["Gmail.com"]})
    assert free.status_code == 422 and free.json()["detail"]["code"] == "bad_domain"
    dup = client.post("/ops/clients", headers=ops.h_admin_c, json={"name": f"ACME {ops.tag}"})
    assert dup.status_code == 409 and dup.json()["detail"]["code"] == "duplicate_name"
    shared = client.post("/ops/clients", headers=ops.h_admin_c,
                         json={"name": "Beta", "email_domains": [f"someone@acme{ops.tag}.test"]})
    assert shared.status_code == 409 and shared.json()["detail"]["code"] == "domain_taken"


def test_suggestions_score_work_data_and_explain_themselves(client, ops):
    assert client.put(f"/ops/team/{ops.rec1}", headers=ops.h_admin_c,
                      json={"skills": ["salesforce"]}).status_code == 200
    resp = client.get(f"/ops/jobs/{ops.job1_ref}/suggestions", headers=ops.h_lead_c)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["weights"] == {"skills": 45, "time": 30, "client": 15, "rate": 10}
    rows = {r["user_id"]: r for r in body["suggestions"]}
    assert rows[ops.rec1]["parts"]["skills"] == 22.5  # 1 of 2 must-haves
    assert rows[ops.rec2]["parts"]["skills"] == 0
    assert rows[ops.rec1]["score"] > rows[ops.rec2]["score"]
    assert any("Covers 1 of 2 must-have skills" in r for r in rows[ops.rec1]["reasons"])
    assert set(rows[ops.rec1]["parts"]) == {"skills", "time", "client", "rate"}


def test_a_column_dragged_to_the_top_again_and_again_keeps_short_ranks(client, ops):
    # Alternate two cards to the top of the same column many times.
    refs = [ops.job4_ref, ops.job5_ref]
    for i in range(130):
        ref, other = refs[i % 2], refs[(i + 1) % 2]
        v = _card(client, ops, ref)["version"]
        resp = _move(client, ops.h_admin_c, ref, "submitted", v, before=other)
        assert resp.status_code == 200, resp.text
    with SessionLocal() as db:
        ranks = [r for (r,) in db.query(JobOps.board_rank).filter(JobOps.organization_id == ops.org_c)]
    assert max(len(r) for r in ranks) <= 24
    column = [c["ref"] for c in client.get("/ops/board", headers=ops.h_admin_c,
                                             params={"stage": "submitted"}).json()["cards"]]
    assert column[:2] == [refs[1], refs[0]]  # the last card moved is on top


# ── Switches, setup and audit ───────────────────────────────────────────────

def test_the_board_has_an_off_switch_and_setup_still_works_when_it_is_off(client, ops):
    off = client.put("/ops/settings", headers=ops.h_admin_c, json={"flags": {"ops_board": False}})
    assert off.status_code == 200 and off.json()["flags"]["ops_board"] is False
    try:
        for h in (ops.h_admin_c, ops.h_rec1):
            resp = client.get("/ops/board", headers=h)
            assert resp.status_code == 403 and resp.json()["detail"]["code"] == "feature_off"
        assert client.get("/ops/settings", headers=ops.h_rec1).status_code == 200
        assert client.get("/ops/clients", headers=ops.h_admin_c).status_code == 200
        assert client.get("/ops/board", headers=ops.h_admin_d).status_code == 200  # other tenants unaffected
    finally:
        client.put("/ops/settings", headers=ops.h_admin_c, json={"flags": {"ops_board": True}})
    assert client.put("/ops/settings", headers=ops.h_admin_c,
                      json={"flags": {"launch_rockets": True}}).status_code == 422
    defaults = client.get("/ops/settings", headers=ops.h_admin_d).json()["flags"]
    assert defaults == {"ops_board": True, "intake": False, "intake_autocreate": False}


def test_can_allocate_takes_effect_without_a_new_token(client, ops):
    assert client.get(f"/ops/jobs/{ops.job1_ref}/suggestions", headers=ops.h_outsider).status_code == 403
    assert client.put(f"/ops/team/{ops.outsider}", headers=ops.h_admin_c,
                      json={"can_allocate": True}).status_code == 200
    try:
        assert client.get(f"/ops/jobs/{ops.job1_ref}/suggestions", headers=ops.h_outsider).status_code == 200
    finally:
        client.put(f"/ops/team/{ops.outsider}", headers=ops.h_admin_c, json={"can_allocate": False})
    assert client.get(f"/ops/jobs/{ops.job1_ref}/suggestions", headers=ops.h_outsider).status_code == 403


def test_a_platform_admin_must_name_the_organization(client, ops):
    assert client.get("/ops/board", headers=ops.root).status_code == 400
    resp = client.get("/ops/board", headers=ops.root, params={"organization_id": ops.org_c})
    assert resp.status_code == 200
    assert ops.job1_ref in {c["ref"] for c in resp.json()["cards"]}


def test_every_ops_write_is_audited_without_email_text(client, ops):
    with SessionLocal() as db:
        rows = db.query(AuditLog).filter(AuditLog.organization_id == ops.org_c,
                                         AuditLog.action.like("ops.%")).all()
    actions = {r.action for r in rows}
    assert {"ops.job.moved", "ops.job.assigned", "ops.job.released", "ops.job.updated", "ops.client.created",
            "ops.team.updated", "ops.settings.updated"} <= actions
    assert all("@" not in str(r.detail or {}) for r in rows)


# ── Every endpoint: another tenant gets 404, the wrong role gets 403 ────────

def _endpoints(w):
    j, c = w.job1_ref, w.client_c
    return [
        ("GET", "/ops/settings", None, "none"),
        ("PUT", "/ops/settings", {"flags": {"intake": False}}, "admin"),
        ("GET", "/ops/board", None, "none"),
        ("GET", f"/ops/jobs/{j}", None, "none"),
        ("PATCH", f"/ops/jobs/{j}", {"priority": 2, "version": 0}, "allocator"),
        ("GET", f"/ops/jobs/{j}/suggestions", None, "allocator"),
        ("POST", f"/ops/jobs/{j}/assign", {"user_id": w.rec1, "role": "owner", "version": 0}, "allocator"),
        ("POST", f"/ops/jobs/{j}/release", {"reason": "x", "version": 0}, "allocator"),
        ("POST", f"/ops/jobs/{j}/move", {"stage": "new", "version": 0}, "owner"),
        ("GET", "/ops/clients", None, "admin"),
        ("POST", "/ops/clients", {"name": "Nope"}, "admin"),
        ("PATCH", f"/ops/clients/{c}", {"priority": 3}, "admin"),
        ("GET", "/ops/team", None, "admin"),
        ("PUT", f"/ops/team/{w.rec1}", {"weekly_minutes": 600}, "admin"),
    ]


def test_every_ops_endpoint_answers_404_to_another_tenant(client, ops):
    for method, path, body, _ in _endpoints(ops):
        if "/jobs/" in path or "/clients/" in path or "/team/" in path:
            resp = client.request(method, path, headers=ops.h_admin_d, json=body)
        else:  # org-level endpoints: asking for the other organization by id
            resp = client.request(method, path, headers=ops.h_admin_d, json=body,
                                  params={"organization_id": ops.org_c})
        assert resp.status_code == 404, (method, path, resp.status_code, resp.text)
    # And the other tenant's own board never shows this tenant's jobs.
    refs = {c["ref"] for c in client.get("/ops/board", headers=ops.h_admin_d,
                                          params={"include_closed": "true"}).json()["cards"]}
    assert refs == {ops.job_d_ref}
    # A neighbour from another tenant is refused too.
    v = _card(client, ops, ops.job_d_ref, ops.h_admin_d)["version"]
    assert _move(client, ops.h_admin_d, ops.job_d_ref, "new", v, before=ops.job1_ref).status_code == 404


def test_every_ops_endpoint_refuses_the_wrong_role(client, ops):
    ranks = {"none": 0, "owner": 1, "allocator": 2, "admin": 3}
    # outsider: plain recruiter (owns nothing); lead: can_allocate but not admin.
    for method, path, body, needs in _endpoints(ops):
        for who, level in (("outsider", 0), ("lead_c", 2)):
            headers = getattr(ops, f"h_{who}")
            resp = client.request(method, path, headers=headers, json=body)
            if level >= ranks[needs]:
                assert resp.status_code not in (401, 403), (who, method, path, resp.text)
            else:
                assert resp.status_code == 403, (who, method, path, resp.status_code, resp.text)


# ── Super admins are platform accounts, not desk staff ──────────────────────

def test_a_super_admin_attached_to_the_org_is_never_listed_planned_or_assigned(client, ops):
    from app.models.ops import RecruiterProfile

    with SessionLocal() as db:
        sam = User(name="Sam Platform", email=f"sam.{ops.tag}@platform.test", role=UserRole.super_admin,
                   organization_id=ops.org_c, password_hash=hash_password("correct-horse-battery"),
                   is_active=True, is_email_verified=True)
        db.add(sam)
        db.flush()
        # Even a profile saying "takes positions" (e.g. set before this rule) must not list them.
        db.add(RecruiterProfile(organization_id=ops.org_c, user_id=sam.id, weekly_minutes=2400, skills=["Java"],
                                leave=[], is_allocatable=True))
        db.commit()
        sam_id = sam.id
        h_sam = _headers(sam)
    try:
        team = client.get("/ops/team", headers=ops.h_admin_c)
        assert team.status_code == 200, team.text
        assert sam_id not in {m["user_id"] for m in team.json()}

        board = client.get("/ops/board", headers=ops.h_admin_c).json()
        assert sam_id not in {lane["user_id"] for lane in board["lanes"]}

        plan = client.get("/ops/plan", headers=ops.h_admin_c).json()
        assert sam_id not in {p["user_id"] for p in plan["people"]}

        sugg = client.get(f"/ops/jobs/{ops.job2_ref}/suggestions", headers=ops.h_admin_c).json()
        assert sam_id not in {s["user_id"] for s in sugg["suggestions"]}

        card = _card(client, ops, ops.job2_ref)
        resp = client.post(f"/ops/jobs/{ops.job2_ref}/assign", headers=ops.h_admin_c,
                           json={"user_id": sam_id, "role": "owner", "version": card["version"]})
        assert resp.status_code == 404, resp.text

        resp = client.put(f"/ops/team/{sam_id}", headers=ops.h_admin_c, json={"is_allocatable": False})
        assert resp.status_code == 404, resp.text

        # They can still run the org's desk themselves.
        own = client.get("/ops/board", headers=h_sam)
        assert own.status_code == 200, own.text
        assert own.json()["me"]["can_allocate"] is True
    finally:
        with SessionLocal() as db:
            db.query(RecruiterProfile).filter(RecruiterProfile.user_id == sam_id).delete()
            db.query(AuditLog).filter(AuditLog.subject_type == "user", AuditLog.subject_id == str(sam_id)).delete()
            db.query(User).filter(User.id == sam_id).delete()
            db.commit()
