"""Allocation notices (bell + email) and the Client Submission stage."""
import secrets
from types import SimpleNamespace

import pytest

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Candidate, Job, Organization, User, UserRole
from app.models.job import JobStatus
from app.models.ops import Client, JobOps, WorkEvent
from app.models.talent import AuditLog
from app.refs import encode_ref


@pytest.fixture()
def desk(client, world, monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.interview_service._send_email_sync",
                        lambda msg, to: sent.append((to, msg)) or True)
    tag = secrets.token_hex(3)
    d = SimpleNamespace(sent=sent, h={}, ids={})
    with SessionLocal() as db:
        org = Organization(name=f"Notice {tag}", domain=f"n{tag}.test", is_active=True)
        db.add(org)
        db.flush()
        for name, role in (("Asha", UserRole.admin), ("Ravi", UserRole.recruiter), ("Rina", UserRole.recruiter),
                           ("Omar", UserRole.recruiter)):
            u = User(name=name, email=f"{name.lower()}.{tag}@n{tag}.test", role=role, organization_id=org.id,
                     password_hash=hash_password("correct-horse-battery"), is_active=True, is_email_verified=True)
            db.add(u)
            db.flush()
            d.ids[name] = u.id
            d.h[name] = {"Authorization": f"Bearer {create_access_token(u.id, role.value, org.id)}"}
        acme = Client(organization_id=org.id, name="Acme <b>Ltd</b>")
        job = Job(title="Java\r\nBcc: x@evil.test Lead", department="IT", location="Pune", job_type="Full-time",
                  status=JobStatus.open, organization_id=org.id, openings=2)
        db.add_all([acme, job])
        db.flush()
        db.add(JobOps(job_id=job.id, organization_id=org.id, client_id=acme.id, board_rank="m"))
        db.commit()
        d.job, d.ref, d.org = job.id, encode_ref("job", job.id), org.id

    def card():
        return client.get(f"/ops/jobs/{d.ref}", headers=d.h["Asha"]).json()["card"]

    def assign(who, role="owner", by="Asha", **kw):
        return client.post(f"/ops/jobs/{d.ref}/assign", headers=d.h[by],
                           json={"user_id": d.ids[who], "role": role, "version": card()["version"], **kw})

    def candidate(stage="Candidates"):
        with SessionLocal() as db:
            c = Candidate(name="Cara", email=f"{secrets.token_hex(4)}@mail.co", job_id=d.job, candidate_stage=stage)
            db.add(c)
            db.commit()
            return c.id

    def promote(cid, stage, who):
        return client.post(f"/candidates/{encode_ref('candidate', cid)}/promote", headers=d.h[who],
                           json={"stage": stage})

    d.card, d.assign, d.candidate, d.promote = card, assign, candidate, promote
    d.bell = lambda who: client.get("/notifications", headers=d.h[who]).json()
    return d


def _submitted(cid):
    with SessionLocal() as db:
        return [e.user_id for e in db.query(WorkEvent).filter(WorkEvent.candidate_id == cid,
                                                              WorkEvent.kind == "submitted")]


def test_the_new_owner_gets_a_bell_notice_and_an_email(client, desk):
    assert desk.assign("Ravi", target=5).status_code == 200
    bell = desk.bell("Ravi")
    assert bell["unread"] == 1 and bell["items"][0]["job_ref"] == desk.ref
    assert "Assigned by Asha" in bell["items"][0]["body"] and "Weekly target: 5" in bell["items"][0]["body"]
    [(to, msg)] = desk.sent
    assert to == [msg["To"]] and to[0].startswith("ravi.")
    assert msg["Bcc"] is None and "\n" not in msg["Subject"]
    html = msg.get_payload()[1].get_payload(decode=True).decode()
    assert "Acme &lt;b&gt;" in html and f"/control-center?position={desk.ref}" in html
    # A new target is not a new allocation; becoming support is one, for that person only.
    assert desk.assign("Ravi", target=6).status_code == 200
    assert len(desk.sent) == 1
    assert desk.assign("Rina", role="support").status_code == 200
    assert len(desk.sent) == 2 and desk.bell("Rina")["unread"] == 1 and desk.bell("Ravi")["unread"] == 1
    # A supporter made owner is told.
    assert desk.assign("Rina").status_code == 200
    assert desk.bell("Rina")["items"][0]["title"].startswith("New position")


def test_no_notice_for_yourself_or_a_refused_change(client, desk):
    with SessionLocal() as db:
        db.get(User, desk.ids["Rina"]).can_allocate = True
        db.commit()
    assert desk.assign("Rina", by="Rina").status_code == 200
    stale = client.post(f"/ops/jobs/{desk.ref}/assign", headers=desk.h["Asha"],
                        json={"user_id": desk.ids["Ravi"], "role": "owner", "version": 0})
    assert stale.status_code == 409 and desk.sent == []
    assert desk.bell("Rina")["unread"] == desk.bell("Ravi")["unread"] == 0


def test_a_failed_email_does_not_lose_the_allocation(client, desk, monkeypatch):
    monkeypatch.setattr("app.services.interview_service._send_email_sync", lambda msg, to: False)
    assert desk.assign("Ravi").status_code == 200
    assert desk.card()["owner"]["name"] == "Ravi" and desk.bell("Ravi")["unread"] == 1


def test_people_read_only_their_own_notices(client, desk):
    desk.assign("Ravi")
    nid = desk.bell("Ravi")["items"][0]["id"]
    assert client.post("/notifications/read", headers=desk.h["Rina"], json={"ids": [nid]}).status_code == 200
    assert client.post("/notifications/read", headers=desk.h["Rina"], json={}).status_code == 200
    assert desk.bell("Ravi")["unread"] == 1 and desk.bell("Rina")["items"] == []
    assert client.post("/notifications/read", headers=desk.h["Ravi"], json={"ids": [nid]}).json()["unread"] == 0
    assert desk.bell("Ravi")["items"][0]["read"] is True
    assert client.get("/notifications").status_code == 401


def test_the_stage_records_a_submission_and_moves_the_card_once(client, desk):
    desk.assign("Ravi", target=5)
    first, second = desk.candidate("AI Round"), desk.candidate()
    assert desk.card()["stage"] == "new"
    r = desk.promote(first, "Client Submission", "Ravi")
    assert r.status_code == 200 and r.json()["candidate_stage"] == "Client Submission"
    assert _submitted(first) == [desk.ids["Ravi"]]
    card = desk.card()
    assert (card["stage"], card["submitted_this_week"], card["submitted_total"]) == ("submitted", 1, 1)
    with SessionLocal() as db:
        moved = db.query(AuditLog).filter(AuditLog.action == "ops.job.moved", AuditLog.subject_id == str(desk.job)).one()
        assert moved.actor == f"user:{desk.ids['Ravi']}"
    # Moved back by hand: a later submission leaves the card there.
    client.post(f"/ops/jobs/{desk.ref}/move", headers=desk.h["Ravi"], json={"stage": "sourcing", "version": card["version"]})
    desk.promote(second, "Client Submission", "Ravi")
    desk.promote(first, "Candidates", "Ravi")
    desk.promote(first, "Client Submission", "Ravi")  # again: still one submission
    card = desk.card()
    assert (card["stage"], card["submitted_this_week"], card["submitted_total"]) == ("sourcing", 2, 2)


def test_mark_submitted_in_the_drawer_sets_the_stage(client, desk):
    desk.assign("Ravi")
    for before, after in (("Candidates", "Client Submission"), ("Panel Round", "Panel Round")):
        cid = desk.candidate(before)
        r = client.post(f"/ops/candidates/{encode_ref('candidate', cid)}/submitted", headers=desk.h["Ravi"])
        assert r.status_code == 200 and r.json()["recorded"] is True
        with SessionLocal() as db:
            assert db.get(Candidate, cid).candidate_stage == after
        assert _submitted(cid) == [desk.ids["Ravi"]]


def test_only_the_positions_people_submit_once_it_is_allocated(client, desk):
    assert desk.promote(desk.candidate(), "Client Submission", "Omar").status_code == 200  # nobody holds it
    desk.assign("Ravi")
    cid = desk.candidate()
    assert desk.promote(cid, "Client Submission", "Omar").status_code == 403
    assert _submitted(cid) == []
    assert desk.promote(cid, "Panel Round", "Omar").status_code == 200  # other stages are as before
    assert desk.promote(cid, "Client Submission", "Asha").status_code == 200


def test_editing_a_candidate_keeps_the_stage(client, desk):
    cid = desk.candidate()
    desk.promote(cid, "Client Submission", "Asha")
    with SessionLocal() as db:
        status = db.get(Candidate, cid).status.value
    ref = encode_ref("candidate", cid)
    r = client.patch(f"/candidates/{ref}", headers=desk.h["Asha"], json={"name": "Cara B", "status": status})
    if r.status_code == 405:
        r = client.put(f"/candidates/{ref}", headers=desk.h["Asha"], json={"name": "Cara B", "status": status})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Cara B" and r.json()["candidate_stage"] == "Client Submission"
