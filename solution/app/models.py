"""SQLAlchemy 2 ORM models for the kit.

Base table contract shared by every Chinese ticket in the target set:

    id(UUID), org_id, site_id, created_at, created_by, updated_at, deleted_at

plus, for state machines, an ``*_events`` audit table with
``from_status`` / ``to_status`` / ``action`` / ``actor_id`` / ``note`` / ``created_at``.

Portability notes (SQLite for tests, PostgreSQL 16 in production)
-----------------------------------------------------------------
* **UUID**: stored as ``CHAR(36)`` via ``sqlalchemy.Uuid`` with ``native_uuid=False`` so
  the exact same DDL works on both backends.  PostgreSQL's native ``uuid`` type would be
  preferable in production; switching is a one-line change in the migration
  (``sa.Uuid(as_uuid=True)`` with ``native_uuid=True``) and is called out in the README.
* **JSONB**: only ``sa.JSON`` is used; ``alembic/env.py`` renders it as ``JSONB`` when the
  dialect is PostgreSQL (see the ``render_item`` hook).
* **Money**: ``BIGINT`` cents.  SQLite accepts any integer, PostgreSQL enforces the range;
  ``money.require_cents`` guards the Python side on both.
* **Timestamps**: ``DateTime(timezone=True)``.  PostgreSQL keeps the offset; SQLite drops
  it, so :func:`as_utc` re-attaches UTC on read.
* **Row locking**: ``SELECT ... FOR UPDATE`` is emitted only on backends that support it
  (see :meth:`PodcastEpisodeRepo.lock_for_publish`); SQLite silently ignores
  ``with_for_update`` which is why the idempotency guarantee is *also* enforced by the
  unique index on ``(resource_id, idempotency_key)``.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.types import JSONBDoc, UUIDType

__all__ = [
    "as_utc",
    "TimestampMixin",
    "SoftDeleteMixin",
    "SopProposal",
    "SopProposalEvent",
    "PodcastEpisode",
    "PodcastEpisodeTransition",
    "PaymentPlan",
    "PaymentPlanInvoiceEvent",
    "PaymentPlanStatusEvent",
    "SlaSnapshot",
]

#: Sentinel used by SQLite for "no row" - kept for parity with ``sa.text("now()")``.
UUID_LEN = 36


def as_utc(value: datetime | date | None) -> datetime | None:
    """Re-attach UTC to a naive datetime read back from SQLite.

    PostgreSQL ``timestamptz`` returns aware datetimes; SQLite returns naive ones.  All
    comparisons in this kit happen in UTC, so normalising here keeps the audit chain
    verifier (which rejects naive timestamps) working on both backends.

    A bare :class:`datetime.date` (which happens for a not-yet-flushed row whose column was
    assigned a ``date``) is promoted to midnight UTC rather than raising - the SQLAlchemy
    ``DateTime`` binding does the same on write, so before and after flush agree.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    raise TypeError(f"expected datetime/date, got {type(value).__name__}")


def _uuid_str() -> str:
    """Default primary key generator (string form, portable across backends)."""
    return str(uuid.uuid4())


class TimestampMixin:
    """``created_at`` / ``created_by`` / ``updated_at`` columns required by the contract."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class SoftDeleteMixin:
    """``deleted_at`` column: rows are never physically deleted by the API."""

    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class TenantMixin:
    """``org_id`` / ``site_id`` multi-tenancy columns.

    Every query in ``app/repositories.py`` filters on ``org_id``; ``site_id`` is a
    secondary scope.  Neither is ever read from the request body - both come from the
    authenticated principal (``X-Org-Id`` / ``X-Site-Id`` headers stand in for the IAM
    token in this kit).
    """

    org_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    site_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)


class _ResourceBase(Base, TimestampMixin, SoftDeleteMixin, TenantMixin):
    """Common shape of a stateful resource row."""

    __abstract__ = True

    id: Mapped[str] = mapped_column(
        UUIDType, primary_key=True, default=_uuid_str
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)


# --------------------------------------------------------------------------------------
# 3148 -- SOP improvement proposal
# --------------------------------------------------------------------------------------
class SopProposal(_ResourceBase):
    """``sop_improvement_proposal`` (ticket 3148 / S6-SOPR-013)."""

    __tablename__ = "sop_improvement_proposal"
    __table_args__ = (
        Index("ix_sop_proposal_org_status", "org_id", "status"),
        Index("ix_sop_proposal_org_site", "org_id", "site_id"),
    )

    template_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    #: Estimated saving in **cents** (integer only, see ``money.py``).
    estimate_fen: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    owner_role: Mapped[str] = mapped_column(String(32), nullable=False, default="sop_owner")
    reviewer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_version_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    submitter_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Free-form JSON payload validated against the ticket's JSON Schema (S6-SOPR-012).
    payload: Mapped[dict[str, Any]] = mapped_column(JSONBDoc, nullable=False, default=dict)

    events: Mapped[list["SopProposalEvent"]] = relationship(
        back_populates="proposal",
        cascade="all, delete-orphan",
        order_by="SopProposalEvent.seq",
        lazy="selectin",
    )


class SopProposalEvent(Base):
    """``sop_proposal_event`` audit table (ticket 3148 acceptance criterion 3)."""

    __tablename__ = "sop_proposal_event"
    __table_args__ = (
        UniqueConstraint("proposal_id", "seq", name="uq_sop_proposal_event_proposal_seq"),
        UniqueConstraint(
            "proposal_id", "idempotency_key", name="uq_sop_proposal_event_idem"
        ),
        Index("ix_sop_proposal_event_proposal", "proposal_id"),
    )

    id: Mapped[str] = mapped_column(
        UUIDType, primary_key=True, default=_uuid_str
    )
    proposal_id: Mapped[str] = mapped_column(
        UUIDType,
        ForeignKey("sop_improvement_proposal.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: SHA-256 of ``(action, payload)`` so a reused key with a different body can be
    #: rejected rather than silently answered from the original event.
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    proposal: Mapped[SopProposal] = relationship(back_populates="events")


# --------------------------------------------------------------------------------------
# 2563 -- Podcast episode
# --------------------------------------------------------------------------------------
class PodcastEpisode(_ResourceBase):
    """Podcast episode (ticket 2563 / S6-POD-004)."""

    __tablename__ = "podcast_episode"
    __table_args__ = (Index("ix_podcast_episode_org_status", "org_id", "status"),)

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    audio_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    guest_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    guest_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    production_stage: Mapped[str] = mapped_column(String(32), nullable=False, default="script")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Set by the gate stub; stored so the audit trail can explain a 422/200 decision.
    publish_gate: Mapped[dict[str, Any] | None] = mapped_column(JSONBDoc, nullable=True)

    transitions: Mapped[list["PodcastEpisodeTransition"]] = relationship(
        back_populates="episode",
        cascade="all, delete-orphan",
        order_by="PodcastEpisodeTransition.seq",
        lazy="selectin",
    )


class PodcastEpisodeTransition(Base):
    """``episode_transitions`` audit table (ticket 2563)."""

    __tablename__ = "episode_transitions"
    __table_args__ = (
        UniqueConstraint("episode_id", "seq", name="uq_episode_transitions_episode_seq"),
        UniqueConstraint("episode_id", "idempotency_key", name="uq_episode_transitions_idem"),
        Index("ix_episode_transitions_episode", "episode_id"),
    )

    id: Mapped[str] = mapped_column(
        UUIDType, primary_key=True, default=_uuid_str
    )
    episode_id: Mapped[str] = mapped_column(
        UUIDType,
        ForeignKey("podcast_episode.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: SHA-256 of ``(action, payload)`` so a reused key with a different body can be
    #: rejected rather than silently answered from the original event.
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    episode: Mapped[PodcastEpisode] = relationship(back_populates="transitions")


# --------------------------------------------------------------------------------------
# 2825 -- Payment plan (+ invoice events)
# --------------------------------------------------------------------------------------
class PaymentPlan(_ResourceBase):
    """Payment plan period (ticket 2825 / S2-CRM-024).

    ``amount_due_fen`` / ``received_fen`` are ``BIGINT`` cents; ``invoice_status`` is a
    *second* state machine on the same row (the ticket asks for both the payment status
    and the invoice status).
    """

    __tablename__ = "crm_payment_plan"
    __table_args__ = (
        UniqueConstraint("contract_id", "period_no", name="uq_payment_plan_contract_period"),
        Index("ix_payment_plan_org_status", "org_id", "status"),
    )

    contract_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    contract_amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    period_no: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_due_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    received_fen: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    due_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    written_off_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    write_off_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    invoice_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="not_invoiced", index=True
    )
    invoice_no: Mapped[str | None] = mapped_column(String(20), nullable=True)
    invoice_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    events: Mapped[list["PaymentPlanInvoiceEvent"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="PaymentPlanInvoiceEvent.seq",
        lazy="selectin",
    )
    status_events: Mapped[list["PaymentPlanStatusEvent"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="PaymentPlanStatusEvent.seq",
        lazy="selectin",
    )


class PaymentPlanInvoiceEvent(Base):
    """Audit table for the payment-plan **invoice** machine (ticket 2825)."""

    __tablename__ = "crm_payment_plan_invoice_event"
    __table_args__ = (
        UniqueConstraint("plan_id", "seq", name="uq_payment_plan_invoice_event_seq"),
        UniqueConstraint("plan_id", "idempotency_key", name="uq_payment_plan_invoice_event_idem"),
    )

    id: Mapped[str] = mapped_column(
        UUIDType, primary_key=True, default=_uuid_str
    )
    plan_id: Mapped[str] = mapped_column(
        UUIDType,
        ForeignKey("crm_payment_plan.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: SHA-256 of ``(action, payload)`` so a reused key with a different body can be
    #: rejected rather than silently answered from the original event.
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    plan: Mapped[PaymentPlan] = relationship(back_populates="events")


class PaymentPlanStatusEvent(Base):
    """Audit table for the payment-plan **status** machine (derivation + write-off).

    Kept separate from :class:`PaymentPlanInvoiceEvent` on purpose: 2825 runs two
    independent state machines over the same row (payment status, invoice status).  Mixing
    their events in one table would make each machine's ``seq`` interleave and its
    ``verify_chain`` replay meaningless, because a row's ``status`` history cannot be
    checked against a stream that also contains ``invoice_status`` changes.
    """

    __tablename__ = "crm_payment_plan_status_event"
    __table_args__ = (
        UniqueConstraint("plan_id", "seq", name="uq_payment_plan_status_event_seq"),
        UniqueConstraint("plan_id", "idempotency_key", name="uq_payment_plan_status_event_idem"),
    )

    id: Mapped[str] = mapped_column(UUIDType, primary_key=True, default=_uuid_str)
    plan_id: Mapped[str] = mapped_column(
        UUIDType,
        ForeignKey("crm_payment_plan.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    plan: Mapped[PaymentPlan] = relationship(back_populates="status_events")


# --------------------------------------------------------------------------------------
# 3057 -- SLA snapshot lifecycle
# --------------------------------------------------------------------------------------
class SlaSnapshot(Base):
    """Refresh bookkeeping for ``mv_sop_step_sla`` (ticket 3057).

    The ticket's deliverable is the materialized view; this table only tracks *when* it
    was refreshed and for which ``as_of``, so back-filled results stay auditable.
    """

    __tablename__ = "sop_sla_snapshot"

    id: Mapped[str] = mapped_column(
        UUIDType, primary_key=True, default=_uuid_str
    )
    org_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    site_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="stale")
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_stub: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
