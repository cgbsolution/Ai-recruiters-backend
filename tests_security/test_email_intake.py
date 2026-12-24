"""
Email intake end to end with a fake Gmail and a fake AI: connect, read,
review, approve, plus who may do what and what is (not) kept.
"""
import asyncio
import base64
import io
import secrets
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from app.auth import create_access_token, hash_password
from app.config import settings
from app.database import SessionLocal
from app.models import Job, Organization, User, UserRole
from app.models.intake import IntakeMessage, IntakeRequirement, Mailbox
from app.models.ops import Client, JobOps
from app.models.talent import TalentJobSettings, TalentSettings
from app.ops import gmail, intake, mail_text
from app.refs import decode_ref
from app.services import token_crypto
from app.talent import llm
from app.talent.claude import ClaudeResult

APP = "http://localhost:3000"


def b64(text):
    return base64.urlsafe_b64encode(text if isinstance(text, bytes) else text.encode()).decode().rstrip("=")


def mail(mid, sender, subject, text, thread=None, dmarc="pass", files=()):
    parts = [{"mimeType": "text/plain", "body": {"data": b64(text)}}]
    for name, data in files:
        parts.append({"mimeType": "application/octet-stream", "filename": name,
                      "body": {"size": len(data), "attachmentId": f"{mid}:{name}"}})
    return {"id": mid, "threadId": thread or mid, "internalDate": str(int(datetime.now().timestamp() * 1000)),
            "files": {f"{mid}:{n}": d for n, d in files},
            "payload": {"mimeType": "multipart/mixed", "parts": parts, "headers": [
                {"name": "From", "value": sender}, {"name": "Subject", "value": subject},
                {"name": "Authentication-Results", "value": f"mx.google.com; dmarc={dmarc} header.from=x"}]}}


def position(title="", **kw):
    return {"title": title, "department": "", "location": "", "job_type": "", "openings": None, "experience_min": None,
            "experience_max": None, "skills": [], "nice_to_have": [], "responsibilities": [], "budget": "",
            "deadline": "", "notes": "", **kw}


@pytest.fixture()
def world_i(client, monkeypatch):
    tag = secrets.token_hex(3)
    w = type("W", (), {})()
    w.tag, w.inbox, w.answers, w.asked, w.revoked, w.fail = tag, [], {}, [], [], None
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "sec")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", token_crypto.new_key())
    monkeypatch.setattr(gmail, "exchange_code", lambda code: {"access_token": "at", "refresh_token": "rt-secret"})
    monkeypatch.setattr(gmail, "address", lambda t: f"req@{tag}.test")
    monkeypatch.setattr(gmail, "revoke", w.revoked.append)

    def access(refresh):
        assert refresh == "rt-secret"
        if w.fail:
            raise w.fail
        return "at"

    def fetch(token, mid):
        for m in w.inbox:
            if m["id"] == mid:
                return m
        raise gmail.MessageGone("gone")

    monkeypatch.setattr(gmail, "access_token", access)
    monkeypatch.setattr(gmail, "list_since", lambda t, e: [{"id": m["id"], "threadId": m["threadId"]} for m in w.inbox])
    monkeypatch.setattr(gmail, "message", fetch)
    monkeypatch.setattr(gmail, "attachment", lambda t, mid, aid: fetch(t, mid)["files"][aid])

    async def structured(**kw):
        w.asked.append(kw["user"])
        for subject, answer in w.answers.items():
            if subject in kw["user"]:
                if isinstance(answer, Exception):
                    raise answer
                return ClaudeResult(data={"is_requirement": bool(answer), "positions": answer}, model="m",
                                    prompt_version="p")
        return ClaudeResult(data={"is_requirement": False, "positions": []}, model="m", prompt_version="p")

    monkeypatch.setattr(llm, "structured", structured)
    with SessionLocal() as db:
        for k in ("a", "b"):
            o = Organization(name=f"In {k} {tag}", domain=f"in{k}{tag}.test", is_active=True)
            db.add(o)
            db.flush()
            setattr(w, f"org_{k}", o.id)
            for role, kw in (("admin", {}), ("lead", {"can_allocate": True}), ("rec", {})):
                u = User(name=role, email=f"{role}@{o.domain}", organization_id=o.id, is_active=True,
                         role=UserRole.admin if role == "admin" else UserRole.recruiter, is_email_verified=True,
                         password_hash=hash_password("correct-horse-battery"), **kw)
                db.add(u)
                db.flush()
                setattr(w, f"h_{role}_{k}", {"Authorization": f"Bearer {create_access_token(u.id, u.role.value, o.id)}",
                                             "Origin": APP})
        c = Client(organization_id=w.org_a, name="Acme", email_domains=["acme.test"], first_profiles_sla_hours=24)
        db.add(c)
        # An organization that defaults to autopilot must not extend it to mail.
        db.add(TalentSettings(organization_id=w.org_a, default_autonomy="autopilot", flags={}))
        db.commit()
        w.acme = c.id

    def connect(headers=w.h_admin_a, days=0):
        url = client.post("/ops/intake/connect", headers=headers, json={"days_back": days}).json()["url"]
        w.state = parse_qs(urlparse(url).query)["state"][0]
        w.url = url
        resp = client.post("/ops/intake/connect/finish", headers=headers, json={"code": "c", "state": w.state})
        assert resp.status_code == 200, resp.text
        return resp.json()["id"]

    w.connect = connect
    w.sync = lambda box: asyncio.run(intake.sync_mailbox(box))
    w.list = lambda status="review": client.get("/ops/intake/requirements", headers=w.h_lead_a,
                                                params={"status": status}).json()
    return w


FORM = {"title": "Java Lead", "location": "Pune", "skills": ["Java"], "experience_min": 5, "experience_max": 8,
        "openings": 2, "responsibilities": ["Lead the team"], "deadline": "2027-01-31"}


def test_from_connect_to_a_linked_job(client, world_i):
    w = world_i
    w.answers["Two roles"] = [position("Java Lead", location="Pune", openings=2, experience_min=5, skills=["Java", "java"]),
                              position("QA Engineer", skills=["Selenium"])]
    w.inbox = [mail("m1", "Ria <ria@hr.acme.test>", "Two roles", "We need a Java lead and a QA")]
    box = w.connect()
    assert "gmail.readonly" in w.url and "gmail.send" not in w.url
    listed = w.list()  # finish starts the first read by itself
    assert listed["total"] == 2
    java = next(i for i in listed["items"] if i["extracted"]["title"] == "Java Lead")
    assert (java["client_id"], java["client_source"], java["sender_verified"]) == (w.acme, "sender", True)
    assert java["extracted"]["skills"] == ["Java"]
    assert {"job_type", "responsibilities"} <= set(java["missing"]) and "experience" not in java["missing"]
    with SessionLocal() as db:
        assert db.query(Job).filter(Job.organization_id == w.org_a).count() == 0, "nothing opens by itself"
        assert "rt-secret" not in db.get(Mailbox, box).refresh_token_enc

    w.sync(box)
    assert w.list()["total"] == 2 and len(w.asked) == 1, "each email is read once"

    detail = client.get(f"/ops/intake/requirements/{java['id']}", headers=w.h_lead_a).json()
    assert "Java lead and a QA" in detail["message"]["body_text"]
    path = f"/ops/intake/requirements/{java['id']}/approve"
    ok = client.post(path, headers=w.h_lead_a, json={**FORM, "client_id": w.acme})
    assert ok.status_code == 201, ok.text
    job_id = decode_ref("job", ok.json()["job_ref"])
    with SessionLocal() as db:
        job, desk, r = db.get(Job, job_id), db.get(JobOps, job_id), db.get(IntakeRequirement, java["id"])
        assert (job.title, job.openings, job.organization_id, job.status.value) == ("Java Lead", 2, w.org_a, "Open")
        assert (desk.client_id, desk.requirement_id, desk.target_close_date.isoformat()) == (w.acme, r.id, "2027-01-31")
        assert desk.first_profiles_due_at - desk.received_at == timedelta(hours=24)
        assert (r.status, r.job_id) == ("approved", job_id)
        assert db.get(TalentJobSettings, job_id).autonomy_mode == "copilot"
    again = client.post(path, headers=w.h_admin_a, json={**FORM})
    assert again.status_code == 409
    assert w.list("approved")["items"][0]["job_ref"] == ok.json()["job_ref"]


def test_two_people_deciding_at_once_open_one_job(client, world_i):
    w = world_i
    w.answers["Race"] = [position("Racer", skills=["Go"])]
    w.inbox = [mail("m1", "a@acme.test", "Race", "x")]
    w.connect()
    rid = w.list()["items"][0]["id"]
    real = intake._requirement

    def slow(db, caller, requirement_id):  # both read it as "review" before either decides
        out = real(db, caller, requirement_id)
        with SessionLocal() as other:
            other.query(IntakeRequirement).filter(IntakeRequirement.id == rid).update({"status": "rejected"})
            other.commit()
        return out

    intake._requirement = slow
    try:
        assert client.post(f"/ops/intake/requirements/{rid}/approve", headers=w.h_lead_a, json=FORM).status_code == 409
    finally:
        intake._requirement = real
    with SessionLocal() as db:
        assert db.query(Job).filter(Job.organization_id == w.org_a).count() == 0
        assert (db.get(Organization, w.org_a).total_jobs_used or 0) == 0


def test_other_mail_is_forgotten_and_replies_wait_for_a_person(client, world_i):
    w = world_i
    w.answers["Need devs"] = [position("Dev", skills=["C"])]
    w.inbox = [mail("n1", "shop@news.test", "Big sale", "private stuff"),
               mail("m1", "a@acme.test", "Need devs", "dev please", thread="t")]
    box = w.connect()
    with SessionLocal() as db:
        n = db.query(IntakeMessage).filter(IntakeMessage.mailbox_id == box, IntakeMessage.gmail_id == "n1").one()
        assert n.outcome == "not_requirement"
        assert (n.subject, n.from_address, n.body_text, n.received_at) == (None, None, None, None)
    w.inbox.append(mail("m2", "a@acme.test", "Re: Need devs", "also one tester", thread="t"))
    w.sync(box)
    out = w.list()
    assert out["total"] == 1 and [a["kind"] for a in out["attention"]] == ["reply"]
    reply = out["attention"][0]["id"]
    assert client.get(f"/ops/intake/requirements/{out['items'][0]['id']}",
                      headers=w.h_lead_a).json()["replies"][0]["body_text"] == "also one tester"
    w.answers = {"Re: Need devs": [position("Tester", skills=["QA"])]}
    assert client.post(f"/ops/intake/messages/{reply}", headers=w.h_lead_a, json={"read_again": True}).status_code == 204
    out = w.list()
    assert out["total"] == 2 and out["attention"] == []


def test_forwarded_unknown_and_spoofed_senders(client, world_i):
    w = world_i
    fwd = "FYI\n\n---------- Forwarded message ---------\nFrom: Ria <ria@acme.test>\nSubject: Role\n\nneed one"
    w.inbox = [mail("f", f"me@ina{w.tag}.test", "Fwd: Role", fwd), mail("u", "x@gmail.com", "Unknown", "need one"),
               mail("s", "ceo@acme.test", "Spoof", "need one", dmarc="fail"),
               mail("e", "ceo@acme.test.evil.test", "Lookalike", "need one")]
    w.answers = {k: [position(k, skills=["X"])] for k in ("Fwd: Role", "Unknown", "Spoof", "Lookalike")}
    w.connect()
    by = {i["subject"]: i for i in w.list()["items"]}
    assert (by["Fwd: Role"]["client_id"], by["Fwd: Role"]["client_source"]) == (w.acme, "forwarded")
    assert by["Unknown"]["client_id"] is None and by["Lookalike"]["client_id"] is None
    assert by["Spoof"]["sender_verified"] is False


def test_attached_jd_is_read_and_a_bad_file_does_not_hide_the_mail(client, world_i):
    from docx import Document

    w = world_i
    doc, buf = Document(), io.BytesIO()
    doc.add_paragraph("Wanted: Kubernetes platform engineer")
    doc.save(buf)
    w.answers["JD attached"] = [position("Platform Engineer", skills=["Kubernetes"])]
    w.inbox = [mail("m1", "a@acme.test", "JD attached", "see file",
                    files=[("jd.docx", buf.getvalue()), ("broken.pdf", b"not a pdf"), ("logo.png", b"x")])]
    w.connect()
    assert "Kubernetes platform engineer" in w.asked[0] and "logo.png" not in w.asked[0]
    d = client.get(f"/ops/intake/requirements/{w.list()['items'][0]['id']}", headers=w.h_lead_a).json()
    notes = {a["name"]: a["note"] for a in d["message"]["attachments"]}
    assert notes["jd.docx"] is None and "Could not be read" in notes["broken.pdf"]


def test_ai_down_waits_and_unreadable_mail_is_shown(client, world_i):
    from app.talent.ollama_chat import OllamaTransient

    w = world_i
    w.answers["Later"] = OllamaTransient("down")
    w.inbox = [mail("m1", "a@acme.test", "Later", "x")]
    box = w.connect()
    seen = client.get("/ops/intake", headers=w.h_lead_a).json()["mailboxes"][0]
    assert "not answering" in seen["last_error"] and seen["syncing"] is False
    w.answers["Later"] = ValueError("garbage")
    for _ in range(intake.MAX_ATTEMPTS):
        w.sync(box)
    assert [a["kind"] for a in w.list()["attention"]] == ["failed"]


def test_withdrawn_access_asks_to_reconnect_and_disconnect_forgets_the_token(client, world_i):
    w = world_i
    box = w.connect()
    w.fail = gmail.AccessEnded("Connect it again.")
    w.sync(box)
    assert client.get("/ops/intake", headers=w.h_admin_a).json()["mailboxes"][0]["status"] == "reconnect"
    w.fail = None
    assert w.connect() == box
    assert client.delete(f"/ops/intake/mailboxes/{box}", headers=w.h_admin_b).status_code == 404
    assert client.delete(f"/ops/intake/mailboxes/{box}", headers=w.h_admin_a).status_code == 204
    assert w.revoked == ["rt-secret"]
    with SessionLocal() as db:
        assert db.get(Mailbox, box).refresh_token_enc is None
    assert w.sync(box)["status"] == "skipped"


def test_one_sync_at_a_time_and_the_switch_pauses_it(client, world_i):
    w = world_i
    box = w.connect()
    with SessionLocal() as db:
        db.get(Mailbox, box).sync_started_at = datetime.utcnow()
        db.commit()
    assert w.sync(box)["status"] == "skipped"
    with SessionLocal() as db:
        db.get(Mailbox, box).sync_started_at = datetime.utcnow() - timedelta(hours=1)  # crashed
        db.commit()
        assert box in intake.due_mailboxes(db)
    assert w.sync(box)["status"] == "ok"
    client.put("/ops/settings", headers=w.h_admin_a, json={"flags": {"intake": False}})
    assert w.sync(box)["status"] == "skipped"
    assert client.post("/ops/intake/check", headers=w.h_lead_a).status_code == 409


def test_who_may_do_what(client, world_i):
    w = world_i
    w.answers["Role"] = [position("Role", skills=["X"])]
    w.inbox = [mail("m1", "a@acme.test", "Role", "x")]
    w.connect()
    rid = w.list()["items"][0]["id"]
    for path in ("", "/requirements", f"/requirements/{rid}"):
        assert client.get(f"/ops/intake{path}", headers=w.h_rec_a).status_code == 403
    assert client.post("/ops/intake/connect", headers=w.h_lead_a, json={}).status_code == 403
    assert client.get(f"/ops/intake/requirements/{rid}", headers=w.h_admin_b).status_code == 404
    assert client.post(f"/ops/intake/requirements/{rid}/approve", headers=w.h_admin_b, json=FORM).status_code == 404
    assert client.post(f"/ops/intake/requirements/{rid}/reject", headers=w.h_admin_b, json={}).status_code == 404
    # Another organization's admin can't complete a consent that wasn't theirs.
    stolen = client.post("/ops/intake/connect/finish", headers=w.h_admin_b, json={"code": "c", "state": w.state})
    assert stolen.status_code == 400
    wrong = client.post("/ops/intake/connect", headers={**w.h_admin_a, "Origin": "https://elsewhere.test"}, json={})
    assert wrong.status_code == 501 and "FRONTEND_BASE_URL" in wrong.json()["detail"]["message"]
    assert client.post(f"/ops/intake/requirements/{rid}/reject", headers=w.h_lead_a,
                       json={"reason": "On hold"}).status_code == 204
    assert w.list("rejected")["items"][0]["reject_reason"] == "On hold"


def test_consent_window_answers_only_our_frontend_and_stores_nothing(client, world_i):
    w = world_i
    w.connect()
    page = client.get("/auth/google/callback", params={"code": "</script><b>", "state": w.state})
    assert page.status_code == 200 and f'"{APP}"' in page.text and "</script><b>" not in page.text
    assert client.get("/auth/google/callback", params={"code": "c", "state": "junk"}).status_code == 400


def test_answers_are_held_to_the_form():
    p = intake.clean_position(position("T", openings=9999, experience_min=9, experience_max=3, job_type="Gig",
                                       deadline="soon", skills=["A", "a", "", 5]))
    assert (p["openings"], p["experience_min"], p["experience_max"], p["job_type"], p["deadline"]) == (None, 3, 9, "", "")
    assert p["skills"] == ["A", "5"]


def test_html_mail_becomes_readable_text():
    raw = {"internalDate": "0", "payload": {"mimeType": "text/html", "headers": [], "body": {
        "data": b64("<style>x{}</style><p>Need&nbsp;two</p><ul><li>Java</li><li>SQL</li></ul>")}}}
    assert mail_text.read(raw).text.replace("\n\n", "\n") == "Need two\n- Java\n- SQL"
