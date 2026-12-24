"""
Picking the client on the job form: POST/PUT /jobs with client_id, and
GET /jobs/clients for the dropdown. Uses its own organizations.
"""
import secrets

import pytest

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Job, Organization, User, UserRole
from app.models.ops import Client, JobOps


@pytest.fixture(scope="module")
def desk(client):
    tag = secrets.token_hex(3)
    w = type("W", (), {})()
    w.tag = tag
    with SessionLocal() as db:
        org = Organization(name=f"Cl A {tag}", domain=f"cla{tag}.test", is_active=True)
        other = Organization(name=f"Cl B {tag}", domain=f"clb{tag}.test", is_active=True)
        db.add_all([org, other])
        db.flush()
        for key, role, o in (("admin", UserRole.admin, org), ("rec", UserRole.recruiter, org),
                             ("other", UserRole.recruiter, other)):
            u = User(name=key, email=f"{key}@{o.domain}", role=role, organization_id=o.id, is_active=True,
                     password_hash=hash_password("correct-horse-battery"), is_email_verified=True)
            db.add(u)
            db.flush()
            setattr(w, f"h_{key}", {"Authorization": f"Bearer {create_access_token(u.id, role.value, o.id)}"})
        rows = dict(zeta=Client(organization_id=org.id, name="zeta Corp", first_profiles_sla_hours=24),
                    acme=Client(organization_id=org.id, name="Acme"),
                    old=Client(organization_id=org.id, name="Old Co", is_active=False),
                    foreign=Client(organization_id=other.id, name="Foreign"))
        db.add_all(rows.values())
        db.commit()
        for k, v in rows.items():
            setattr(w, k, v.id)
        w.org = org.id
    return w


def _body(title="Role", **kw):
    return {"title": title, "department": "", "location": "Pune", "job_type": "Full-time", "status": "Open", **kw}


def _open(client, headers, **kw):
    resp = client.post("/jobs/", headers=headers, json=_body(**kw))
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_dropdown_lists_my_active_clients_by_name_for_recruiters_too(client, desk):
    resp = client.get("/jobs/clients", headers=desk.h_rec)
    assert resp.status_code == 200, resp.text
    assert resp.json() == [{"id": desk.acme, "name": "Acme"}, {"id": desk.zeta, "name": "zeta Corp"}]


def test_recruiter_opens_a_job_for_a_client_and_the_board_shows_it(client, desk):
    job = _open(client, desk.h_rec, client_id=desk.zeta)
    assert (job["client_id"], job["client_name"]) == (desk.zeta, "zeta Corp")
    got = client.get(f"/jobs/{job['ref']}", headers=desk.h_rec).json()
    assert got["client_id"] == desk.zeta and got["client_locked"] is True
    card = client.get(f"/ops/jobs/{job['ref']}", headers=desk.h_admin).json()["card"]
    assert card["client"]["id"] == desk.zeta
    with SessionLocal() as db:
        ops, created = db.get(JobOps, job["id"]), db.get(Job, job["id"]).created_at
        assert (ops.first_profiles_due_at - created).total_seconds() == 24 * 3600  # the client's SLA


def test_client_is_optional(client, desk):
    job = _open(client, desk.h_rec)
    assert job["client_id"] is None and job["client_locked"] is False


@pytest.mark.parametrize("which", ["foreign", "old"])
def test_other_tenants_and_inactive_clients_are_refused_and_no_job_is_left(client, desk, which):
    title = f"Refused {which} {desk.tag}"
    resp = client.post("/jobs/", headers=desk.h_rec, json=_body(title, client_id=getattr(desk, which)))
    assert resp.status_code == 404, resp.text
    with SessionLocal() as db:
        assert db.query(Job).filter(Job.title == title).count() == 0
        # and the job quota was not used up by the refusal
        assert (db.get(Organization, desk.org).total_jobs_used or 0) == db.query(Job).filter(
            Job.organization_id == desk.org).count()


def test_editing_keeps_sets_and_protects_the_client(client, desk):
    ref = _open(client, desk.h_rec)["ref"]

    def put(headers, **kw):
        return client.put(f"/jobs/{ref}", headers=headers, json=_body(**kw))

    assert put(desk.h_rec, client_id=desk.acme).json()["client_id"] == desk.acme  # none yet: anyone
    assert put(desk.h_rec, title="Renamed").json()["client_id"] == desk.acme       # left out: kept
    assert put(desk.h_rec, client_id=desk.acme).status_code == 200                 # unchanged: fine
    refused = put(desk.h_rec, title="Sneaky", client_id=desk.zeta)
    assert refused.status_code == 403
    now = client.get(f"/jobs/{ref}", headers=desk.h_rec).json()
    assert now["client_id"] == desk.acme and now["title"] != "Sneaky"              # nothing half saved
    assert put(desk.h_admin, client_id=desk.zeta).json()["client_id"] == desk.zeta
    assert put(desk.h_admin, client_id=None).json()["client_id"] is None
    assert client.put(f"/jobs/{ref}", headers=desk.h_other, json=_body()).status_code == 404
