"""
The AskMira link (app.routers.askmira): provisioning, people sync and sign-in.

Tokens are minted here exactly as AskMira mints them (HS256, aud
"askmira:interview", iss "askmira", 60-second life, `bh` = SHA-256 of the body
on provisioning calls).
"""
import hashlib
import json
import secrets
import time
import uuid

import pytest
from jose import jwt
from sqlalchemy import func

from app.auth import hash_password
from app.config import settings
from app.database import SessionLocal
from app.models import Organization, User, UserRole

SECRET = "askmira-test-secret-" + secrets.token_hex(16)


@pytest.fixture(autouse=True)
def linked(monkeypatch):
    monkeypatch.setattr(settings, "ASKMIRA_SHARED_SECRET", SECRET)


def _token(use, sub, *, secret=SECRET, aud="askmira:interview", **extra):
    now = int(time.time())
    claims = {
        "iss": "askmira", "aud": aud, "sub": sub, "use": use,
        "iat": now, "exp": now + 60, "jti": secrets.token_urlsafe(18), **extra,
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def _provision(client, path, payload, *, tamper=False, **token_kw):
    body = json.dumps(payload).encode()
    token = _token("provision", payload["tenant_id"], bh=hashlib.sha256(body).hexdigest(), **token_kw)
    if tamper:
        body = body.replace(b'"name"', b'"name" ', 1)
    return client.post(
        f"/integrations/askmira{path}", content=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


def _company(tenant_id, **extra):
    return {"tenant_id": tenant_id, "name": "Linked Co", "slug": "linked-co", "domain": None, **extra}


def _launch(client, tenant_id, org_id, email, role="admin", name="Asha Rao", sub=None):
    token = _token(
        "launch", sub or str(uuid.uuid4()), tid=tenant_id, ext=str(org_id),
        email=email, name=name, role=role,
    )
    return client.post("/auth/askmira/exchange", json={"token": token}), token


def test_link_is_off_without_a_secret(client, monkeypatch):
    monkeypatch.setattr(settings, "ASKMIRA_SHARED_SECRET", "")
    tenant = str(uuid.uuid4())
    assert _provision(client, "/organizations", _company(tenant)).status_code == 404
    assert client.post("/auth/askmira/exchange", json={"token": "x"}).status_code == 404


def test_forged_or_tampered_assertions_are_refused(client):
    tenant = str(uuid.uuid4())
    assert _provision(client, "/organizations", _company(tenant), secret="wrong-" * 8).status_code == 401
    assert _provision(client, "/organizations", _company(tenant), aud="askmira:expense").status_code == 401
    assert _provision(client, "/organizations", _company(tenant), tamper=True).status_code == 401
    # A token for one workspace can't create another.
    payload = _company(tenant)
    body = json.dumps(payload).encode()
    token = _token("provision", str(uuid.uuid4()), bh=hashlib.sha256(body).hexdigest())
    r = client.post("/integrations/askmira/organizations", content=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    assert r.status_code == 401
    # A launch token is not a provisioning token.
    r = client.post("/integrations/askmira/organizations", content=body,
                    headers={"Authorization": f"Bearer {_token('launch', tenant)}", "Content-Type": "application/json"})
    assert r.status_code == 401


def test_organization_is_created_once_and_adopted_by_domain(client):
    tenant = str(uuid.uuid4())
    first = _provision(client, "/organizations", _company(tenant)).json()
    again = _provision(client, "/organizations", _company(tenant)).json()
    assert first["external_ref"] == again["external_ref"]
    assert first["domain"].endswith(".askmira.invalid")  # no real domain: nobody can self-sign-up into it

    db = SessionLocal()
    existing = Organization(name="Already Here", domain="already-here-test.com", is_active=True)
    db.add(existing)
    db.commit()
    existing_id = existing.id
    db.close()

    other = str(uuid.uuid4())
    adopted = _provision(client, "/organizations", _company(other, domain="Already-Here-Test.com")).json()
    assert adopted["adopted"] is True and adopted["external_ref"] == str(existing_id)

    # Already linked to `other`: a third workspace may not claim it.
    third = _provision(client, "/organizations", _company(str(uuid.uuid4()), domain="already-here-test.com"))
    assert third.status_code == 409


def test_roster_sync_adds_updates_and_switches_off_only_managed_users(client):
    tenant = str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug="roster-co")).json()["external_ref"])

    db = SessionLocal()
    native = User(name="Made Here", email="native@roster-co-test.com", password_hash=hash_password("Passw0rd!!"),
                  role=UserRole.recruiter, organization_id=org_id, is_active=True)
    elsewhere_org = Organization(name="Elsewhere", domain=f"elsewhere-{uuid.uuid4().hex[:6]}.com", is_active=True)
    db.add_all([native, elsewhere_org])
    db.flush()
    db.add(User(name="Elsewhere", email="taken@roster-co-test.com", password_hash="x",
                role=UserRole.admin, organization_id=elsewhere_org.id, is_active=True))
    db.commit()
    db.close()

    people = [
        {"id": str(uuid.uuid4()), "email": "hr@roster-co-test.com", "name": "HR", "role": "admin"},
        {"id": str(uuid.uuid4()), "email": "mgr@roster-co-test.com", "name": "Manager", "role": "recruiter"},
        {"id": str(uuid.uuid4()), "email": "taken@roster-co-test.com", "name": "Taken", "role": "admin"},
        {"id": str(uuid.uuid4()), "email": "odd@roster-co-test.com", "name": "Odd", "role": "employee"},
    ]
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people})
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["created"] == 2
    assert {s["email"] for s in result["skipped"]} == {"taken@roster-co-test.com", "odd@roster-co-test.com"}

    # The manager leaves AskMira: switched off. The account made here is untouched.
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people[:1]})
    assert r.json()["deactivated"] == 1
    db = SessionLocal()
    by_email = {u.email: u for u in db.query(User).filter(User.organization_id == org_id)}
    assert by_email["mgr@roster-co-test.com"].is_active is False
    assert by_email["native@roster-co-test.com"].is_active is True
    assert by_email["hr@roster-co-test.com"].role == UserRole.admin
    db.close()

    # Back in the roster: switched on again.
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people[:2]})
    assert r.json()["updated"] >= 1


def test_sync_never_switches_off_accounts_made_here(client):
    """An admin made here who once opened the tool from AskMira, then is missing
    from a roster, stays on (this used to switch whole teams off)."""
    tenant = str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug="native-co")).json()["external_ref"])
    db = SessionLocal()
    db.add(User(name="Made Here", email="Admin@native-co-test.com", password_hash=hash_password("Passw0rd!!"),
                role=UserRole.admin, organization_id=org_id, is_active=True))
    db.commit()
    db.close()

    # Signs in from AskMira (stamps AskMira's id on the account), in any letter case.
    r, _ = _launch(client, tenant, org_id, "admin@native-co-test.com", role="admin")
    assert r.status_code == 200, r.text
    other = {"id": str(uuid.uuid4()), "email": "new@native-co-test.com", "name": "New", "role": "recruiter"}
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": [other]})
    assert r.status_code == 200 and r.json()["deactivated"] == 0

    # Switched off here by an admin: a sync naming them does not switch them back on.
    db = SessionLocal()
    native = db.query(User).filter(User.email == "Admin@native-co-test.com").one()
    assert native.is_active is True and native.askmira_managed is False
    native.is_active = False
    db.commit()
    db.close()
    me = {"id": str(uuid.uuid4()), "email": "ADMIN@native-co-test.com", "name": "Made Here", "role": "Admin"}
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": [me, other]})
    assert r.status_code == 200 and r.json()["created"] == 0 and not r.json()["skipped"]
    with SessionLocal() as db:
        assert db.query(User).filter(User.email == "Admin@native-co-test.com").one().is_active is False
        assert db.query(User).filter(func.lower(User.email) == "admin@native-co-test.com").count() == 1


def test_people_still_in_the_roster_are_never_switched_off(client):
    tenant = str(uuid.uuid4())
    _provision(client, "/organizations", _company(tenant, slug="odd-role-co"))
    a = {"id": str(uuid.uuid4()), "email": "a@odd-role-co-test.com", "name": "A", "role": "admin"}
    b = {"id": str(uuid.uuid4()), "email": "b@odd-role-co-test.com", "name": "B", "role": "recruiter"}
    _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": [a, b]})
    # B's role comes through as one this tool doesn't know: skipped, but kept on.
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True,
                                          "users": [a, {**b, "role": "hr_manager"}]})
    assert r.json()["deactivated"] == 0
    with SessionLocal() as db:
        assert db.query(User).filter(User.email == "b@odd-role-co-test.com").one().is_active is True


def test_empty_or_mostly_missing_roster_switches_no_one_off(client):
    tenant = str(uuid.uuid4())
    _provision(client, "/organizations", _company(tenant, slug="partial-co"))
    people = [{"id": str(uuid.uuid4()), "email": f"p{i}@partial-co-test.com", "name": f"P{i}", "role": "recruiter"}
              for i in range(5)]
    _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people})

    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": []})
    assert r.json()["deactivated"] == 0 and "empty" in r.json()["deactivation_held"]
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people[:1]})
    assert r.json()["deactivated"] == 0 and "4 of 5" in r.json()["deactivation_held"]
    with SessionLocal() as db:
        assert db.query(User).filter(User.email.like("%@partial-co-test.com"),
                                     User.is_active == True).count() == 5  # noqa: E712

    # One real leaver still goes.
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people[1:]})
    assert r.json()["deactivated"] == 1 and "deactivation_held" not in r.json()


def test_sync_for_an_unlinked_workspace_is_404(client):
    tenant = str(uuid.uuid4())
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": []})
    assert r.status_code == 404


def test_launch_signs_in_once_and_creates_a_joiner(client):
    tenant = str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug="launch-co")).json()["external_ref"])

    r, token = _launch(client, tenant, org_id, "joiner@launch-co-test.com", role="recruiter")
    assert r.status_code == 200, r.text
    session = r.json()
    assert session["user"]["role"] == "recruiter" and session["user"]["organization_id"] == org_id
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {session['access_token']}"})
    assert me.status_code == 200 and me.json()["email"] == "joiner@launch-co-test.com"

    # The same link a second time is refused.
    again = client.post("/auth/askmira/exchange", json={"token": token})
    assert again.status_code == 401

    # A role change in AskMira applies at the next launch.
    r, _ = _launch(client, tenant, org_id, "joiner@launch-co-test.com", role="admin")
    assert r.json()["user"]["role"] == "admin"


def test_launch_cannot_take_over_another_organizations_account(client):
    tenant = str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug="takeover-co")).json()["external_ref"])
    db = SessionLocal()
    victim_org = Organization(name="Victim", domain=f"victim-{uuid.uuid4().hex[:6]}.com", is_active=True)
    db.add(victim_org)
    db.flush()
    db.add(User(name="Victim Admin", email="boss@victim-test.com", password_hash="x",
                role=UserRole.admin, organization_id=victim_org.id, is_active=True))
    db.commit()
    db.close()

    r, _ = _launch(client, tenant, org_id, "boss@victim-test.com")
    assert r.status_code == 409

    # Nor can a launch name a workspace that isn't linked, or the wrong organization.
    r, _ = _launch(client, str(uuid.uuid4()), org_id, "x@takeover-test.com")
    assert r.status_code == 403
    r, _ = _launch(client, tenant, org_id + 999999, "x@takeover-test.com")
    assert r.status_code == 403


def test_switched_off_user_or_suspended_org_cannot_launch(client):
    tenant = str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug="off-co")).json()["external_ref"])
    person = {"id": str(uuid.uuid4()), "email": "gone@off-co-test.com", "name": "Gone", "role": "admin"}
    stays = {"id": str(uuid.uuid4()), "email": "stays@off-co-test.com", "name": "Stays", "role": "admin"}
    _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": [person, stays]})
    _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": [stays]})
    r, _ = _launch(client, tenant, org_id, "gone@off-co-test.com")
    assert r.status_code == 403

    db = SessionLocal()
    db.query(Organization).filter(Organization.id == org_id).update({"is_active": False})
    db.commit()
    db.close()
    r, _ = _launch(client, tenant, org_id, "new@off-co-test.com")
    assert r.status_code == 403


# ── Read-only queries (Ask Mira) ─────────────────────────────────────────────

def _query(client, tenant_id, actor, kind, params=None, *, use="query", sub=None):
    payload = {"tenant_id": tenant_id, "actor": actor, "kind": kind, "params": params or {}}
    body = json.dumps(payload).encode()
    token = _token(use, sub or tenant_id, bh=hashlib.sha256(body).hexdigest())
    return client.post(
        "/integrations/askmira/query", content=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


def _actor(email, role="admin"):
    return {"id": str(uuid.uuid4()), "email": email, "role": role}


def _hiring_world(client, slug):
    """A linked organization with an admin, a recruiter, two jobs and three candidates
    (one an auto-created placeholder), and a second linked organization with its own."""
    from datetime import datetime, timedelta

    from app.models import Candidate, InterviewSession, InterviewToken, Job
    from app.models.candidate import CandidateStatus
    from app.models.interview import SessionStatus
    from app.models.job import JobStatus

    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug=slug)).json()["external_ref"])
    other_org = int(
        _provision(client, "/organizations", _company(other, slug=f"{slug}-other")).json()["external_ref"]
    )
    people = [
        {"id": str(uuid.uuid4()), "email": f"hr@{slug}-test.com", "name": "HR", "role": "admin"},
        {"id": str(uuid.uuid4()), "email": f"mgr@{slug}-test.com", "name": "Mgr", "role": "recruiter"},
    ]
    r = _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people})
    assert r.status_code == 200, r.text
    _provision(client, "/users/sync", {"tenant_id": other, "complete": True, "users": [
        {"id": str(uuid.uuid4()), "email": f"hr@{slug}-other-test.com", "name": "Other HR", "role": "admin"},
    ]})

    now = datetime.utcnow()
    db = SessionLocal()
    backend = Job(title="Backend Engineer", department="Engineering", location="Pune", job_type="Full-time",
                  openings=2, status=JobStatus.open, organization_id=org_id)
    design = Job(title="Product Designer", department="Design", location="Remote", job_type="Full-time",
                 openings=1, status=JobStatus.draft, organization_id=org_id)
    secret_job = Job(title="Secret Role", department="Elsewhere", location="Delhi", job_type="Full-time",
                     openings=5, status=JobStatus.open, organization_id=other_org)
    db.add_all([backend, design, secret_job])
    db.flush()
    priya = Candidate(name="Priya Nair", email=f"priya@{slug}-cand.com", phone="+91 90000 00001",
                      job_id=backend.id, status=CandidateStatus.interview, candidate_stage="AI Round",
                      interview_status="Scheduled", interview_date=now + timedelta(days=2))
    ravi = Candidate(name="Ravi Kumar", email=f"ravi@{slug}-cand.com", job_id=backend.id,
                     status=CandidateStatus.applied, candidate_stage="AI Round",
                     interview_status="Terminated – Cheating Detected",
                     interview_date=now - timedelta(days=1),
                     score=92.0, ai_cheating_score=10.0, resume_fit_score="high")
    placeholder = Candidate(name="Pending upload", email=f"pending_{uuid.uuid4().hex[:6]}@resume.local",
                            job_id=backend.id)
    stranger = Candidate(name="Other Org Person", email=f"x@{slug}-cand.com", job_id=secret_job.id,
                         interview_status="Scheduled", interview_date=now + timedelta(days=1))
    db.add_all([priya, ravi, placeholder, stranger])
    db.flush()
    token = InterviewToken(job_id=backend.id, token=secrets.token_hex(16))
    db.add(token)
    db.flush()
    db.add(InterviewSession(token_id=token.id, candidate_id=ravi.id, job_id=backend.id,
                            status=SessionStatus.completed, completed_at=now - timedelta(days=1)))
    db.commit()
    db.close()
    return tenant, other, people


def test_query_answers_for_the_linked_organization_only(client):
    from datetime import datetime, timedelta, timezone

    tenant, other, people = _hiring_world(client, "hire-q")
    hr = _actor(people[0]["email"])

    r = _query(client, tenant, hr, "overview")
    assert r.status_code == 200, r.text
    overview = r.json()
    assert overview["kind"] == "overview"
    assert overview["jobs"] == {"Open": 1, "Draft": 1}
    assert overview["open_positions"] == 2  # the other organization's five are not here
    assert overview["candidates"] == {"Interview": 1, "Applied": 1}  # the placeholder is no applicant
    assert overview["upcoming_interviews"] == 1
    assert overview["completed_interviews_30d"] == 1

    jobs = _query(client, tenant, hr, "jobs").json()
    assert jobs["total"] == 2
    by_title = {job["title"]: job for job in jobs["jobs"]}
    assert set(by_title) == {"Backend Engineer", "Product Designer"}
    assert by_title["Backend Engineer"]["applicants"] == 2
    assert by_title["Backend Engineer"]["interviews_held"] == 1
    assert _query(client, tenant, hr, "jobs", {"status": "draft"}).json()["total"] == 1
    assert _query(client, tenant, hr, "jobs", {"query": "engin"}).json()["total"] == 1

    r = _query(client, tenant, hr, "candidates")
    candidates = r.json()
    assert {c["name"] for c in candidates["candidates"]} == {"Priya Nair", "Ravi Kumar"}
    ravi = next(c for c in candidates["candidates"] if c["name"] == "Ravi Kumar")
    assert ravi["interview"] == "Ended early"
    # No contact details, scores, fit score or proctoring finding ever leave.
    text = r.text.lower()
    for word in ("cheat", "score", "priya@", "+91", "resume", "high"):
        assert word not in text, word
    assert _query(client, tenant, hr, "candidates", {"query": "pri"}).json()["total"] == 1
    applied = _query(client, tenant, hr, "candidates", {"status": "applied"}).json()
    assert [c["name"] for c in applied["candidates"]] == ["Ravi Kumar"]
    # A LIKE wildcard in the search is taken literally.
    assert _query(client, tenant, hr, "candidates", {"query": "%"}).json()["total"] == 0

    now = datetime.now(timezone.utc)
    window = {"start": (now - timedelta(days=3)).isoformat(), "end": (now + timedelta(days=3)).isoformat()}
    interviews = _query(client, tenant, hr, "interviews", window).json()
    assert [i["candidate"] for i in interviews["interviews"]] == ["Ravi Kumar", "Priya Nair"]
    assert [i["status"] for i in interviews["interviews"]] == ["Ended early", "Scheduled"]

    # A recruiter sees what they see in the tool: the whole organization.
    mgr = _actor(people[1]["email"], role="recruiter")
    assert _query(client, tenant, mgr, "jobs").json()["total"] == 2

    # The other workspace sees only its own.
    other_hr = _actor("hr@hire-q-other-test.com")
    assert [j["title"] for j in _query(client, other, other_hr, "jobs").json()["jobs"]] == ["Secret Role"]


def test_query_candidates_carry_their_candidate_id_and_can_be_found_by_it(client):
    tenant, other, people = _hiring_world(client, "hire-id")
    hr = _actor(people[0]["email"])
    listed = _query(client, tenant, hr, "candidates").json()["candidates"]
    ids = {c["name"]: c["candidate_id"] for c in listed}
    # Numbered per organization in the order they were added (the placeholder took 3).
    assert ids == {"Priya Nair": "CAND-00001", "Ravi Kumar": "CAND-00002"}
    found = _query(client, tenant, hr, "candidates", {"query": "CAND-00002"}).json()
    assert [c["name"] for c in found["candidates"]] == ["Ravi Kumar"]
    # The other organization's CAND-00001 is its own candidate, never this one.
    other_hr = _actor("hr@hire-id-other-test.com")
    theirs = _query(client, other, other_hr, "candidates", {"query": "cand-1"}).json()
    assert [c["name"] for c in theirs["candidates"]] == ["Other Org Person"]


def test_candidate_lookup_finds_by_id_name_or_email_for_hr_only(client):
    tenant, other, people = _hiring_world(client, "hire-look")
    hr = _actor(people[0]["email"])

    by_id = _query(client, tenant, hr, "candidate_lookup", {"query": "cand-2"})
    assert by_id.status_code == 200, by_id.text
    found = by_id.json()["candidates"]
    assert found[0]["candidate_id"] == "CAND-00002" and found[0]["name"] == "Ravi Kumar"
    # What joining needs, and nothing from the interview.
    assert found[0]["email"] == "ravi@hire-look-cand.com"
    for word in ("score", "cheat", "fit", "high"):
        assert word not in by_id.text.lower(), word

    by_name = _query(client, tenant, hr, "candidate_lookup", {"query": "priya"}).json()
    assert [c["name"] for c in by_name["candidates"]] == ["Priya Nair"]
    assert by_name["candidates"][0]["phone"] == "+91 90000 00001"
    by_email = _query(client, tenant, hr, "candidate_lookup", {"query": "ravi@hire-look"}).json()
    assert [c["candidate_id"] for c in by_email["candidates"]] == ["CAND-00002"]
    # Too short to search, the placeholder of an upload, and another workspace's people: nothing.
    assert _query(client, tenant, hr, "candidate_lookup", {"query": "p"}).json()["total"] == 0
    assert _query(client, tenant, hr, "candidate_lookup", {"query": "pending"}).json()["total"] == 0
    assert _query(client, tenant, hr, "candidate_lookup", {"query": "Other Org"}).json()["total"] == 0
    # The other workspace's own CAND-00001 is its candidate.
    theirs = _query(
        client, other, _actor("hr@hire-look-other-test.com"), "candidate_lookup", {"query": "CAND-00001"}
    ).json()
    assert [c["name"] for c in theirs["candidates"]] == ["Other Org Person"]

    # Contact details: AskMira's HR only.
    mgr = _actor(people[1]["email"], role="recruiter")
    assert _query(client, tenant, mgr, "candidate_lookup", {"query": "priya"}).status_code == 403


def test_query_refuses_strangers_other_workspaces_and_other_tokens(client):
    tenant, other, people = _hiring_world(client, "hire-r")
    hr = _actor(people[0]["email"])

    # A provisioning or launch token is not a query token.
    assert _query(client, tenant, hr, "jobs", use="provision").status_code == 401
    assert _query(client, tenant, hr, "jobs", use="launch").status_code == 401
    # A token for one workspace can't ask about another.
    assert _query(client, other, hr, "jobs", sub=tenant).status_code == 401
    # Someone from the other organization can't read this one.
    assert _query(client, tenant, _actor("hr@hire-r-other-test.com"), "jobs").status_code == 403
    # Nor can someone unknown here, or someone AskMira gives no hiring role.
    assert _query(client, tenant, _actor("nobody@hire-r-test.com"), "jobs").status_code == 403
    assert _query(client, tenant, _actor(people[0]["email"], role="employee"), "jobs").status_code == 403
    # A workspace that isn't linked is not found.
    assert _query(client, str(uuid.uuid4()), hr, "jobs").status_code == 404
    assert _query(client, tenant, hr, "salaries").status_code == 422
    # More than a year (366 days) is refused.
    too_long = {"start": "2025-01-01T00:00:00+00:00", "end": "2026-12-31T00:00:00+00:00"}
    assert _query(client, tenant, hr, "interviews", too_long).status_code == 422

    # Switched off by AskMira: no more answers.
    _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": people[1:]})
    assert _query(client, tenant, hr, "jobs").status_code == 403


# ── Connecting from AskMira, per organization ───────────────────────────────

CALLBACK = "https://askmira.test/settings/connectors/callback"


def _pkce():
    import base64
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def _approve(client, headers, tenant, challenge, redirect_uri=CALLBACK):
    return client.post("/integrations/askmira/connect/approve", headers=headers, json={
        "tenant_id": tenant, "tenant_name": "CGB Solutions", "redirect_uri": redirect_uri,
        "state": "opaque-state-from-askmira", "challenge": challenge,
    })


def _connect(client, headers, tenant):
    """Allow, then swap the code as AskMira's server would. Returns the secret."""
    from urllib.parse import parse_qs, urlparse
    verifier, challenge = _pkce()
    allowed = _approve(client, headers, tenant, challenge)
    assert allowed.status_code == 200, allowed.text
    query = parse_qs(urlparse(allowed.json()["redirect_to"]).query)
    assert query["state"] == ["opaque-state-from-askmira"] and query["product"] == ["interview"]
    swapped = client.post("/integrations/askmira/connect/token",
                          json={"code": query["code"][0], "verifier": verifier, "tenant_id": tenant})
    assert swapped.status_code == 200, swapped.text
    return swapped.json()


def _fresh_org():
    """An organization of its own, and its admin's headers: tests here connect and disconnect."""
    from app.auth import create_access_token
    with SessionLocal() as db:
        org = Organization(name=f"Conn {uuid.uuid4().hex[:6]}", domain=f"conn-{uuid.uuid4().hex[:8]}.test",
                           is_active=True)
        db.add(org)
        db.flush()
        admin = User(name="Org Admin", email=f"admin-{uuid.uuid4().hex[:8]}@{org.domain}",
                     password_hash=hash_password("x" * 12), role=UserRole.admin,
                     organization_id=org.id, is_active=True)
        db.add(admin)
        db.commit()
        token = create_access_token(admin.id, admin.role.value, admin.organization_id)
        return org.id, {"Authorization": f"Bearer {token}"}


def _sync(client, tenant, secret, users):
    return _provision(client, "/users/sync", {"tenant_id": tenant, "complete": True, "users": users},
                      secret=secret)


def test_an_org_admin_connects_and_the_secret_reaches_only_that_org(client, world):
    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
    org_id, admin = _fresh_org()
    me = client.get("/integrations/askmira/my-connection", headers=admin).json()
    assert me["connected"] is False

    made = _connect(client, admin, tenant)
    assert made["external_ref"] == str(org_id) and len(made["secret"]) >= 32
    secret = made["secret"]
    with SessionLocal() as db:
        from app.models.askmira import AskmiraOrgConnection
        row = db.get(AskmiraOrgConnection, org_id)
        assert row.askmira_name == "CGB Solutions" and secret not in row.secret_nonce  # never stored
        assert db.get(Organization, org_id).askmira_tenant_id == tenant

    people = [{"id": str(uuid.uuid4()), "email": f"hire-{uuid.uuid4().hex[:6]}@conn-test.com", "name": "HR",
               "role": "admin"}]
    assert _sync(client, tenant, secret, people).status_code == 200
    # The server-wide secret no longer speaks for a workspace that connected itself…
    assert _sync(client, tenant, SECRET, people).status_code == 401
    # …and this workspace's secret can't speak for any other.
    assert _sync(client, other, secret, people).status_code == 401

    status = client.get("/integrations/askmira/my-connection", headers=admin).json()
    assert status["connected"] is True and status["askmira_origin"] == "https://askmira.test"

    # Disconnected here: the secret stops working at once.
    gone = client.delete("/integrations/askmira/my-connection", headers=admin)
    assert gone.status_code == 200 and gone.json()["connected"] is False
    assert _sync(client, tenant, secret, people).status_code == 401


def test_a_code_is_one_use_and_useless_without_the_verifier(client, world):
    from urllib.parse import parse_qs, urlparse
    tenant = str(uuid.uuid4())
    org_id, admin = _fresh_org()
    verifier, challenge = _pkce()
    code = parse_qs(urlparse(_approve(client, admin, tenant, challenge).json()["redirect_to"]).query)["code"][0]
    swap = lambda v, t=tenant: client.post(  # noqa: E731
        "/integrations/askmira/connect/token", json={"code": code, "verifier": v, "tenant_id": t})
    assert swap(secrets.token_urlsafe(48)).status_code == 400  # wrong verifier burns the code
    assert swap(verifier).status_code == 400
    with SessionLocal() as db:
        assert db.get(Organization, org_id).askmira_tenant_id is None


def test_only_an_org_admin_may_allow_and_only_to_an_askmira_callback(client, world):
    tenant = str(uuid.uuid4())
    _, challenge = _pkce()
    assert _approve(client, world.orphan, tenant, challenge).status_code == 403  # recruiter, no org
    assert _approve(client, world.root, tenant, challenge).status_code == 403  # no organization to give
    for bad in ("http://askmira.test/settings/connectors/callback",  # plain http off localhost
                "https://evil.test/steal",  # not AskMira's callback
                "https://askmira.test/settings/connectors/callback?next=//evil.test"):
        assert _approve(client, world.admin_b, tenant, challenge, redirect_uri=bad).status_code == 422, bad


def test_an_org_connects_to_one_workspace_and_askmira_can_revoke(client, world):
    tenant = str(uuid.uuid4())
    _, admin = _fresh_org()
    secret = _connect(client, admin, tenant)["secret"]
    _, challenge = _pkce()
    assert _approve(client, admin, str(uuid.uuid4()), challenge).status_code == 409
    # Nor may a second organization take a workspace that is already connected.
    _, someone_else = _fresh_org()
    assert _approve(client, someone_else, tenant, challenge).status_code == 409

    body = json.dumps({"tenant_id": tenant}).encode()
    revoke = _token("revoke", tenant, secret=secret, bh=hashlib.sha256(body).hexdigest())
    done = client.post("/integrations/askmira/connect/revoke", content=body,
                       headers={"Authorization": f"Bearer {revoke}", "Content-Type": "application/json"})
    assert done.status_code == 200
    assert client.get("/integrations/askmira/my-connection", headers=admin).json()["connected"] is False


def test_a_super_admin_of_the_connected_org_reads_it_and_signs_in_as_its_admin_only(client, world):
    tenant = str(uuid.uuid4())
    org_id, admin = _fresh_org()
    secret = _connect(client, admin, tenant)["secret"]
    with SessionLocal() as db:
        owner = User(name="Owner", email=f"owner-{uuid.uuid4().hex[:6]}@conn-test.com",
                     password_hash=hash_password("x" * 12), role=UserRole.super_admin,
                     organization_id=org_id, is_active=True)
        db.add(owner)
        db.commit()
        owner_email = owner.email

    def ask(email):
        payload = {"tenant_id": tenant, "actor": {"id": str(uuid.uuid4()), "email": email, "role": "admin"},
                   "kind": "jobs", "params": {}}
        body = json.dumps(payload).encode()
        tok = _token("query", tenant, secret=secret, bh=hashlib.sha256(body).hexdigest())
        return client.post("/integrations/askmira/query", content=body,
                           headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})

    assert ask(owner_email).status_code == 200  # reads this organization's jobs

    launch = _token("launch", str(uuid.uuid4()), secret=secret, tid=tenant, ext=str(org_id),
                    email=owner_email, name="Owner", role="admin")
    signed_in = client.post("/auth/askmira/exchange", json={"token": launch})
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()["user"]["role"] == "admin"
    scoped = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}

    # The session acts as an admin of this organization only.
    assert client.get("/auth/me", headers=scoped).json()["role"] == "admin"
    assert client.get("/integrations/askmira/my-connection", headers=scoped).status_code == 200
    assert client.get("/organizations/", headers=scoped).status_code == 403  # platform-wide: no
    # Renewing keeps it scoped: it never turns back into a super admin session.
    renewed = client.post("/auth/refresh", headers=scoped)
    assert renewed.status_code == 200
    again = {"Authorization": f"Bearer {renewed.json()['access_token']}"}
    assert client.get("/organizations/", headers=again).status_code == 403
    assert client.get("/auth/me", headers=again).json()["role"] == "admin"
    # The account itself is untouched: with its own password it is still a super admin.
    with SessionLocal() as db:
        owner = db.query(User).filter(User.email == owner_email).one()
        assert owner.role == UserRole.super_admin and owner.askmira_user_id is None
        from app.auth import create_access_token
        full = {"Authorization": f"Bearer {create_access_token(owner.id, 'super_admin', owner.organization_id)}"}
    assert client.get("/organizations/", headers=full).status_code == 200

    # A super admin of no organization (or another one) is never signed in from AskMira.
    root_launch = _token("launch", str(uuid.uuid4()), secret=secret, tid=tenant, ext=str(org_id),
                         email="root@platform.test", name="Root", role="admin")
    assert client.post("/auth/askmira/exchange", json={"token": root_launch}).status_code == 409


# ── Actions: job openings for an order win (POST /integrations/askmira/act) ──


def _act(client, tenant_id, kind, params, *, email, role="admin", use="act", jti=None):
    payload = {"tenant_id": tenant_id, "actor": {"id": "u-1", "email": email, "role": role},
               "kind": kind, "params": params}
    body = json.dumps(payload).encode()
    extra = {"jti": jti} if jti else {}
    token = _token(use, tenant_id, bh=hashlib.sha256(body).hexdigest(), **extra)
    return client.post(
        "/integrations/askmira/act", content=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


def _act_org(client, slug, *, max_jobs=0):
    tenant = str(uuid.uuid4())
    org_id = int(_provision(client, "/organizations", _company(tenant, slug=slug)).json()["external_ref"])
    db = SessionLocal()
    org = db.query(Organization).filter(Organization.id == org_id).one()
    org.max_jobs = max_jobs
    org.total_jobs_used = 0
    email = f"hr-{slug}@{slug}-test.com"
    db.add(User(name="HR", email=email, password_hash=hash_password("Passw0rd!!"),
                role=UserRole.admin, organization_id=org_id, is_active=True))
    db.commit()
    db.close()
    return tenant, org_id, email


def _role(i, **extra):
    return {"key": f"PO-1:{i}", "title": f"Developer {i} (Kestrel)", "location": "Pune",
            "emp_type": "Hybrid", "experience_min": 4, "experience_max": 6, "openings": 2,
            "skills": [{"name": "OutSystems"}], **extra}


def test_a_job_is_opened_once_per_key_as_an_admin_here(client):
    from app.models.askmira import AskmiraJobRequest
    from app.models.job import Job, JobStatus

    tenant, org_id, email = _act_org(client, "act-once")
    first = _act(client, tenant, "job.open", _role(1), email=email)
    assert first.status_code == 200, first.text
    job = first.json()["job"]
    assert first.json()["existing"] is False and job["status"] == "Open" and job["openings"] == 2
    # The same key again (a retry, or the order sent twice): the same job, no second one.
    again = _act(client, tenant, "job.open", _role(1), email=email)
    assert again.json()["existing"] is True and again.json()["job"]["ref"] == job["ref"]
    db = SessionLocal()
    assert db.query(Job).filter(Job.organization_id == org_id).count() == 1
    assert db.query(AskmiraJobRequest).filter(AskmiraJobRequest.organization_id == org_id).count() == 1
    made = db.query(Job).filter(Job.organization_id == org_id).one()
    assert made.status == JobStatus.open and [s.name for s in made.skills] == ["OutSystems"]
    db.close()


@pytest.fixture
def matching_on(monkeypatch):
    """The Talent Agent on, with matching events captured instead of sent.
    Returns (events, switch_on) — switch_on(org_id) turns Loop B on for an org."""
    from app.agent import client as agent_client
    from app.talent.config import talent_config
    from app.talent.settings import get_or_create_settings

    monkeypatch.setattr(talent_config, "TALENT_AGENT_ENABLED", True)
    captured = []
    agent_client.set_sink(lambda name, data: captured.append((name, data)))

    def switch_on(org_id):
        with SessionLocal() as db:
            get_or_create_settings(db, org_id).flags = {"match": True}
            db.commit()

    yield captured, switch_on
    agent_client.set_sink(None)


def test_a_job_opened_from_askmira_is_matched_like_one_opened_by_hand(client, matching_on):
    """Phase 0 acceptance: /act job.open used to stop after the interview token,
    so Loop B never heard of the job. It now goes through job_opening.open_job."""
    from app.auth import create_access_token
    from app.models.interview import InterviewToken
    from app.models.job import Job
    from app.models.job_metadata import JobMetadata
    from app.models.talent import AuditLog

    events, switch_on = matching_on
    tenant, org_id, email = _act_org(client, "act-match")
    switch_on(org_id)

    opened = _act(client, tenant, "job.open", _role(1), email=email)
    assert opened.status_code == 200, opened.text
    # Sessions in `with` blocks: a failed assertion must not leave one open
    # (the session teardown's drop_all would wait on its locks forever).
    with SessionLocal() as db:
        by_askmira = db.query(Job).filter(Job.organization_id == org_id).one()
        admin = db.query(User).filter(func.lower(User.email) == email).one()
        headers = {"Authorization": f"Bearer {create_access_token(admin.id, admin.role.value, org_id)}"}
        assert ("talent/job.updated", {"job_id": by_askmira.id}) in events
        # The same follow-up work as the Jobs page: JD metadata and an interview token.
        assert db.query(JobMetadata).filter(JobMetadata.job_id == by_askmira.id).count() == 1
        assert db.query(InterviewToken).filter(InterviewToken.job_id == by_askmira.id,
                                               InterviewToken.is_active.is_(True)).count() == 1
        opened_row = db.query(AuditLog).filter(AuditLog.action == "job.opened",
                                               AuditLog.subject_id == str(by_askmira.id)).one()
        assert opened_row.detail == {"source": "askmira", "key": "PO-1:1"}

    # The same key again opens nothing and asks for no second match run.
    events.clear()
    assert _act(client, tenant, "job.open", _role(1), email=email).json()["existing"] is True
    assert events == []

    by_hand = client.post("/jobs/", headers=headers, json={
        "title": "Developer (by hand)", "department": "Delivery", "location": "Pune",
        "job_type": "Full Time", "status": "Open",
    })
    assert by_hand.status_code == 201, by_hand.text
    with SessionLocal() as db:
        hand_job = db.query(Job).filter(Job.organization_id == org_id, Job.id != by_askmira.id).one()
        assert ("talent/job.updated", {"job_id": hand_job.id}) in events
        assert by_hand.json()["interview_token"]
        assert db.query(AuditLog).filter(AuditLog.action == "job.opened",
                                         AuditLog.subject_id == str(hand_job.id)).one().detail["source"] == "manual"


def test_every_way_of_opening_a_job_goes_through_open_job(client, matching_on, monkeypatch):
    from app.auth import create_access_token
    from app.services import job_opening

    tenant, org_id, email = _act_org(client, "act-oneway")
    sources = []
    real = job_opening.open_job

    def spy(*args, **kwargs):
        sources.append(kwargs["source"])
        return real(*args, **kwargs)

    monkeypatch.setattr(job_opening, "open_job", spy)
    assert _act(client, tenant, "job.open", _role(1), email=email).status_code == 200
    with SessionLocal() as db:
        admin = db.query(User).filter(func.lower(User.email) == email).one()
        headers = {"Authorization": f"Bearer {create_access_token(admin.id, admin.role.value, org_id)}"}
    made = client.post("/jobs/", headers=headers, json={
        "title": "Analyst", "department": "Ops", "location": "Pune", "job_type": "Full Time"})
    assert made.status_code == 201, made.text
    assert sources == ["askmira", "manual"]


def test_a_job_and_its_key_are_written_together_or_not_at_all(client, monkeypatch):
    """A failure after the job row is inserted (here: writing the caller's
    record) leaves no job, no token, no audit row and no used quota slot."""
    from app.models.interview import InterviewToken
    from app.models.job import Job
    from app.models.talent import AuditLog
    from app.schemas.job import JobCreate
    from app.services import job_opening

    _, org_id, _ = _act_org(client, "act-atomic", max_jobs=3)

    def broken_link(session, job):
        raise RuntimeError("caller's record could not be written")

    with SessionLocal() as db, pytest.raises(RuntimeError):
        job_opening.open_job(
            db, JobCreate(title="Atomic", department="Ops", location="Pune", job_type="Full Time"),
            org_id=org_id, source="manual", actor="system", link=broken_link,
        )
    with SessionLocal() as db:
        assert db.query(Job).filter(Job.organization_id == org_id).count() == 0
        assert db.query(InterviewToken).join(Job, Job.id == InterviewToken.job_id).filter(
            Job.organization_id == org_id).count() == 0
        assert db.query(AuditLog).filter(AuditLog.action == "job.opened",
                                         AuditLog.organization_id == org_id).count() == 0
        assert db.query(Organization).filter(Organization.id == org_id).one().total_jobs_used == 0


def test_the_same_key_asked_twice_at_once_opens_one_job(client, monkeypatch):
    """Two requests with one key both pass the "already opened?" check; the
    second's key row collides with the first's, so its whole transaction (job,
    token, quota slot) rolls back and it answers with the first job."""
    from app.models.job import Job
    from app.routers import askmira

    tenant, org_id, email = _act_org(client, "act-race", max_jobs=5)
    assert _act(client, tenant, "job.open", _role(1), email=email).status_code == 200
    real = askmira._find_requested_job
    calls = []

    def blind_first(db, org, key):
        calls.append(key)
        return None if len(calls) == 1 else real(db, org, key)

    monkeypatch.setattr(askmira, "_find_requested_job", blind_first)
    again = _act(client, tenant, "job.open", _role(1), email=email)
    assert again.status_code == 200, again.text
    assert again.json()["existing"] is True and len(calls) == 2
    with SessionLocal() as db:
        assert db.query(Job).filter(Job.organization_id == org_id).count() == 1
        assert db.query(Organization).filter(Organization.id == org_id).one().total_jobs_used == 1


def test_an_action_needs_an_act_token_used_once_by_someone_who_hires_here(client):
    tenant, _, email = _act_org(client, "act-guard")
    # A read token never writes.
    assert _act(client, tenant, "job.open", _role(1), email=email, use="query").status_code == 401
    # The same token twice: refused the second time.
    jti = secrets.token_urlsafe(18)
    assert _act(client, tenant, "job.open", _role(1), email=email, jti=jti).status_code == 200
    assert _act(client, tenant, "job.open", _role(2), email=email, jti=jti).status_code == 401
    # Someone who is not an admin or recruiter of this organization.
    assert _act(client, tenant, "job.open", _role(3), email="nobody@nowhere-test.com").status_code == 403
    assert _act(client, tenant, "job.open", _role(3), email=email, role="employee").status_code == 403
    # Anything odd in the request is refused before anything is made.
    bad = _act(client, tenant, "job.open", _role(4, experience_min=6, experience_max=4), email=email)
    assert bad.status_code == 422
    assert _act(client, tenant, "job.delete_all", {}, email=email).status_code == 422


def test_the_job_quota_refuses_with_how_much_is_used(client):
    tenant, org_id, email = _act_org(client, "act-quota", max_jobs=2)
    assert _act(client, tenant, "job.open", _role(1), email=email).status_code == 200
    assert _act(client, tenant, "job.open", _role(2), email=email).status_code == 200
    third = _act(client, tenant, "job.open", _role(3), email=email)
    assert third.status_code == 409
    assert "allows 2 job openings and all 2 are used" in third.json()["detail"]
    db = SessionLocal()
    assert db.query(Organization).filter(Organization.id == org_id).one().total_jobs_used == 2
    db.close()


def test_withdrawing_takes_the_job_back_and_its_quota_slot_unless_someone_applied(client):
    from app.models.candidate import Candidate
    from app.models.job import Job

    tenant, org_id, email = _act_org(client, "act-undo", max_jobs=5)
    assert _act(client, tenant, "job.open", _role(1), email=email).status_code == 200
    assert _act(client, tenant, "job.open", _role(2), email=email).status_code == 200
    undone = _act(client, tenant, "job.withdraw", {"key": "PO-1:1"}, email=email)
    assert undone.status_code == 200 and undone.json()["withdrawn"] is True
    db = SessionLocal()
    assert db.query(Organization).filter(Organization.id == org_id).one().total_jobs_used == 1
    remaining = db.query(Job).filter(Job.organization_id == org_id).one()
    db.add(Candidate(name="Applicant", email="applicant@cand-test.com", job_id=remaining.id))
    db.commit()
    db.close()
    # Nothing to undo: said, not an error.
    assert _act(client, tenant, "job.withdraw", {"key": "PO-1:1"}, email=email).json()["withdrawn"] is False
    # Someone applied: left open.
    kept = _act(client, tenant, "job.withdraw", {"key": "PO-1:2"}, email=email)
    assert kept.status_code == 409 and "applicant" in kept.json()["detail"]


def test_hires_give_hr_the_details_onboarding_needs_and_nobody_else(client):
    """A candidate marked Hired, with contact details, for AskMira's HR to add as a joiner."""
    from app.models import Candidate
    from app.models.candidate import CandidateStatus

    tenant, other, people = _hiring_world(client, "hire-h")
    db = SessionLocal()
    priya = db.query(Candidate).filter(Candidate.email == "priya@hire-h-cand.com").first()
    priya.status = CandidateStatus.hired
    priya.location = "Pune"
    db.commit()
    db.close()

    hr = _actor(people[0]["email"])
    r = _query(client, tenant, hr, "hires")
    assert r.status_code == 200, r.text
    hires = r.json()
    assert hires["total"] == 1
    [hire] = hires["hires"]
    assert hire["name"] == "Priya Nair"
    assert hire["email"] == "priya@hire-h-cand.com"
    assert hire["phone"] == "+91 90000 00001"
    assert (hire["job"], hire["department"], hire["location"]) == ("Backend Engineer", "Engineering", "Pune")
    # Nothing from the interview leaves with it.
    for word in ("score", "cheat", "fit", "resume"):
        assert word not in r.text.lower(), word

    # A recruiter (a hiring manager in AskMira) is refused: contact details are HR's.
    mgr = _actor(people[1]["email"], role="recruiter")
    assert _query(client, tenant, mgr, "hires").status_code == 403
    # The other workspace sees none of them.
    other_hr = _actor("hr@hire-h-other-test.com")
    assert _query(client, other, other_hr, "hires").json()["hires"] == []
