"""One-time sign-in codes for the candidate portal.

A candidate has no account or password here. They type the email they applied
with, get a 6-digit code by email, and type it back: that proves they own the
inbox, and the portal then shows every application made under that email.

Only a keyed hash of the code is stored. A code works once, for a few minutes,
for a handful of tries, and a new code replaces any earlier one.
"""
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String

from app.database import Base


class CandidatePortalCode(Base):
    __tablename__ = "candidate_portal_codes"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), nullable=False, index=True)
    code_hash = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
