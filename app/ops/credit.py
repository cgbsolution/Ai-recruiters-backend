"""
Who gets the credit for work saved through a database session.

app.auth.get_current_user marks the request's session with the signed-in
person; the work-events hook (app.ops.events) reads the mark when it records
what was done. Kept free of model imports so app.auth can use it.
"""

from __future__ import annotations

from typing import Optional

_KEY = "ops_actor_user_id"


def credit_session(db, user_id: Optional[int]) -> None:
    """Credit work saved through this session to `user_id`."""
    db.info[_KEY] = user_id


def session_actor(db) -> Optional[int]:
    return db.info.get(_KEY)
