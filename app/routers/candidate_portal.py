"""
Candidate portal: a candidate's own dashboard.

Recruiters sign up and sign in under their company's email domain (app.routers
.auth). Candidates have no account: they type the email they applied with,
get a one-time 6-digit code at that address, and type it back. Owning the inbox
is the credential, so a Gmail address works and there is no password to lose.

Signed in, a candidate sees every application made under that email (across
the organizations hiring here, since each is theirs): the job, the company,
their Candidate ID, where it stands, and their interview with its join link.
They can update their phone and location, and upload a newer resume.

Never shown: AI or fit scores, interview scores, recruiter notes or the
recruiter's pipeline stage names. A rejected application reads "Closed".

The session token is signed with a key derived from SECRET_KEY for this purpose
only, so it is never accepted as a recruiter token (get_current_user) and a
recruiter token is never accepted here.
"""
import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials
from jose import JWTError, jwt
from pydantic import BaseModel, EmailStr, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import ALGORITHM, security
from app.config import settings
from app.database import get_db
from app.models.candidate import Candidate, CandidateStatus, format_candidate_code, number_unnumbered
from app.models.candidate_portal import CandidatePortalCode
from app.models.job import Job
from app.models.organization import Organization
from app.ratelimit import portal_code_requests, portal_failed_codes, portal_resume_uploads
from app.refs import decode_ref, encode_ref

logger = logging.getLogger(__name__)

router = APIRouter()
limiter = Limiter(key_func=get_remote_address)

CODE_TTL = timedelta(minutes=10)
CODE_MAX_ATTEMPTS = 5
SESSION_HOURS = 12
TOKEN_TYPE = "candidate_portal"
#: Rows a bulk resume upload creates before it knows the person's email.
_PLACEHOLDER_DOMAIN = "@resume.local"

CODE_SENT = (
    "If there are applications under this email, we've sent a 6-digit code to it. "
    "It works for 10 minutes."
)
BAD_CODE = "That code is not right or has expired. Use the latest code we emailed, or ask for a new one."

_STATUS_LABEL = {
    CandidateStatus.applied: "Applied",
    CandidateStatus.interview: "Interviewing",
    CandidateStatus.offered: "Offer stage",
    CandidateStatus.selected: "Selected",
    CandidateStatus.hired: "Hired",
    CandidateStatus.rejected: "Closed",
}
#: Applications that no longer take a newer resume.
_CLOSED = {CandidateStatus.hired, CandidateStatus.rejected}

_INTERVIEW_LABEL = {
    None: "Not scheduled yet",
    "New": "Not scheduled yet",
    "Applied": "Not scheduled yet",
    "Added from Database": "Not scheduled yet",
    "Scheduled": "Scheduled",
    "Disconnected – Awaiting Rejoin": "Interrupted, you can rejoin",
    "Disconnected – Network Issue": "Interrupted",
    "Cancelled": "Cancelled",
    "Completed": "Finished",
    "Ended by Candidate": "Finished",
    "Candidate Dropped Interview": "Finished",
    "Candidate Terminated Prematurely": "Finished",
    "Terminated Prematurely": "Finished",
    "Terminated – Cheating Detected": "Finished",
}
#: Interviews the candidate can open now (the interview page itself still
#: checks the personal link and the joining window).
_JOINABLE = {"Scheduled", "Disconnected – Awaiting Rejoin"}

_PHONE = re.compile(r"^\+?[0-9][0-9 ()\-]{5,23}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


# ── Schemas ──────────────────────────────────────────────────────────────────

class CodeRequest(BaseModel):
    email: EmailStr


class CodeVerify(BaseModel):
    email: EmailStr
    code: str = Field(max_length=20)


class ContactUpdate(BaseModel):
    phone: Optional[str] = Field(default=None, max_length=40)
    location: Optional[str] = Field(default=None, max_length=255)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _clean_email(value: str) -> str:
    return (value or "").strip().lower()


def _session_key() -> str:
    """Signing key for candidate sessions only (never SECRET_KEY itself)."""
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"), b"candidate-portal-session-v1", hashlib.sha256
    ).hexdigest()


def _code_hash(email: str, code: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"), f"portal-code:{email}:{code}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _issue_token(email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": email, "typ": TOKEN_TYPE, "iat": now, "exp": now + timedelta(hours=SESSION_HOURS)}
    return jwt.encode(payload, _session_key(), algorithm=ALGORITHM)


def current_candidate_email(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> str:
    """The signed-in candidate's email, from a candidate portal session token."""
    expired = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Your sign-in has expired. Please sign in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise expired
    try:
        payload = jwt.decode(credentials.credentials, _session_key(), algorithms=[ALGORITHM])
    except JWTError:
        raise expired
    email = payload.get("sub")
    if payload.get("typ") != TOKEN_TYPE or not isinstance(email, str) or "@" not in email:
        raise expired
    return email


def _applications(db: Session, email: str) -> list:
    """Every candidate row (application) made under this email, newest first."""
    if not email or email.endswith(_PLACEHOLDER_DOMAIN):
        return []
    return (
        db.query(Candidate)
        .filter(func.lower(func.trim(Candidate.email)) == email)
        .order_by(Candidate.applied_date.desc().nullslast(), Candidate.id.desc())
        .all()
    )


def _has_applications(db: Session, email: str) -> bool:
    if not email or email.endswith(_PLACEHOLDER_DOMAIN):
        return False
    return (
        db.query(Candidate.id).filter(func.lower(func.trim(Candidate.email)) == email).first()
        is not None
    )


def _iso(value: Optional[datetime]) -> Optional[str]:
    """Stored times are naive UTC; say so."""
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _can_update_resume(candidate: Candidate) -> bool:
    return candidate.job_id is not None and candidate.status not in _CLOSED


def _application(candidate: Candidate, job: Optional[Job], org: Optional[Organization]) -> dict:
    interview_status = (candidate.interview_status or "").strip() or None
    link = (candidate.interview_link or "").strip()
    return {
        "ref": encode_ref("candidate", candidate.id),
        "candidate_id": format_candidate_code(candidate.candidate_seq),
        "job_title": (job.title if job else None) or candidate.role or "Application",
        "company": org.name if org else None,
        "job_location": job.location if job else None,
        "applied_at": _iso(candidate.applied_date),
        "status": _STATUS_LABEL.get(candidate.status, "Applied"),
        "closed": candidate.status in _CLOSED,
        "interview": {
            "label": _INTERVIEW_LABEL.get(interview_status, "In progress"),
            "at": _iso(candidate.interview_date) if interview_status not in (None, "New", "Applied") else None,
            "timezone": candidate.interview_timezone,
            "join_url": link if interview_status in _JOINABLE and link.startswith(("https://", "http://")) else None,
        },
        "resume_on_file": bool(candidate.resume_path),
        "can_update_resume": _can_update_resume(candidate),
    }


def _dashboard(db: Session, email: str) -> dict:
    rows = _applications(db, email)
    number_unnumbered(db, rows)
    job_ids = {c.job_id for c in rows if c.job_id}
    jobs = {j.id: j for j in db.query(Job).filter(Job.id.in_(job_ids))} if job_ids else {}
    org_ids = {j.organization_id for j in jobs.values() if j.organization_id}
    orgs = {o.id: o for o in db.query(Organization).filter(Organization.id.in_(org_ids))} if org_ids else {}
    latest = rows[0] if rows else None
    return {
        "email": email,
        "name": latest.name if latest else None,
        "phone": next((c.phone for c in rows if (c.phone or "").strip()), None),
        "location": next((c.location for c in rows if (c.location or "").strip()), None),
        "applications": [
            _application(c, jobs.get(c.job_id), orgs.get(jobs[c.job_id].organization_id) if c.job_id in jobs else None)
            for c in rows
        ],
    }


def _send_code_email(email: str, name: Optional[str], code: str) -> bool:
    """Email the sign-in code. False when SMTP is not configured or fails."""
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    from app.services.interview_service import _send_email_sync

    minutes = int(CODE_TTL.total_seconds() // 60)
    portal = f"{settings.frontend_base_url}/candidate/signin"
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"{code} is your AnytimeHire sign-in code"
    msg["From"] = f"{settings.EMAIL_FROM or 'AnytimeHire'} <{settings.SMTP_USER}>"
    msg["To"] = email
    greeting = f"Hi {name}," if name else "Hi,"
    msg.attach(MIMEText(
        f"{greeting}\n\n"
        f"Your code to sign in to your applications on AnytimeHire is: {code}\n\n"
        f"It works for {minutes} minutes, once. Sign in at {portal}\n\n"
        f"If you did not ask for it, you can ignore this email.\n",
        "plain",
    ))
    msg.attach(MIMEText(
        f"""
        <div style="font-family:Arial,sans-serif;font-size:15px;color:#1f2937">
          <p>{html_escape(greeting)}</p>
          <p>Your code to sign in to your applications on AnytimeHire:</p>
          <p style="margin:20px 0;font-size:30px;font-weight:700;letter-spacing:8px">{code}</p>
          <p style="color:#6b7280;font-size:13px">
            It works for {minutes} minutes, once. If you did not ask for it, you can ignore this email.
          </p>
        </div>
        """,
        "html",
    ))
    return _send_email_sync(msg, [email])


def _deliver_code(email: str, name: Optional[str], code: str) -> None:
    if not _send_code_email(email, name, code):
        logger.error("[candidate-portal] sign-in code email to %s was not sent (SMTP)", email)


# ── Sign-in ──────────────────────────────────────────────────────────────────

@router.post("/request-code", status_code=202)
@limiter.limit("10/minute", error_message="Too many requests. Please wait a minute and try again.")
def request_code(
    request: Request, body: CodeRequest, background: BackgroundTasks, db: Session = Depends(get_db)
):
    """Email a 6-digit sign-in code to an address that has applications.

    Always answers the same way, so it never says whether an email applied
    anywhere. The email is sent after the answer, so the time taken says
    nothing either."""
    email = _clean_email(body.email)
    wait = portal_code_requests.blocked_for(email)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Too many codes were asked for this email. Try again in {max(1, wait // 60)} minute(s).",
            headers={"Retry-After": str(wait)},
        )
    portal_code_requests.hit(email)

    if _has_applications(db, email):
        now = datetime.utcnow()
        code = f"{secrets.randbelow(10**6):06d}"
        # A new code replaces any earlier one.
        db.query(CandidatePortalCode).filter(
            CandidatePortalCode.email == email, CandidatePortalCode.consumed_at.is_(None)
        ).update({CandidatePortalCode.consumed_at: now}, synchronize_session=False)
        db.add(CandidatePortalCode(email=email, code_hash=_code_hash(email, code), expires_at=now + CODE_TTL))
        db.commit()
        name = (
            db.query(Candidate.name)
            .filter(func.lower(func.trim(Candidate.email)) == email)
            .order_by(Candidate.id.desc())
            .limit(1)
            .scalar()
        )
        background.add_task(_deliver_code, email, name, code)
        logger.info("[candidate-portal] sign-in code issued for %s", email)
    return {"message": CODE_SENT}


@router.post("/verify")
@limiter.limit("20/minute", error_message="Too many attempts. Please wait a minute and try again.")
def verify_code(request: Request, body: CodeVerify, db: Session = Depends(get_db)):
    """Exchange the emailed code for a candidate session."""
    email = _clean_email(body.email)
    wait = portal_failed_codes.blocked_for(email)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Too many wrong codes. Try again in {max(1, wait // 60)} minute(s).",
            headers={"Retry-After": str(wait)},
        )
    code = re.sub(r"\s+", "", body.code or "")
    now = datetime.utcnow()
    row = (
        db.query(CandidatePortalCode)
        .filter(CandidatePortalCode.email == email, CandidatePortalCode.consumed_at.is_(None))
        .order_by(CandidatePortalCode.id.desc())
        .first()
    )
    good = (
        row is not None
        and row.expires_at > now
        and (row.attempts or 0) < CODE_MAX_ATTEMPTS
        and re.fullmatch(r"\d{6}", code) is not None
        and hmac.compare_digest(row.code_hash, _code_hash(email, code))
    )
    if not good:
        portal_failed_codes.hit(email)
        if row is not None:
            row.attempts = (row.attempts or 0) + 1
            if row.attempts >= CODE_MAX_ATTEMPTS or row.expires_at <= now:
                row.consumed_at = now
            db.commit()
        raise HTTPException(status_code=400, detail=BAD_CODE)

    row.consumed_at = now
    db.commit()
    portal_failed_codes.reset(email)
    logger.info("[candidate-portal] %s signed in", email)
    return {
        "access_token": _issue_token(email),
        "token_type": "bearer",
        "expires_in": SESSION_HOURS * 3600,
        "email": email,
    }


# ── Dashboard ────────────────────────────────────────────────────────────────

@router.get("/me")
def my_dashboard(email: str = Depends(current_candidate_email), db: Session = Depends(get_db)):
    """The candidate's details and every application under their email."""
    return _dashboard(db, email)


@router.patch("/me")
def update_my_contact(
    body: ContactUpdate,
    email: str = Depends(current_candidate_email),
    db: Session = Depends(get_db),
):
    """Change phone and/or location on every application under this email, so
    each company's recruiters see the new details."""
    changes = {}
    if body.phone is not None:
        phone = " ".join(body.phone.split())
        digits = re.sub(r"\D", "", phone)
        if not _PHONE.fullmatch(phone) or not 7 <= len(digits) <= 15:
            raise HTTPException(
                status_code=422, detail="Enter a phone number of 7 to 15 digits, e.g. +91 98765 43210."
            )
        changes[Candidate.phone] = phone
    if body.location is not None:
        location = " ".join(body.location.split())
        if len(location) < 2 or _CONTROL.search(location):
            raise HTTPException(status_code=422, detail="Enter your city or location.")
        changes[Candidate.location] = location
    if not changes:
        raise HTTPException(status_code=422, detail="Nothing to change.")
    if not _has_applications(db, email):
        raise HTTPException(status_code=404, detail="There are no applications under this email.")
    changes[Candidate.updated_at] = datetime.utcnow()
    count = (
        db.query(Candidate)
        .filter(func.lower(func.trim(Candidate.email)) == email)
        .update(changes, synchronize_session=False)
    )
    db.commit()
    logger.info("[candidate-portal] %s updated contact details on %d application(s)", email, count)
    return _dashboard(db, email)


@router.post("/applications/{ref}/resume")
async def upload_my_resume(
    ref: str,
    file: UploadFile = File(...),
    email: str = Depends(current_candidate_email),
    db: Session = Depends(get_db),
):
    """Replace the resume on one of the candidate's own applications. It is
    checked, parsed and scored exactly as a recruiter's upload is."""
    candidate_id = decode_ref("candidate", ref)
    candidate = db.get(Candidate, candidate_id) if candidate_id is not None else None
    if candidate is None or _clean_email(candidate.email) != email:
        raise HTTPException(status_code=404, detail="Application not found.")
    if not _can_update_resume(candidate):
        raise HTTPException(status_code=409, detail="This application is closed, so its resume can't be changed.")
    wait = portal_resume_uploads.blocked_for(email)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"You've uploaded several resumes today. Try again in {max(1, wait // 3600)} hour(s).",
            headers={"Retry-After": str(wait)},
        )

    # What the candidate told us stays: the parser would otherwise replace the
    # name, phone and location with whatever it reads from the file.
    kept = {"name": candidate.name, "phone": candidate.phone, "location": candidate.location}

    from app.routers.candidates import store_replacement_resume

    await store_replacement_resume(db, candidate, file)
    portal_resume_uploads.hit(email)

    db.expire_all()
    fresh = db.get(Candidate, candidate_id)
    if fresh is None:
        raise HTTPException(status_code=404, detail="Application not found.")
    for field, value in kept.items():
        if (value or "").strip():
            setattr(fresh, field, value)
    db.commit()
    logger.info("[candidate-portal] %s uploaded a new resume for candidate %s", email, candidate_id)

    job = db.get(Job, fresh.job_id) if fresh.job_id else None
    org = db.get(Organization, job.organization_id) if job and job.organization_id else None
    number_unnumbered(db, [fresh])
    return _application(fresh, job, org)
