"""The signed-in person's own notifications (the bell)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models.notification import Notification
from app.models.user import User
from app.refs import encode_ref

router = APIRouter()
SHOW = 20


def _mine(db: Session, user: User):
    return db.query(Notification).filter(Notification.user_id == user.id)


@router.get("", summary="Your latest notifications and how many are unread")
def get_notifications(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = _mine(db, user).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(SHOW).all()
    return {
        "unread": _mine(db, user).filter(Notification.read_at.is_(None)).count(),
        "items": [{
            "id": n.id, "kind": n.kind, "title": n.title, "body": n.body, "read": n.read_at is not None,
            "job_ref": encode_ref("job", n.job_id) if n.job_id else None,
            "at": n.created_at.replace(microsecond=0).isoformat() + "Z",
        } for n in rows],
    }


class ReadIn(BaseModel):
    ids: Optional[List[int]] = Field(None, max_length=100, description="Leave out to mark all as read")


@router.post("/read", summary="Mark your notifications as read")
def post_read(body: ReadIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = _mine(db, user).filter(Notification.read_at.is_(None))
    if body.ids is not None:
        q = q.filter(Notification.id.in_(body.ids or [0]))
    q.update({"read_at": datetime.utcnow()}, synchronize_session=False)
    db.commit()
    return {"unread": _mine(db, user).filter(Notification.read_at.is_(None)).count()}
