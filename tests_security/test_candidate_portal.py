"""
Candidate portal: candidates sign in with a code emailed to the address they
applied with (any domain, Gmail included) and see only their own applications,
never scores. Their session is not a recruiter session, nor the other way round.
"""
import io
import uuid
from datetime import datetime, timedelta

import pikepdf
import pytest
from jose import jwt

from app.auth import create_access_token, hash_password
from app.config import settings
from app.database import SessionLocal
from app.models import Candidate, Job, Organization, User, UserRole
from app.models.candidate import CandidateStatus
from app.models.candidate_portal import CandidatePortalCode
from app.models.job import JobStatus
from app.refs import encode_ref
from app.routers import candidate_portal


@pytest.fixture
def mailbox(monkeypatch):
    """Sign-in codes 'emailed' by the portal, newest last."""
    sent = []

    def fake_send(email, name, code):
        sent.append({"email": email, "name": name, "code": code})
        return True

    monkeypatch.setattr(candidate_portal, "_send_code_email", fake_send)
    # One client address for every test: start each with fresh per-IP limits.
    candidate_portal.limiter.reset()
    return sent


def _tenant(label):
    db = SessionLocal()
    try:
        org = Organization(name=f"{label} Ltd", domain=f"{label.lower()}-{uuid.uuid4().hex[:6]}.test", is_active=True)
        db.add(org)
        db.flush()
        admin = User(name="HR", email=f"hr-{uuid.uuid4().hex[:8]}@{org.domain}",
                     password_hash=hash_password("correct-horse-battery"), role=UserRole.admin,
                     organization_id=org.id, is_active=True, is_email_verified=True)
        job = Job(title=f"{label} Analyst", department="Finance", location="Pune", job_type="Full-time",
                  status=JobStatus.open, organization_id=org.id)
        db.add_all([admin, job])
        db.commit()
        headers = {"Authorization": f"Bearer {create_access_token(admin.id, admin.role.value, org.id)}"}
        return org.id, job.id, headers
    finally:
        db.close()


def _apply(job_id, email, name="Asha Kumar", **fields):
    db = SessionLocal()
    try:
        c = Candidate(name=name, email=email, job_id=job_id, phone="+91 90000 00001", location="Delhi",
                      fit_score_reasoning='{"summary": "SECRET-FIT"}', score=88.5, **fields)
        db.add(c)
        db.commit()
        return c.id
    finally:
        db.close()


def _email():
    return f"asha.{uuid.uuid4().hex[:8]}@gmail.com"


def _sign_in(client, mailbox, email):
    assert client.post("/candidate-portal/request-code", json={"email": email}).status_code == 202
    code = mailbox[-1]["code"]
    r = client.post("/candidate-portal/verify", json={"email": email, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_a_gmail_candidate_signs_in_with_a_code_and_sees_only_their_applications(client, mailbox):
    _, job_a, _ = _tenant("Alpha")
    _, job_b, _ = _tenant("Beta")
    email = _email()
    link = "https://app.anytimehire.ai/interview/tok123?invite=secret456"
    mine_a = _apply(job_a, email, status=CandidateStatus.interview, interview_status="Scheduled",
                    interview_link=link, interview_date=datetime(2026, 12, 10, 5, 30))
    _apply(job_b, email.upper())  # same person, typed in capitals at another company
    _apply(job_a, _email(), name="Someone Else")

    r = client.post("/candidate-portal/request-code", json={"email": f"  {email.upper()} "})
    assert r.status_code == 202
    assert r.json()["message"] == candidate_portal.CODE_SENT
    assert mailbox[-1]["email"] == email and mailbox[-1]["name"] == "Asha Kumar"
    code = mailbox[-1]["code"]
    assert len(code) == 6 and code.isdigit()

    wrong = "000000" if code != "000000" else "111111"
    assert client.post("/candidate-portal/verify", json={"email": email, "code": wrong}).status_code == 400
    r = client.post("/candidate-portal/verify", json={"email": email, "code": f" {code[:3]} {code[3:]} "})
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.get("/candidate-portal/me", headers=headers)
    assert r.status_code == 200, r.text
    me = r.json()
    assert me["email"] == email and me["name"] == "Asha Kumar"
    apps = {a["company"]: a for a in me["applications"]}
    assert set(apps) == {"Alpha Ltd", "Beta Ltd"}, "only this person's applications, at both companies"
    alpha = apps["Alpha Ltd"]
    assert alpha["ref"] == encode_ref("candidate", mine_a)
    assert alpha["candidate_id"].startswith("CAND-")
    assert alpha["job_title"] == "Alpha Analyst" and alpha["status"] == "Interviewing"
    assert alpha["interview"]["label"] == "Scheduled" and alpha["interview"]["join_url"] == link
    assert alpha["interview"]["at"].startswith("2026-12-10T05:30")
    assert apps["Beta Ltd"]["interview"]["join_url"] is None
    assert "SECRET-FIT" not in r.text and "88.5" not in r.text and "score" not in r.text.lower()


def test_asking_for_a_code_never_says_whether_an_email_applied(client, mailbox):
    stranger = client.post("/candidate-portal/request-code", json={"email": _email()})
    assert stranger.status_code == 202 and stranger.json()["message"] == candidate_portal.CODE_SENT
    # A bulk-upload placeholder address: refused as an email already, never mailed.
    placeholder = client.post("/candidate-portal/request-code", json={"email": "pending_42@resume.local"})
    assert placeholder.status_code in (202, 422)
    assert mailbox == [], "nothing is emailed to an address with no applications"
    assert client.post("/candidate-portal/verify", json={"email": _email(), "code": "123456"}).status_code == 400, \
        "no code was issued, so none can be right"


def test_a_code_works_once_is_replaced_by_a_newer_one_and_dies_after_wrong_tries(client, mailbox):
    _, job, _ = _tenant("Gamma")
    email = _email()
    _apply(job, email)

    client.post("/candidate-portal/request-code", json={"email": email})
    first = mailbox[-1]["code"]
    client.post("/candidate-portal/request-code", json={"email": email})
    second = mailbox[-1]["code"]
    if first != second:
        assert client.post("/candidate-portal/verify", json={"email": email, "code": first}).status_code == 400
    assert client.post("/candidate-portal/verify", json={"email": email, "code": second}).status_code == 200
    assert client.post("/candidate-portal/verify", json={"email": email, "code": second}).status_code == 400, \
        "a code works once"

    client.post("/candidate-portal/request-code", json={"email": email})
    good = mailbox[-1]["code"]
    bad = "000000" if good != "000000" else "111111"
    for _ in range(candidate_portal.CODE_MAX_ATTEMPTS):
        assert client.post("/candidate-portal/verify", json={"email": email, "code": bad}).status_code == 400
    assert client.post("/candidate-portal/verify", json={"email": email, "code": good}).status_code == 400, \
        "after 5 wrong tries the code is dead"

    client.post("/candidate-portal/request-code", json={"email": email})
    late = mailbox[-1]["code"]
    db = SessionLocal()
    try:
        row = db.query(CandidatePortalCode).filter_by(email=email, consumed_at=None).one()
        row.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.commit()
    finally:
        db.close()
    assert client.post("/candidate-portal/verify", json={"email": email, "code": late}).status_code == 400, \
        "an expired code is refused"


def test_too_many_codes_for_one_email_are_refused(client, mailbox):
    email = _email()  # no applications: the limit applies all the same
    for _ in range(5):
        assert client.post("/candidate-portal/request-code", json={"email": email}).status_code == 202
    r = client.post("/candidate-portal/request-code", json={"email": email})
    assert r.status_code == 429 and "Too many codes" in r.json()["detail"]


def test_candidate_and_recruiter_sessions_are_not_interchangeable(client, mailbox):
    _, job, admin = _tenant("Delta")
    email = _email()
    _apply(job, email)
    candidate = _sign_in(client, mailbox, email)

    assert client.get("/candidates/", headers=candidate).status_code == 401, "no recruiter API with a candidate token"
    assert client.get("/auth/me", headers=candidate).status_code == 401
    assert client.get("/candidate-portal/me", headers=admin).status_code == 401, "a recruiter token is not a candidate one"
    assert client.get("/candidate-portal/me").status_code == 401
    assert client.get("/candidate-portal/me", headers={"Authorization": "Bearer nonsense"}).status_code == 401
    forged = jwt.encode({"sub": email, "typ": candidate_portal.TOKEN_TYPE,
                         "exp": datetime.utcnow() + timedelta(hours=1)}, settings.SECRET_KEY, algorithm="HS256")
    assert client.get("/candidate-portal/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401, \
        "signed with the recruiter key: refused"


def test_candidate_updates_phone_and_location_on_all_their_applications(client, mailbox):
    _, job_a, admin_a = _tenant("Echo")
    _, job_b, _ = _tenant("Foxtrot")
    email = _email()
    first, second = _apply(job_a, email), _apply(job_b, email)
    other = _apply(job_a, _email(), name="Not Me")
    headers = _sign_in(client, mailbox, email)

    for body in ({"phone": "abc"}, {"phone": "12"}, {"phone": "+91 98765 43210 1234 5678"}, {"location": " "},
                 {"location": "x"}, {}):
        r = client.patch("/candidate-portal/me", json=body, headers=headers)
        assert r.status_code == 422, (body, r.text)

    r = client.patch("/candidate-portal/me", json={"phone": " +91  98765 43210 ", "location": "Pune, Maharashtra"},
                     headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["phone"] == "+91 98765 43210" and r.json()["location"] == "Pune, Maharashtra"
    db = SessionLocal()
    try:
        for cid in (first, second):
            c = db.get(Candidate, cid)
            assert (c.phone, c.location) == ("+91 98765 43210", "Pune, Maharashtra")
        assert db.get(Candidate, other).phone == "+91 90000 00001", "someone else's row is untouched"
    finally:
        db.close()
    seen = client.get(f"/candidates/{encode_ref('candidate', first)}", headers=admin_a)
    assert seen.status_code == 200 and seen.json()["phone"] == "+91 98765 43210", "the recruiter sees it"


def _pdf_bytes():
    pdf = pikepdf.new()
    pdf.add_blank_page()
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def test_candidate_replaces_the_resume_of_their_own_open_application_only(client, mailbox, monkeypatch):
    from app.routers import candidates as candidates_router

    async def fake_reparse(candidate_id, file_path):
        # As the real parser does: the new file, and whatever it read from it.
        db = SessionLocal()
        try:
            c = db.get(Candidate, candidate_id)
            c.resume_path = file_path
            c.name, c.phone, c.location = "PARSED NAME", "000", "Somewhere"
            db.commit()
        finally:
            db.close()

    monkeypatch.setattr(candidates_router, "_reparse_for_existing_candidate", fake_reparse)
    _, job, _ = _tenant("Golf")
    _, other_job, _ = _tenant("Golf Two")
    email = _email()
    mine = _apply(job, email)
    closed = _apply(other_job, email, status=CandidateStatus.rejected)
    theirs = _apply(job, _email(), name="Not Me")
    headers = _sign_in(client, mailbox, email)
    pdf = _pdf_bytes()

    def upload(cid, data=pdf, kind="application/pdf", name="cv.pdf"):
        return client.post(f"/candidate-portal/applications/{encode_ref('candidate', cid)}/resume",
                           files={"file": (name, data, kind)}, headers=headers)

    r = upload(mine)
    assert r.status_code == 200, r.text
    assert r.json()["resume_on_file"] is True
    db = SessionLocal()
    try:
        c = db.get(Candidate, mine)
        assert c.resume_path and c.resume_path.endswith(".pdf")
        assert (c.name, c.phone, c.location) == ("Asha Kumar", "+91 90000 00001", "Delhi"), \
            "what the candidate told us is kept over what the parser read"
    finally:
        db.close()

    assert upload(theirs).status_code == 404, "not someone else's application"
    assert client.post("/candidate-portal/applications/not-a-ref/resume", files={"file": ("cv.pdf", pdf)},
                       headers=headers).status_code == 404
    assert upload(closed).status_code == 409, "a closed application takes no new resume"
    assert upload(mine, data=b"hello", kind="text/plain", name="cv.txt").status_code == 400
    assert upload(mine, data=b"MZ not a pdf at all").status_code == 400, "content is checked, not the label"
    assert client.post(f"/candidate-portal/applications/{encode_ref('candidate', mine)}/resume",
                       files={"file": ("cv.pdf", pdf, "application/pdf")}).status_code == 401


def test_a_resume_whose_text_cannot_be_read_is_still_attached(client, mailbox):
    """A scanned / image-only PDF used to be dropped: the real re-parse rolled
    back, the old resume stayed, and the upload still said it was sent."""
    _, job, admin = _tenant("Hotel")
    email = _email()
    mine = _apply(job, email)
    headers = _sign_in(client, mailbox, email)

    r = client.post(f"/candidate-portal/applications/{encode_ref('candidate', mine)}/resume",
                    files={"file": ("scan.pdf", _pdf_bytes(), "application/pdf")}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["resume_on_file"] is True
    db = SessionLocal()
    try:
        c = db.get(Candidate, mine)
        assert c.resume_path and c.resume_path.endswith("scan.pdf"), c.resume_path
        assert c.parsing_status == "failed", "the recruiter can see it could not be read"
        assert (c.name, c.phone) == ("Asha Kumar", "+91 90000 00001")
    finally:
        db.close()

    # The recruiter's own "replace resume" goes through the same helper.
    again = client.post(f"/candidates/{encode_ref('candidate', mine)}/replace-resume",
                        files={"file": ("scan2.pdf", _pdf_bytes(), "application/pdf")}, headers=admin)
    assert again.status_code == 200, again.text
    assert again.json()["resume_path"].endswith("scan2.pdf")


def test_recruiter_sign_up_with_gmail_points_candidates_to_candidate_sign_in(client):
    _tenant("Hotel")  # not the first user, so sign-up is a normal one
    r = client.post("/auth/signup", json={"name": "Ashish", "email": _email(), "password": "a-long-password-1"})
    assert r.status_code == 403
    assert "candidate sign-in" in r.json()["detail"]
