"""
Who may use the Control Center (/ops), and for which organization.

* Every caller works inside one organization (app.auth.get_org_id). A platform
  admin with no organization names one with ?organization_id=.
* Admins (admin, super_admin) can always allocate. A recruiter can allocate
  when users.can_allocate is set; no new UserRole value is needed.
* Everyone else in the organization sees the whole board and edits only the
  positions they own.
* Each feature has its own per-organization off switch, stored beside the
  Talent Agent flags in talent_settings.flags. The board is on unless an admin
  switches it off; email intake and auto-create start off.

The checks are plain functions over an OpsCaller so Ask Miraa can apply
exactly the same rules as the HTTP endpoints.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

from fastapi import Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import get_current_user, get_org_id
from app.database import get_db
from app.models.organization import Organization
from app.models.user import User, UserRole

ADMIN_ROLES = (UserRole.admin, UserRole.super_admin)

# Switch name → default for an organization that never set it.
OPS_FLAGS: Dict[str, bool] = {"ops_board": True, "intake": False, "intake_autocreate": False}


@dataclass(frozen=True)
class OpsCaller:
    user: User
    org_id: int
    is_admin: bool
    can_allocate: bool

    @property
    def user_id(self) -> int:
        return self.user.id

    @property
    def actor(self) -> str:
        return f"user:{self.user.id}"


def _refuse(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def resolve_org(user: User, db: Session, requested: Optional[int]) -> int:
    own = get_org_id(user)
    if own is None:  # global super admin
        if requested is None:
            raise HTTPException(status_code=400, detail="organization_id is required for a platform admin")
        org = db.get(Organization, requested)
        if org is None or not org.is_active:
            raise HTTPException(status_code=404, detail="Organization not found")
        return requested
    if requested is not None and requested != own:
        raise HTTPException(status_code=404, detail="Organization not found")
    return own


def caller_for(user: User, db: Session, organization_id: Optional[int] = None) -> OpsCaller:
    org_id = resolve_org(user, db, organization_id)
    is_admin = user.role in ADMIN_ROLES
    return OpsCaller(user=user, org_id=org_id, is_admin=is_admin,
                     can_allocate=is_admin or bool(getattr(user, "can_allocate", False)))


# ── Switches ────────────────────────────────────────────────────────────────

def ops_flags(db: Session, org_id: int) -> Dict[str, bool]:
    from app.talent.settings import get_settings

    stored = get_settings(db, org_id).flags or {}
    return {name: bool(stored.get(name, default)) for name, default in OPS_FLAGS.items()}


def set_ops_flags(db: Session, org_id: int, changes: Dict[str, bool]) -> Dict[str, bool]:
    from app.talent.settings import get_or_create_settings

    unknown = set(changes) - set(OPS_FLAGS)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown switch: {', '.join(sorted(unknown))}")
    row = get_or_create_settings(db, org_id)
    row.flags = {**(row.flags or {}), **{k: bool(v) for k, v in changes.items()}}
    db.flush()
    return ops_flags(db, org_id)


def require_board_on(db: Session, caller: OpsCaller) -> None:
    if not ops_flags(db, caller.org_id)["ops_board"]:
        raise _refuse(403, "feature_off",
                      "The Control Center is switched off for your organization. An admin can switch it on in Setup.")


def require_allocator(caller: OpsCaller) -> None:
    if not caller.can_allocate:
        raise _refuse(403, "not_allocator", "Only admins and people who can allocate positions can do this.")


def require_admin(caller: OpsCaller) -> None:
    if not caller.is_admin:
        raise _refuse(403, "not_admin", "Only admins can do this.")


# ── FastAPI dependencies ────────────────────────────────────────────────────

def ops_caller(
    organization_id: Optional[int] = Query(None, description="Platform admins only: the organization to act on"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OpsCaller:
    return caller_for(user, db, organization_id)


def board_caller(caller: OpsCaller = Depends(ops_caller), db: Session = Depends(get_db)) -> OpsCaller:
    require_board_on(db, caller)
    return caller


def allocator_caller(caller: OpsCaller = Depends(board_caller)) -> OpsCaller:
    require_allocator(caller)
    return caller


def admin_caller(caller: OpsCaller = Depends(ops_caller)) -> OpsCaller:
    require_admin(caller)
    return caller
