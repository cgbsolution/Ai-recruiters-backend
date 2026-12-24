"""
Candidates page as the master list: GET /resume-database/not-on-a-job lists
every parsed resume of the caller's organization whose email matches no
candidate on any of the organization's jobs (case-insensitive), one per email.

Uses its own organizations so the shared `world` tenants stay untouched.
"""
import secrets

import pytest

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Candidate, Job, Organization, ResumeMetadata, User, UserRole
from app.models.job import JobStatus
from app.refs import encode_ref


def _headers(u):
    return {"Authorization": f"Bearer {create_access_token(u.id, u.role.value, u.organization_id)}"}


@pytest.fixture(scope="module")
def pool(client):
    tag = secrets.token_hex(3)
    with SessionLocal() as db:
        org_p = Organization(name=f"Pool P {tag}", domain=f"poolp{tag}.test", is_active=True, allow_resume_database=True)
        org_q = Organization(name=f"Pool Q {tag}", domain=f"poolq{tag}.test", is_active=True, allow_resume_database=True)
        org_r = Organization(name=f"Pool R {tag}", domain=f"poolr{tag}.test", is_active=True, allow_resume_database=False)
        db.add_all([org_p, org_q, org_r])
        db.flush()

        def user(name, role, org):
            u = User(name=name, email=f"{name.lower()}.{tag}@{org.domain}", role=role, organization_id=org.id,
                     password_hash=hash_password("correct-horse-battery"), is_active=True, is_email_verified=True)
            db.add(u)
            db.flush()
            return u

        admin_p = user("Pam", UserRole.admin, org_p)
        rec_p = user("Pete", UserRole.recruiter, org_p)
        admin_q = user("Quinn", UserRole.admin, org_q)
        admin_r = user("Rory", UserRole.admin, org_r)

        def job(title, org):
            j = Job(title=title, department="Delivery", location="Pune", job_type="Full-time", status=JobStatus.open,
                    organization_id=org.id, openings=1)
            db.add(j)
            db.flush()
            return j

        job_p = job("P Java Lead", org_p)
        job_q = job("Q Role", org_q)
        db.add_all([
            Candidate(name="Linked Person", email=f"Linked.{tag}@Mail.co", job_id=job_p.id),
            Candidate(name="Q Linked", email=f"cross.{tag}@mail.co", job_id=job_q.id),
        ])

        def resume(org, email, status="completed", **kw):
            m = ResumeMetadata(organization_id=org.id, candidate_email=email, parsing_status=status, **kw)
            db.add(m)
            db.flush()
            return m

        resume(org_p, f"linked.{tag}@mail.co", candidate_name="Linked Person")           # on a job: hidden
        free1 = resume(org_p, f"free1.{tag}@mail.co", candidate_name="Asha Java", current_designation="Java Developer",
                       skills='["Java", "Spring"]', location="Pune")
        resume(org_p, f"free2.{tag}@mail.co", candidate_name="Old Resume")
        free2_new = resume(org_p, f"FREE2.{tag}@mail.co", candidate_name="New Resume")    # same person, newer
        cross = resume(org_p, f"cross.{tag}@mail.co", candidate_name="Cross Org")         # on a job only in Q
        resume(org_p, f"pend.{tag}@mail.co", status="pending")                             # not parsed yet
        resume(org_p, f"fail.{tag}@mail.co", status="failed")                              # failed
        resume(org_q, f"free1.{tag}@mail.co", candidate_name="Q's copy")                   # other tenant
        resume(org_r, f"rr.{tag}@mail.co", candidate_name="R person")
        db.commit()

        class W:
            pass

        w = W()
        w.tag = tag
        w.h_admin_p, w.h_rec_p, w.h_admin_q, w.h_admin_r = (_headers(u) for u in (admin_p, rec_p, admin_q, admin_r))
        w.job_p_ref = encode_ref("job", job_p.id)
        w.free1, w.free2_new, w.cross = free1.id, free2_new.id, cross.id
        w.org_p = org_p.id
        return w


def _list(client, headers, **params):
    resp = client.get("/resume-database/not-on-a-job", headers=headers, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_lists_only_profiles_not_on_a_job_one_per_email_in_my_org(client, pool):
    body = _list(client, pool.h_admin_p)
    ids = [i["id"] for i in body["items"]]
    assert body["total"] == 3
    assert sorted(ids) == sorted([pool.free1, pool.free2_new, pool.cross])
    # The newest resume stands for the person; linking is per organization.
    names = {i["id"]: i["name"] for i in body["items"]}
    assert names[pool.free2_new] == "New Resume"
    assert all("@mail.co" in i["email"].lower() for i in body["items"])


def test_recruiters_see_it_too(client, pool):
    assert _list(client, pool.h_rec_p)["total"] == 3


def test_permissions_recruiters_view_but_only_admins_write(client, pool):
    def perms(headers):
        resp = client.get("/resume-database/permissions", headers=headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert perms(pool.h_admin_p) == {"allowed": True, "can_view": True}
    assert perms(pool.h_rec_p) == {"allowed": False, "can_view": True}
    assert perms(pool.h_admin_r) == {"allowed": False, "can_view": False}  # not enabled for the org


def test_recruiter_browses_and_adds_to_a_job_but_cannot_delete(client, pool):
    found = client.get("/resume-database/search", headers=pool.h_rec_p)
    assert found.status_code == 200 and pool.cross in {i["id"] for i in found.json()["items"]}
    assert client.get(f"/resume-database/{pool.cross}", headers=pool.h_rec_p).status_code == 200
    assert client.delete(f"/resume-database/{pool.cross}", headers=pool.h_rec_p).status_code == 403

    # A person of their own, so the counts in the other tests stay as they are.
    email = f"recadd.{pool.tag}@mail.co"
    with SessionLocal() as db:
        db.add(ResumeMetadata(organization_id=pool.org_p, candidate_email=email, candidate_name="Rec Add",
                              parsing_status="completed"))
        db.commit()
    resp = client.post(f"/jobs/{pool.job_p_ref}/add-matched-candidates", headers=pool.h_rec_p,
                       json={"candidate_emails": [email]})
    assert resp.status_code == 200 and resp.json()["added"] == 1, resp.text
    listed = client.get("/candidates/", headers=pool.h_rec_p)
    assert listed.status_code == 200 and email in {c["email"] for c in listed.json()}


def test_search_and_pages(client, pool):
    found = _list(client, pool.h_admin_p, search="java")
    assert [i["id"] for i in found["items"]] == [pool.free1] and found["total"] == 1
    assert found["items"][0]["skills"] == ["Java", "Spring"]
    first = _list(client, pool.h_admin_p, page=1, page_size=2)
    second = _list(client, pool.h_admin_p, page=2, page_size=2)
    assert first["total"] == second["total"] == 3
    assert len(first["items"]) == 2 and len(second["items"]) == 1
    assert not {i["id"] for i in first["items"]} & {i["id"] for i in second["items"]}


def test_other_tenants_never_see_these_and_no_access_without_the_resume_database(client, pool):
    q = _list(client, pool.h_admin_q)
    assert q["total"] == 1 and q["items"][0]["name"] == "Q's copy"
    resp = client.get("/resume-database/not-on-a-job", headers=pool.h_admin_r)
    assert resp.status_code == 403


def test_adding_a_profile_to_a_job_takes_it_off_the_list(client, pool):
    resp = client.post(f"/jobs/{pool.job_p_ref}/add-matched-candidates", headers=pool.h_admin_p,
                       json={"candidate_emails": [f"free1.{pool.tag}@mail.co"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["added"] == 1
    body = _list(client, pool.h_admin_p)
    assert pool.free1 not in {i["id"] for i in body["items"]} and body["total"] == 2
