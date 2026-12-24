"""Email intake API (/ops/intake): see app.ops.intake. Admins connect the
mailbox; allocators review what it finds."""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.ops import intake
from app.ops.access import OpsCaller, admin_caller, ops_caller, require_allocator

router = APIRouter(dependencies=[Depends(get_current_user)])


def reviewer(caller: OpsCaller = Depends(ops_caller)) -> OpsCaller:
    require_allocator(caller)
    return caller


class ConnectIn(BaseModel):
    days_back: int = Field(0, ge=0, le=intake.MAX_DAYS_BACK)


class ConsentIn(BaseModel):
    code: str = Field(max_length=2000)
    state: str = Field(max_length=4000)


@router.get("", summary="Connected mailboxes and whether intake is working")
def get_overview(caller: OpsCaller = Depends(reviewer), db: Session = Depends(get_db)):
    return intake.overview(db, caller)


@router.post("/connect", summary="Google consent address for a mailbox (admins)")
def post_connect(body: ConnectIn, caller: OpsCaller = Depends(admin_caller), origin: Optional[str] = Header(None)):
    return intake.start_connect(caller, body.days_back, origin)


@router.post("/connect/finish", summary="Store the mailbox just consented to, and read it (admins)")
def post_finish(body: ConsentIn, tasks: BackgroundTasks, caller: OpsCaller = Depends(admin_caller),
                db: Session = Depends(get_db)):
    box = intake.finish_connect(db, caller, body.code, body.state)
    tasks.add_task(intake.sync_mailbox, box["id"])
    return box


@router.delete("/mailboxes/{mailbox_id}", status_code=204, summary="Disconnect a mailbox (admins)")
def delete_mailbox(mailbox_id: int, caller: OpsCaller = Depends(admin_caller), db: Session = Depends(get_db)):
    intake.disconnect(db, caller, mailbox_id)


@router.post("/check", status_code=202, summary="Check the mailbox now")
def post_check(tasks: BackgroundTasks, caller: OpsCaller = Depends(reviewer), db: Session = Depends(get_db)):
    ids = intake.check_now(db, caller)
    for mailbox_id in ids:
        tasks.add_task(intake.sync_mailbox, mailbox_id)
    return {"checking": len(ids)}


@router.get("/requirements", summary="Requirements found, and emails that need a look")
def get_requirements(status: str = Query("review"), page: int = Query(1, ge=1),
                     caller: OpsCaller = Depends(reviewer), db: Session = Depends(get_db)):
    return intake.list_requirements(db, caller, status, page)


@router.get("/requirements/{requirement_id}", summary="One requirement with its original email")
def get_requirement(requirement_id: int, caller: OpsCaller = Depends(reviewer), db: Session = Depends(get_db)):
    return intake.get_requirement(db, caller, requirement_id)


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Long = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ApproveIn(BaseModel):
    title: Text
    location: Text
    department: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    client_id: Optional[int] = None
    job_type: str = Field("Full-time", pattern="^(Full-time|Part-time|Contract)$")
    openings: int = Field(1, ge=1, le=500)
    experience_min: int = Field(0, ge=0, le=50)
    experience_max: int = Field(0, ge=0, le=50)
    skills: List[Text] = Field(min_length=1, max_length=60)
    nice_to_have: List[Text] = Field(default_factory=list, max_length=60)
    responsibilities: List[Long] = Field(default_factory=list, max_length=60)
    deadline: Optional[date] = None

    @model_validator(mode="after")
    def _range(self):
        if self.experience_max < self.experience_min:
            raise ValueError("The experience range ends before it starts.")
        return self


@router.post("/requirements/{requirement_id}/approve", status_code=201, summary="Open the job")
def post_approve(requirement_id: int, body: ApproveIn, tasks: BackgroundTasks,
                 caller: OpsCaller = Depends(reviewer), db: Session = Depends(get_db)):
    return intake.approve(db, caller, requirement_id, body, tasks.add_task)


class RejectIn(BaseModel):
    reason: str = Field("", max_length=300)


@router.post("/requirements/{requirement_id}/reject", status_code=204, summary="Not a job for us")
def post_reject(requirement_id: int, body: RejectIn, caller: OpsCaller = Depends(reviewer),
                db: Session = Depends(get_db)):
    intake.reject(db, caller, requirement_id, body.reason)


class MessageIn(BaseModel):
    read_again: bool = False


@router.post("/messages/{message_id}", status_code=204, summary="Clear a reply or failed email, or read it again")
def post_message(message_id: int, body: MessageIn, tasks: BackgroundTasks, caller: OpsCaller = Depends(reviewer),
                 db: Session = Depends(get_db)):
    mailbox_id = intake.handle_message(db, caller, message_id, body.read_again)
    if body.read_again:
        tasks.add_task(intake.sync_mailbox, mailbox_id)


def callback_page(code: Optional[str], state: str) -> HTMLResponse:
    """What Google's window shows afterwards. It stores nothing: it hands the
    consent to the page that opened it, and only if that page is our frontend."""
    payload = json.dumps({"type": "mailbox-consent", "code": code, "state": state}).replace("<", "\\u003c")
    target = json.dumps(settings.frontend_base_url).replace("<", "\\u003c")
    return HTMLResponse(f"""<!DOCTYPE html><html><head><title>Mailbox</title></head>
<body style="font-family:system-ui;padding:40px;text-align:center"><p id="m">Finishing in the app. You can close this window.</p>
<script>
if (window.opener) {{ window.opener.postMessage({payload}, {target}); setTimeout(function () {{ window.close(); }}, 800); }}
else {{ document.getElementById("m").textContent = "Nothing was connected. Start again from Control Center, Setup."; }}
</script></body></html>""", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
