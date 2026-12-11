"""Pydantic v2 request/response models.

The 422 contract from the tickets is *JSON Schema validation failure ⇒ 422*.  Two layers
implement it and both are exercised by tests:

1. **structural** - FastAPI rejects a malformed body with ``422`` and a pydantic error
   tree (wrong type, missing field, string too long, non-integer amount...);
2. **semantic** - the machine's per-action validators (``machines.validate_invoice_issue``,
   ``validate_scheduled_at``, ``validate_write_off``) reject a structurally valid body with
   ``422`` and a stable ``code``.

Amounts are declared ``int`` with ``strict=True`` in :data:`CentsModel` configuration so a
JSON float such as ``100.0`` is rejected at the edge rather than silently coerced - the
「金额一律整数分」 rule is thus enforced by the API schema itself.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from money import MAX_CENTS, require_cents

__all__ = [
    "Cents",
    "TransitionRequest",
    "TransitionResponse",
    "AuditEventOut",
    "SopProposalCreate",
    "SopProposalPatch",
    "SopProposalOut",
    "PodcastEpisodeCreate",
    "PodcastEpisodePatch",
    "PodcastEpisodeOut",
    "PaymentPlanCreate",
    "PaymentPlanPatch",
    "PaymentPlanOut",
    "PageEnvelope",
]

#: Integer cents, strict: a float or a numeric string is rejected with 422.
Cents = Annotated[int, Field(strict=True, ge=-MAX_CENTS, le=MAX_CENTS)]

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class _Strict(BaseModel):
    """Base model: reject unknown fields so typos cannot silently no-op."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------------------
# Transitions
# --------------------------------------------------------------------------------------
class TransitionRequest(_Strict):
    """Body of ``POST /api/{resource}/{id}/transitions``.

    ``note`` is optional because some machines use ``comment`` (2563) and some ``note``
    (3148); the alias keeps one wire shape while the DB column names stay ticket-accurate.
    """

    action: Key
    note: ShortText | None = None
    #: 2563 only: required for ``schedule``.
    scheduled_at: datetime | None = None
    #: 2825 only: required for ``issue``.
    invoice_no: str | None = Field(default=None, max_length=20)
    invoice_date: date | None = None
    #: 2825 only: required for ``write_off``.  Mirrors ``note`` when absent.
    reason: ShortText | None = None
    #: 3148 only: required for ``schedule``.
    target_version_no: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def _mirror_reason(self) -> "TransitionRequest":
        """Let ``reason`` and ``note`` stand in for each other (both are audit text)."""
        if self.reason is None and self.note is not None:
            object.__setattr__(self, "reason", self.note)
        if self.note is None and self.reason is not None:
            object.__setattr__(self, "note", self.reason)
        return self

    def machine_payload(self) -> dict[str, Any]:
        """Return the mapping handed to the machine validators and guards."""
        data = self.model_dump(exclude_none=True)
        if self.invoice_date is not None:
            data["invoice_date"] = self.invoice_date.isoformat()
        if self.scheduled_at is not None:
            data["scheduled_at"] = self.scheduled_at.isoformat()
        return data


class AuditEventOut(BaseModel):
    """One audit event as returned by the API (matches the acceptance-criterion fields)."""

    model_config = ConfigDict(from_attributes=True)

    seq: int
    from_status: str
    to_status: str
    action: str
    actor_id: str
    note: str | None = None
    created_at: datetime

    @field_validator("created_at", mode="before")
    @classmethod
    def _tz(cls, value: Any) -> Any:
        """Re-attach UTC to SQLite's naive datetimes."""
        from app.models import as_utc

        return as_utc(value)


class TransitionResponse(BaseModel):
    """Response of a transition call.

    ``replayed`` is ``True`` when an ``Idempotency-Key`` matched a previous identical
    request; in that case no new audit row exists and ``event`` is the *original* one.
    """

    id: str
    status: str
    action: str
    from_status: str
    to_status: str
    replayed: bool = False
    event: AuditEventOut | None = None
    #: ISO-8601 string list, kept for clients that branch on the gate reasons (2563).
    reasons: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------------------
# 3148 -- SOP proposal
# --------------------------------------------------------------------------------------
class SopProposalCreate(_Strict):
    """Create body for ``POST /api/sop-proposals``.

    ``estimate_fen`` is integer cents; ``payload`` is validated against the JSON Schema
    owned by S6-SOPR-012 - this kit validates structure + the parts the schema pins down
    (the full schema is an integration point, see DELIVERY_NOTES.md).
    """

    title: NonEmpty
    template_id: Key
    body: ShortText = ""
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    estimate_fen: Cents = 0
    submitter_id: Key
    site_id: Key
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("estimate_fen")
    @classmethod
    def _cents(cls, value: int) -> int:
        """Re-assert the integer-cents contract inside the schema."""
        return require_cents(value, field="estimate_fen")

    @field_validator("payload")
    @classmethod
    def _payload_shape(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Minimal JSON-Schema-style checks that the sibling ticket's schema pins down."""
        allowed = {"problem", "root_cause", "proposal", "expected_benefit", "tags"}
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(f"payload 包含未定义字段：{unknown}")
        if "problem" in value and not isinstance(value["problem"], str):
            raise ValueError("payload.problem 必须为字符串")
        return value


class SopProposalPatch(_Strict):
    """PATCH body: only the fields the state table marks editable are accepted."""

    title: NonEmpty | None = None
    body: ShortText | None = None
    priority: Literal["low", "medium", "high", "urgent"] | None = None
    estimate_fen: Cents | None = None
    template_id: Key | None = None

    @field_validator("estimate_fen")
    @classmethod
    def _cents(cls, value: int | None) -> int | None:
        """Re-assert the integer-cents contract."""
        return None if value is None else require_cents(value, field="estimate_fen")


class SopProposalOut(BaseModel):
    """Serialised SOP proposal."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    org_id: str
    site_id: str
    status: str
    title: str
    template_id: str
    body: str
    priority: str
    estimate_fen: int
    submitter_id: str
    reviewer_id: str | None = None
    decision_note: str | None = None
    target_version_no: int | None = None
    payload: dict[str, Any]
    created_at: datetime
    created_by: str
    updated_at: datetime
    deleted_at: datetime | None = None


# --------------------------------------------------------------------------------------
# 2563 -- Podcast episode
# --------------------------------------------------------------------------------------
class PodcastEpisodeCreate(_Strict):
    """Create body for ``POST /api/podcast-episodes``."""

    title: NonEmpty
    site_id: Key
    summary: ShortText = ""
    audio_url: str | None = Field(default=None, max_length=500)
    guest_id: Key | None = None


class PodcastEpisodePatch(_Strict):
    """PATCH body; only editable in ``draft`` per the transition table."""

    title: NonEmpty | None = None
    summary: ShortText | None = None
    audio_url: str | None = Field(default=None, max_length=500)
    guest_id: Key | None = None
    production_stage: Literal["script", "recorded", "edited", "mastered"] | None = None


class PodcastEpisodeOut(BaseModel):
    """Serialised podcast episode."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    org_id: str
    site_id: str
    status: str
    title: str
    summary: str
    audio_url: str | None = None
    guest_id: str | None = None
    production_stage: str
    scheduled_at: datetime | None = None
    published_at: datetime | None = None
    created_at: datetime
    created_by: str
    updated_at: datetime
    deleted_at: datetime | None = None


# --------------------------------------------------------------------------------------
# 2825 -- Payment plan
# --------------------------------------------------------------------------------------
class PaymentPlanCreate(_Strict):
    """Create body for ``POST /api/payment-plans``; all amounts are integer cents."""

    contract_id: Key
    site_id: Key
    contract_amount_fen: Cents
    period_no: int = Field(strict=True, ge=1)
    amount_due_fen: Cents
    received_fen: Cents = 0
    due_date: date
    status: Literal["pending", "due", "partial", "overdue", "paid", "written_off"] = "pending"

    @field_validator("contract_amount_fen", "amount_due_fen", "received_fen")
    @classmethod
    def _cents(cls, value: int) -> int:
        """Re-assert the integer-cents contract on every amount column."""
        return require_cents(value)

    @model_validator(mode="after")
    def _non_negative(self) -> "PaymentPlanCreate":
        """Receiver and amount must not be negative."""
        for name in ("contract_amount_fen", "amount_due_fen", "received_fen"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} 不得为负数")
        return self


class PaymentPlanPatch(_Strict):
    """PATCH body (due_date / amount_due_fen / received_fen trigger re-derivation)."""

    amount_due_fen: Cents | None = None
    received_fen: Cents | None = None
    due_date: date | None = None

    @field_validator("amount_due_fen", "received_fen")
    @classmethod
    def _cents(cls, value: int | None) -> int | None:
        """Re-assert the integer-cents contract."""
        return None if value is None else require_cents(value)


class PaymentPlanOut(BaseModel):
    """Serialised payment plan (amounts always ``*_fen`` integers)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    org_id: str
    site_id: str
    status: str
    contract_id: str
    contract_amount_fen: int
    period_no: int
    amount_due_fen: int
    received_fen: int
    due_date: datetime
    invoice_status: str
    invoice_no: str | None = None
    invoice_date: datetime | None = None
    written_off_at: datetime | None = None
    created_at: datetime
    created_by: str
    updated_at: datetime
    deleted_at: datetime | None = None


# --------------------------------------------------------------------------------------
# Pagination
# --------------------------------------------------------------------------------------
class PageEnvelope(BaseModel):
    """Paginated list envelope used by ``GET /api/{resource}``."""

    items: list[Any]
    total: int
    page: int
    page_size: int
    has_next: bool
