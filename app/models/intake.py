"""
Email intake tables (app.ops.intake): a connected mailbox, the messages read
from it, and the requirements found in them.

One message can hold several requirements (three roles in one mail). Replies
stay with their thread. Mail that is not a requirement leaves only its Gmail
id behind, so it is not read twice: no sender, subject or text is kept.
"""

from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint

from app.database import Base
from app.models.ops import JsonB, _created, _org_fk, _updated

MESSAGE_OUTCOMES = ("pending", "requirement", "reply", "not_requirement", "failed", "gone")
REQUIREMENT_STATUSES = ("review", "approved", "rejected")


class Mailbox(Base):
    __tablename__ = "intake_mailboxes"
    __table_args__ = (UniqueConstraint("organization_id", "address", name="uq_intake_mailboxes_org_address"),)

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    provider = Column(String(20), nullable=False, default="google", server_default="google")
    address = Column(String(320), nullable=False)
    # app.services.token_crypto, bound to organization + address. NULL once disconnected.
    refresh_token_enc = Column(Text, nullable=True)
    status = Column(String(12), nullable=False, default="active", server_default="active")  # active|reconnect|disconnected
    last_error = Column(String(500), nullable=True)
    connected_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    connected_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Mail received after this has not been listed yet.
    cursor_at = Column(DateTime, nullable=False)
    last_synced_at = Column(DateTime, nullable=True)
    # Set while a sync runs; a stale value (crashed process) is ignored.
    sync_started_at = Column(DateTime, nullable=True)
    created_at = _created()
    updated_at = _updated()


class IntakeMessage(Base):
    __tablename__ = "intake_messages"
    __table_args__ = (
        UniqueConstraint("mailbox_id", "gmail_id", name="uq_intake_messages_mailbox_gmail"),
        Index("ix_intake_messages_mailbox_thread", "mailbox_id", "thread_id"),
        Index("ix_intake_messages_mailbox_outcome", "mailbox_id", "outcome"),
    )

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    mailbox_id = Column(Integer, ForeignKey("intake_mailboxes.id", ondelete="CASCADE"), nullable=False)
    gmail_id = Column(String(64), nullable=False)
    thread_id = Column(String(64), nullable=False)
    outcome = Column(String(16), nullable=False, default="pending", server_default="pending")
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    # A person asked to read this reply as a requirement of its own.
    read_as_new = Column(Boolean, nullable=False, default=False)
    from_address = Column(String(320), nullable=True)
    from_name = Column(String(200), nullable=True)
    # The client's address inside a mail a colleague forwarded.
    original_from = Column(String(320), nullable=True)
    sender_verified = Column(Boolean, nullable=True)  # DMARC, as Gmail reported it
    subject = Column(String(500), nullable=True)
    received_at = Column(DateTime, nullable=True)
    body_text = Column(Text, nullable=True)
    attachments = Column(JsonB, nullable=True)  # [{"name", "note"}]
    handled_at = Column(DateTime, nullable=True)  # a reply or failure someone has dealt with
    created_at = _created()
    updated_at = _updated()


class IntakeRequirement(Base):
    __tablename__ = "intake_requirements"
    __table_args__ = (Index("ix_intake_requirements_org_status", "organization_id", "status"),)

    id = Column(Integer, primary_key=True)
    organization_id = _org_fk()
    message_id = Column(Integer, ForeignKey("intake_messages.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(10), nullable=False, default="review", server_default="review")
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True)
    client_source = Column(String(10), nullable=True)  # sender | forwarded
    extracted = Column(JsonB, nullable=False)  # what the mail says, as read
    missing = Column(JsonB, nullable=False, default=list)  # field names the mail doesn't state
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    decided_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    reject_reason = Column(String(300), nullable=True)
    created_at = _created()
    updated_at = _updated()
