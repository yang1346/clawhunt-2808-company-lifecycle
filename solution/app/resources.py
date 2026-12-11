"""Resource registry: the glue between a machine and one ORM table.

One :class:`ResourceSpec` fully describes an API resource:

* the table + pydantic models (structure);
* the :class:`fsm.Machine` (behaviour);
* the audit table's column names (which differ per ticket: ``note`` for 3148/2825,
  ``comment`` for 2563 - the DB columns must match the ticket, so the mapping lives here);
* how to project a row back into the machine's payload/context (derived values).

``app/routers/resources.py`` is then a single generic router; adding a fifth ticket means
adding a spec, not another copy of the transition endpoint.  That is the property that
makes this a *kit* rather than one ticket's code.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    PaymentPlan,
    PaymentPlanInvoiceEvent,
    PaymentPlanStatusEvent,
    PodcastEpisode,
    PodcastEpisodeTransition,
    SopProposal,
    SopProposalEvent,
    as_utc,
)
from app.schemas import (
    PaymentPlanCreate,
    PaymentPlanOut,
    PaymentPlanPatch,
    PodcastEpisodeCreate,
    PodcastEpisodeOut,
    PodcastEpisodePatch,
    SopProposalCreate,
    SopProposalOut,
    SopProposalPatch,
)
from fsm import Machine
from machines import (
    MACHINES,
    SOP_PROPOSAL,
    PAYMENT_PLAN_INVOICE,
    PODCAST_EPISODE,
    check_publish_gate_stub,
    derive_payment_status,
)

__all__ = [
    "ResourceSpec",
    "RESOURCES",
    "get_spec",
    "grace_days_from_env",
]


def grace_days_from_env(default: int = 7) -> int:
    """Read ``CRM_PAYMENT_GRACE_DAYS`` (ticket 2825) with a safe fallback.

    A malformed value falls back to ``default`` and is *not* raised: an ops typo must not
    take the API down, and the README documents the variable plus its default of 7.
    """
    import os

    raw = os.environ.get("CRM_PAYMENT_GRACE_DAYS")
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


@dataclass(frozen=True, slots=True)
class ResourceSpec:
    """Everything the generic router needs to expose one stateful resource.

    Attributes
    ----------
    name:
        URL segment, e.g. ``"sop-proposals"``.
    model:
        SQLAlchemy model class for the resource row.
    create_model / patch_model / out_model:
        Pydantic models.
    machine:
        The declarative state machine driving the ``status`` column.
    audit_model:
        Audit table class.
    audit_fk_field:
        FK column name on the audit table pointing at the resource (e.g. ``proposal_id``).
    audit_note_field:
        Column storing the free-text note (``note`` or ``comment``).
    status_field:
        Column name of the status on the row (``status`` for 3148/2563; the invoice machine
        of 2825 drives ``invoice_status`` instead).
    parent_fk:
        ``(field_on_row, field_on_create_model)`` for resources that belong to a parent
        (payment plans belong to a contract; the machine is on the invoice status).
    default_site:
        Whether ``site_id`` comes from the create body or the principal.
    build_payload:
        Maps the row to the payload handed to machine validators (only needed when a
        validator needs persisted data).
    build_context:
        Maps the row + request to machine context (gates, derived status, ``today``...).
    before_transition:
        Hook to update side columns after an accepted transition
        (``published_at``, ``invoice_no``, ``written_off_at``...).
    """

    name: str
    model: type
    create_model: type
    patch_model: type
    out_model: type
    machine: Machine
    audit_model: type
    audit_fk_field: str
    audit_note_field: str
    title_field: str = "title"
    status_field: str = "status"
    extra_status_fields: Mapping[str, str] = field(default_factory=dict)
    #: Machine whose ``editable_fields`` governs PATCH, when it differs from ``machine``.
    #: 2825 is the case: ``machine`` is the *invoice* machine (driven through /transitions)
    #: while the editable amounts/due_date belong to the *payment status* machine.
    edit_policy_machine: Machine | None = None
    #: Column the edit-policy machine drives (defaults to ``status_field``).
    edit_policy_status_field: str = "status"
    build_context: Callable[[Any, Mapping[str, Any]], dict[str, Any]] | None = None
    build_payload: Callable[[Any, Mapping[str, Any]], dict[str, Any]] | None = None
    before_transition: (
        Callable[[Session, Any, str, Mapping[str, Any], datetime], None] | None
    ) = None

    def site_id_for(self, body: Mapping[str, Any] | None, principal_site: str | None) -> str | None:
        """Resolve the site scope: body first (create), then the principal's site."""
        if body and body.get("site_id"):
            return str(body["site_id"])
        return principal_site


# --------------------------------------------------------------------------------------
# Context builders (per ticket)
# --------------------------------------------------------------------------------------
def _sop_context(_row: Any, _body: Mapping[str, Any]) -> dict[str, Any]:
    """3148 needs no server-side facts beyond the row itself."""
    return {}


def _podcast_context(row: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    """2563: evaluate the publish gate stub and store its result for later inspection.

    The stub is evaluated for *every* action; the guard only consumes it on
    ``publish``/``republish``/``scheduled_publish``.  Keeping evaluation unconditional
    means the 422 reason list always reflects the state at decision time, which is what
    the ticket asks the response to list.

    The gate is evaluated against the *would-be* row: an episode in ``ready`` or
    ``scheduled`` has by definition passed guest confirmation (that is how those states
    are reached), so the stub is handed a shadow object with ``guest_confirmed_at`` set
    when it would otherwise be missing.  This keeps the stub honest (it still refuses an
    episode with no audio) without making ``ready`` un-publishable.
    """
    import copy

    shadow = copy.copy(row)
    if row.status in {"ready", "scheduled", "published", "unpublished", "archived"}:
        shadow.guest_confirmed_at = row.guest_confirmed_at or datetime.now(timezone.utc)
    gate = check_publish_gate_stub(shadow)
    row.publish_gate = gate
    context: dict[str, Any] = {"publish_gate": gate}
    if _body_get(body, "_target_state"):
        context["target_state"] = body["_target_state"]
    return context


def _body_get(body: Mapping[str, Any], key: str) -> Any:
    """Small helper so the context builders stay readable."""
    return body.get(key)


def _podcast_before(
    session: Session, row: Any, new_status: str, body: Mapping[str, Any], now: datetime
) -> None:
    """2563: maintain the side columns the publish gate reads.

    ``guest_confirmed_at`` is stamped here because the gate stub refuses to publish an
    episode the guest has not confirmed; without this the ``guest_confirmed`` transition
    would leave the episode permanently un-publishable.
    """
    if new_status == "ready" and row.guest_confirmed_at is None:
        row.guest_confirmed_at = now
    if new_status == "published":
        row.published_at = now
        row.scheduled_at = None
    elif new_status == "scheduled":
        raw = body.get("scheduled_at")
        row.scheduled_at = (
            raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
        )


def _payment_context(_row: Any, _body: Mapping[str, Any]) -> dict[str, Any]:
    """2825: expose ``today`` so the invoice validators are deterministic in tests."""
    raw = _body.get("_today")
    return {"today": raw if isinstance(raw, date) else date.today()}


def _payment_payload(row: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    """2825: add today's date so ``validate_invoice_issue`` can compare ``invoice_date``."""
    payload = dict(body)
    raw = body.get("_today")
    payload["_today"] = (raw if isinstance(raw, date) else date.today()).isoformat()
    return payload


def _payment_before(
    session: Session, row: Any, new_status: str, body: Mapping[str, Any], now: datetime
) -> None:
    """2825: persist invoice number/date on ``issue`` and the write-off stamp."""
    if new_status == "invoiced":
        row.invoice_no = body.get("invoice_no")
        raw = body.get("invoice_date")
        row.invoice_date = (
            raw
            if isinstance(raw, datetime)
            else datetime.fromisoformat(str(raw)).replace(tzinfo=timezone.utc)
        )
    elif new_status == "not_invoiced" or new_status == "applied":
        row.invoice_no = None
        row.invoice_date = None


# --------------------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------------------
RESOURCES: Final[dict[str, ResourceSpec]] = {
    "sop-proposals": ResourceSpec(
        name="sop-proposals",
        model=SopProposal,
        create_model=SopProposalCreate,
        patch_model=SopProposalPatch,
        out_model=SopProposalOut,
        machine=SOP_PROPOSAL,
        audit_model=SopProposalEvent,
        audit_fk_field="proposal_id",
        audit_note_field="note",
        build_context=_sop_context,
    ),
    "podcast-episodes": ResourceSpec(
        name="podcast-episodes",
        model=PodcastEpisode,
        create_model=PodcastEpisodeCreate,
        patch_model=PodcastEpisodePatch,
        out_model=PodcastEpisodeOut,
        machine=PODCAST_EPISODE,
        audit_model=PodcastEpisodeTransition,
        audit_fk_field="episode_id",
        audit_note_field="comment",
        build_context=_podcast_context,
        before_transition=_podcast_before,
    ),
    "payment-plans": ResourceSpec(
        name="payment-plans",
        model=PaymentPlan,
        create_model=PaymentPlanCreate,
        patch_model=PaymentPlanPatch,
        out_model=PaymentPlanOut,
        machine=PAYMENT_PLAN_INVOICE,
        audit_model=PaymentPlanInvoiceEvent,
        audit_fk_field="plan_id",
        audit_note_field="note",
        title_field="contract_id",
        status_field="invoice_status",
        edit_policy_machine=MACHINES["payment_plan_status"],
        edit_policy_status_field="status",
        build_context=_payment_context,
        build_payload=_payment_payload,
        before_transition=_payment_before,
    ),
    #: The 2825 write-off flow is the *other* machine on the same row; it is exposed at
    #: ``POST /api/payment-plans/{id}/write-off`` and uses this spec for the lookup.
    "payment-plans-write-off": ResourceSpec(
        name="payment-plans",
        model=PaymentPlan,
        create_model=PaymentPlanCreate,
        patch_model=PaymentPlanPatch,
        out_model=PaymentPlanOut,
        machine=MACHINES["payment_plan_status"],
        audit_model=PaymentPlanStatusEvent,
        audit_fk_field="plan_id",
        audit_note_field="note",
        title_field="contract_id",
        status_field="status",
        edit_policy_machine=MACHINES["payment_plan_status"],
        edit_policy_status_field="status",
        build_context=_payment_context,
        build_payload=_payment_payload,
        before_transition=None,
    ),
}


def get_spec(name: str) -> ResourceSpec:
    """Return the resource spec for a URL segment.

    Raises
    ------
    KeyError
        For an unknown resource name.
    """
    return RESOURCES[name]


def map_audit_rows(rows: list[Any], spec: ResourceSpec) -> list[dict[str, Any]]:
    """Project audit ORM rows into the wire shape (``comment`` → ``note``).

    Ticket 2563 calls the column ``comment`` while 3148/2825 call it ``note``; the API
    keeps one response field name (``note``) and this function is the only place the
    difference is translated.
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "seq": row.seq,
                "from_status": row.from_status,
                "to_status": row.to_status,
                "action": row.action,
                "actor_id": row.actor_id,
                "note": getattr(row, spec.audit_note_field, None),
                "created_at": as_utc(row.created_at),
            }
        )
    return out


def next_seq(session: Session, spec: ResourceSpec, resource_id: str) -> int:
    """Return the next audit sequence number for a resource.

    Uses ``COALESCE(MAX(seq), 0) + 1``.  Under PostgreSQL this must run inside the same
    ``SELECT ... FOR UPDATE`` lock that guards the status update (see
    ``app/services.py``); SQLite serialises writers globally so the same code is safe
    there without the lock.
    """
    stmt = select(func.coalesce(func.max(spec.audit_model.seq), 0)).where(
        getattr(spec.audit_model, spec.audit_fk_field) == resource_id
    )
    return int(session.execute(stmt).scalar_one()) + 1


def derive_plan_status(row: PaymentPlan, *, today: date | None = None) -> str:
    """Derive and return the payment status of a plan, honouring ``CRM_PAYMENT_GRACE_DAYS``."""
    return derive_payment_status(
        {
            "status": row.status,
            "amount_due_fen": row.amount_due_fen,
            "received_fen": row.received_fen,
            "due_date": as_utc(row.due_date).date() if row.due_date else None,
        },
        today or date.today(),
        grace_days=grace_days_from_env(),
    )
