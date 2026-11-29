"""
Candidate ID (CAND-00042): one number per candidate row, counted per tenant,
never issued twice — not after a delete, not to the same person applying for
another job, not under concurrent inserts.
"""
import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Candidate, Job, Organization, User, UserRole
from app.models.candidate import format_candidate_code, number_unnumbered, parse_candidate_code
from app.models.job import JobStatus
from app.refs import encode_ref


def _tenant(label):
    """An organization with an admin and two jobs."""
    db = SessionLocal()
    try:
        org = Organization(name=f"Codes {label}", domain=f"{label}-{uuid.uuid4().hex[:6]}.test", is_active=True)
        db.add(org)
        db.flush()
        admin = User(name="HR", email=f"hr-{uuid.uuid4().hex[:8]}@{org.domain}",
                     password_hash=hash_password("correct-horse-battery"), role=UserRole.admin,
                     organization_id=org.id, is_active=True, is_email_verified=True)
        jobs = [Job(title=f"{label} job {n}", department="Eng", location="Pune", job_type="Full-time",
                    status=JobStatus.open, organization_id=org.id) for n in (1, 2)]
        db.add_all([admin, *jobs])
        db.commit()
        headers = {"Authorization": f"Bearer {create_access_token(admin.id, admin.role.value, org.id)}"}
        return org.id, headers, [j.id for j in jobs]
    finally:
        db.close()


def _root():
    db = SessionLocal()
    try:
        root = User(name="Root", email=f"root-{uuid.uuid4().hex[:8]}@platform.test",
                    password_hash=hash_password("correct-horse-battery"), role=UserRole.super_admin,
                    organization_id=None, is_active=True, is_email_verified=True)
        db.add(root)
        db.commit()
        return {"Authorization": f"Bearer {create_access_token(root.id, root.role.value, None)}"}
    finally:
        db.close()


def _add(client, headers, job_id, name=None, email=None):
    name = name or f"Person {uuid.uuid4().hex[:6]}"
    email = email or f"{uuid.uuid4().hex[:10]}@mailbox.co"
    r = client.post("/candidates/", json={"name": name, "email": email, "job_id": encode_ref("job", job_id)},
                    headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_code_format_and_parse():
    assert format_candidate_code(1) == "CAND-00001"
    assert format_candidate_code(123456) == "CAND-123456"  # widens, never wraps
    assert format_candidate_code(None) is None
    for raw in ("CAND-00042", "cand-42", " CAND-42 ", "00042", "42"):
        assert parse_candidate_code(raw) == 42, raw
    for raw in ("", None, "CAND-", "CAND-4a", "priya", "-1", "CAND-1234567890"):
        assert parse_candidate_code(raw) is None, raw


def test_each_tenant_counts_from_one_and_codes_come_back_from_the_api(client):
    _, a_headers, (a_job, _) = _tenant("acme")
    _, b_headers, (b_job, _) = _tenant("beta")

    a = [_add(client, a_headers, a_job) for _ in range(3)]
    b = [_add(client, b_headers, b_job) for _ in range(2)]
    assert [c["candidate_code"] for c in a] == ["CAND-00001", "CAND-00002", "CAND-00003"]
    assert [c["candidate_code"] for c in b] == ["CAND-00001", "CAND-00002"]
    assert "candidate_seq" not in a[0]  # only the code is sent

    listed = client.get("/candidates/", params={"job_id": encode_ref("job", a_job)}, headers=a_headers).json()
    assert sorted(c["candidate_code"] for c in listed) == ["CAND-00001", "CAND-00002", "CAND-00003"]
    one = client.get(f"/candidates/{a[1]['ref']}", headers=a_headers).json()
    assert one["candidate_code"] == "CAND-00002"
    report = client.get(f"/candidates/{a[1]['ref']}/evaluation", headers=a_headers)
    assert report.status_code == 200, report.text
    assert report.json()["candidate"]["candidate_code"] == "CAND-00002"


def test_a_deleted_candidates_number_is_never_issued_again(client):
    _, headers, (job, _) = _tenant("gone")
    first, second, third = (_add(client, headers, job) for _ in range(3))
    # Delete the newest one: a max()+1 scheme would hand out 3 again.
    assert client.delete(f"/candidates/{third['ref']}", headers=headers).status_code == 204
    assert client.delete(f"/candidates/{first['ref']}", headers=headers).status_code == 204
    assert _add(client, headers, job)["candidate_code"] == "CAND-00004"
    assert _add(client, headers, job)["candidate_code"] == "CAND-00005"


def test_the_same_person_on_two_jobs_gets_two_ids(client):
    _, headers, (job1, job2) = _tenant("twice")
    email = f"{uuid.uuid4().hex[:8]}@mailbox.co"
    one = _add(client, headers, job1, name="Asha", email=email)
    two = _add(client, headers, job2, name="Asha", email=email)
    assert one["candidate_code"] != two["candidate_code"]
    # Re-adding the same email to the same job updates that row: same ID.
    again = _add(client, headers, job1, name="Asha Rao", email=email)
    assert again["id"] == one["id"] and again["candidate_code"] == one["candidate_code"]


def test_moving_jobs_keeps_the_id_inside_a_tenant_and_reissues_it_across_tenants(client):
    _, a_headers, (a_job1, a_job2) = _tenant("mover")
    b_org, b_headers, (b_job, _) = _tenant("dest")
    root = _root()
    _add(client, b_headers, b_job)  # B already used 1
    moving = _add(client, a_headers, a_job1)
    _add(client, a_headers, a_job1)
    assert moving["candidate_code"] == "CAND-00001"

    r = client.put(f"/candidates/{moving['ref']}", json={"job_id": encode_ref("job", a_job2)}, headers=a_headers)
    assert r.status_code == 200, r.text
    assert r.json()["candidate_code"] == "CAND-00001"

    # Only a global super admin can move a candidate into another tenant.
    r = client.put(f"/candidates/{moving['ref']}", json={"job_id": encode_ref("job", b_job)}, headers=root)
    assert r.status_code == 200, r.text
    assert r.json()["candidate_code"] == "CAND-00002"  # B's next number, not A's 1
    db = SessionLocal()
    try:
        row = db.get(Candidate, moving["id"])
        assert (row.candidate_seq, row.candidate_seq_org_id) == (2, b_org)
    finally:
        db.close()
    # A's 1 is not issued again either.
    assert _add(client, a_headers, a_job1)["candidate_code"] == "CAND-00003"


def test_a_candidate_without_a_tenant_is_renumbered_when_it_joins_one(client):
    org_id, headers, (job, _) = _tenant("joiner")
    db = SessionLocal()
    try:
        loose = Candidate(name="No job yet", email=f"{uuid.uuid4().hex[:8]}@mailbox.co")
        db.add(loose)
        db.commit()
        assert loose.candidate_seq is not None and loose.candidate_seq_org_id is None
        loose.job_id = job
        db.commit()
        assert (loose.candidate_seq, loose.candidate_seq_org_id) == (1, org_id)
    finally:
        db.close()


def test_hiring_into_another_job_gives_the_new_row_its_own_id(client):
    _, headers, (job1, job2) = _tenant("hire")
    person = _add(client, headers, job1)
    r = client.post(f"/candidates/{person['ref']}/hire", json={"job_id": encode_ref("job", job2)}, headers=headers)
    assert r.status_code == 200, r.text
    listed = client.get("/candidates/", params={"job_id": encode_ref("job", job2)}, headers=headers).json()
    assert [c["candidate_code"] for c in listed] == ["CAND-00002"]


def test_a_batch_added_in_one_flush_is_numbered_in_order(client):
    _, _, (job, _) = _tenant("batch")
    db = SessionLocal()
    try:
        rows = [Candidate(name=f"B{n}", email=f"b{n}-{uuid.uuid4().hex[:6]}@mailbox.co", job_id=job)
                for n in range(6)]
        db.add_all(rows)
        db.commit()
        assert [r.candidate_seq for r in rows] == [1, 2, 3, 4, 5, 6]
    finally:
        db.close()


def test_concurrent_inserts_in_one_tenant_never_share_a_number(client):
    _, _, (job, _) = _tenant("race")
    barrier = threading.Barrier(12)
    errors = []

    def insert():
        db = SessionLocal()
        try:
            barrier.wait()
            db.add(Candidate(name="Racer", email=f"{uuid.uuid4().hex}@mailbox.co", job_id=job))
            db.commit()
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            db.close()

    threads = [threading.Thread(target=insert) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    db = SessionLocal()
    try:
        numbers = sorted(n for (n,) in db.query(Candidate.candidate_seq).filter(Candidate.job_id == job))
        assert numbers == list(range(1, 13))
    finally:
        db.close()


def test_the_database_refuses_a_repeated_number_in_a_tenant(client):
    org_id, _, (job, _) = _tenant("unique")
    db = SessionLocal()
    try:
        first = Candidate(name="One", email=f"{uuid.uuid4().hex[:8]}@mailbox.co", job_id=job)
        db.add(first)
        db.commit()
        with pytest.raises(IntegrityError):
            db.execute(
                text("INSERT INTO candidates (name, email, status, candidate_seq, candidate_seq_org_id) "
                     "VALUES ('Copy', :e, 'applied', :n, :o)"),
                {"e": f"{uuid.uuid4().hex[:8]}@mailbox.co", "n": first.candidate_seq, "o": org_id},
            )
        db.rollback()
    finally:
        db.close()


def test_a_lost_counter_row_still_never_repeats_a_number(client):
    org_id, headers, (job, _) = _tenant("reset")
    for _ in range(3):
        _add(client, headers, job)
    db = SessionLocal()
    try:
        db.execute(text("DELETE FROM candidate_code_counters WHERE scope_id = :o"), {"o": org_id})
        db.commit()
    finally:
        db.close()
    assert _add(client, headers, job)["candidate_code"] == "CAND-00004"


def test_rows_saved_without_a_number_are_numbered_on_read(client):
    _, headers, (job, _) = _tenant("heal")
    first, second = _add(client, headers, job), _add(client, headers, job)
    db = SessionLocal()
    try:
        # As if written by an instance still running the old code mid-deploy.
        db.execute(text("UPDATE candidates SET candidate_seq = NULL, candidate_seq_org_id = NULL WHERE id = :i"),
                   {"i": first["id"]})
        db.commit()
    finally:
        db.close()
    listed = client.get("/candidates/", params={"job_id": encode_ref("job", job)}, headers=headers).json()
    codes = {c["id"]: c["candidate_code"] for c in listed}
    assert codes == {first["id"]: "CAND-00003", second["id"]: "CAND-00002"}  # 1 is not reused

    db = SessionLocal()
    try:
        row = db.get(Candidate, first["id"])
        number_unnumbered(db, [row])  # already numbered: nothing changes
        assert row.candidate_seq == 3
    finally:
        db.close()
