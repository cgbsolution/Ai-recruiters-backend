"""
Telling a person they were given a position: a bell notification and an email.

The notification row is added in the assignment's own transaction. The email
is queued on the session and sent by the request handler after the commit
(send_queued), so a refused or rolled back assignment never sends anything
and a slow mail server never holds up the board. A failed email is logged;
the bell notification is there either way.

People are not told about what they assigned to themselves.
"""

from __future__ import annotations

import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from html import escape
from typing import Optional

from fastapi import BackgroundTasks
from sqlalchemy.orm import Session

from app.config import settings
from app.models.job import Job
from app.models.notification import Notification
from app.models.ops import Client, JobOps
from app.models.user import User
from app.refs import encode_ref

logger = logging.getLogger(__name__)

_QUEUE = "ops_assignment_emails"


def _line(text: Optional[str]) -> str:
    return " ".join((text or "").split())


def position_assigned(db: Session, *, org_id: int, job_id: int, user_id: int, role: str, by: User,
                      target: Optional[int] = None) -> None:
    """Record the notification and queue its email. Call before the commit."""
    if user_id == by.id:
        return
    person, job = db.get(User, user_id), db.get(Job, job_id)
    if person is None or job is None:
        return
    ops = db.get(JobOps, job_id)
    client = db.get(Client, ops.client_id) if ops is not None and ops.client_id else None
    title = _line(job.title)
    what = "You own this position" if role == "owner" else "You are supporting this position"
    facts = [("Client", _line(client.name) if client else ""), ("Location", _line(job.location)),
             ("Openings", str(job.openings or 1)),
             ("Weekly target", f"{target} submissions" if target else "")]
    facts = [(k, v) for k, v in facts if v]
    by_name = _line(by.name) or "Your admin"
    db.add(Notification(
        organization_id=org_id, user_id=user_id, kind="position.assigned", job_id=job_id,
        title=f"{'New position' if role == 'owner' else 'Supporting'}: {title}"[:300],
        body=". ".join([f"{what}. Assigned by {by_name}", *(f"{k}: {v}" for k, v in facts)])[:600]))
    if person.is_active and person.email:
        db.info.setdefault(_QUEUE, []).append({
            "to": person.email, "name": _line(person.name), "title": title, "what": what, "by": by_name,
            "facts": facts,
            "link": f"{settings.frontend_base_url}/control-center?position={encode_ref('job', job_id)}",
        })


def send_queued(db: Session, background: BackgroundTasks) -> None:
    """Send this request's queued emails once the response is on its way."""
    for mail in db.info.pop(_QUEUE, []):
        background.add_task(_send, mail)


def _send(mail: dict) -> None:
    # Looked up at call time: the sender every other email of the app uses.
    from app.services.interview_service import _send_email_sync

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Position assigned to you: {mail['title']}"
    msg["From"] = formataddr((settings.EMAIL_FROM or "No Reply", settings.SMTP_USER))
    msg["To"] = mail["to"]
    intro = f"{mail['what']}. Assigned by {mail['by']}."
    msg.attach(MIMEText("\n".join([
        f"Hi {mail['name']},", "", mail["title"], intro, "", *(f"{k}: {v}" for k, v in mail["facts"]), "",
        f"Open it in the Control Center: {mail['link']}", "",
    ]), "plain", "utf-8"))
    rows = "".join(f'<tr><td style="padding:4px 16px 4px 0;color:#6b7280">{escape(k)}</td>'
                   f'<td style="padding:4px 0">{escape(v)}</td></tr>' for k, v in mail["facts"])
    msg.attach(MIMEText(f"""
        <div style="font-family:Arial,sans-serif;font-size:15px;color:#1f2937">
          <p>Hi {escape(mail['name'])},</p>
          <p style="font-size:18px;font-weight:600;margin-bottom:4px">{escape(mail['title'])}</p>
          <p style="margin-top:0">{escape(intro)}</p>
          <table style="font-size:14px;border-collapse:collapse">{rows}</table>
          <p style="margin:24px 0">
            <a href="{escape(mail['link'], quote=True)}" style="background:#7a0c18;color:#fff;padding:12px 24px;
               border-radius:8px;text-decoration:none;font-weight:600">Open the position</a>
          </p>
        </div>""", "html", "utf-8"))
    if not _send_email_sync(msg, [mail["to"]]):
        logger.error("A position assignment email was not sent; the person still has the in-app notification")
