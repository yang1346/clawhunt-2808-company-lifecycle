"""Service layer: the transaction boundary around the state machine.

Responsibilities, in order of importance:

1. **Lock, decide, persist, audit - atomically.**  ``apply_transition`` opens the decision
   on a row locked with ``SELECT ... FOR UPDATE`` (PostgreSQL), asks the machine, updates
   the status and inserts exactly one audit row in the *same* transaction.  A failure at
   any point rolls the whole thing back, so a status can never move without an event.
2. **Idempotency.**  An ``Idempotency-Key`` that already produced an event on this
   resource is answered from that event (``replayed=True``, no new audit row).  Reusing
   the key with a *different* body is a conflict, not a replay.
3. **Tenant scoping.**  Every query starts from ``org_id`` (and optionally ``site_id``);
   there is no code path that fetches a row by primary key alone.

The audit writer itself lives in :mod:`audit`; this module only decides *when* to call it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.deps import Principal
from app.models import as_utc
from app.resources import ResourceSpec, map_audit_rows, next_seq
from audit import verify_chain
from fsm import (
    Forbidden,
    IllegalTransition,
    InvalidPayload,
    Machine,
    Ok,
    Prerequisite,
    compute_idempotency_fingerprint,
    utcnow,
)
from money import require_cents

__all__ = [
    "NotFound",
    "Conflict",
    "TransitionRejected",
    "apply_transition",
    "create_resource",
    "patch_resource",
    "list_resources",
    "get_resource",
    "soft_delete",
    "list_events",
    "verify_resource_chain",
]


class NotFound(Exception):
    """The row does not exist **or** belongs to another tenant. -> 404.

    Deliberately indistinguishable: returning 403 for another org's row would leak the
    existence of an id, which is a classic multi-tenant information leak.
    """

    def __init__(self, resource: str, resource_id: str) -> None:
        self.resource = resource
        self.resource_id = resource_id
        super().__init__(f"{resource} {resource_id} not found")


class Conflict(Exception):
    """A non-transition conflict (duplicate period, reused idempotency key). -> 409."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


class TransitionRejected(Exception):
    """Wrapper carrying a typed :mod:`fsm` failure out of the service layer.

    The router maps ``outcome.http_status`` onto the HTTP response; keeping the failure
    typed all the way to the edge is what guarantees 409/403/422 are never guessed.
    """

    def __init__(
        self,
        outcome: IllegalTransition | Forbidden | InvalidPayload | Prerequisite,
        *,
        current_status: str,
    ) -> None:
        self.outcome = outcome
        self.current_status = current_status
        self.http_status = outcome.http_status
        self.code = outcome.code
        super().__init__(outcome.message)


# --------------------------------------------------------------------------------------
# Lookup helpers (every one is tenant-scoped)
# --------------------------------------------------------------------------------------
def _base_filter(spec: ResourceSpec, principal: Principal, *, include_deleted: bool = False):
    """Return SQLAlchemy criteria enforcing tenant, site and soft-delete scope."""
    model = spec.model
    criteria = [model.org_id == principal.org_id]
    if principal.site_id:
        criteria.append(model.site_id == principal.site_id)
    if not include_deleted:
        criteria.append(model.deleted_at.is_(None))
    return criteria


def _fetch(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    resource_id: str,
    *,
    for_update: bool = False,
    include_deleted: bool = False,
) -> Any:
    """Load one row inside the caller's tenant scope, optionally locking it.

    ``with_for_update()`` is a no-op on SQLite (documented limitation); on PostgreSQL it
    serialises two concurrent ``publish`` calls so the second one re-reads the *new*
    status and fails as an illegal transition instead of double-publishing.
    """
    stmt = (
        select(spec.model)
        .where(spec.model.id == resource_id)
        .where(*_base_filter(spec, principal, include_deleted=include_deleted))
    )
    if for_update and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    try:
        row = session.execute(stmt).scalar_one_or_none()
    except (ValueError, StatementError) as exc:
        # ``UUIDType`` validates on bind, so "/api/x/not-a-uuid" raises here.  A malformed
        # id is *not found*, never a 500 - and never a hint that another format would work.
        raise NotFound(spec.name, resource_id) from exc
    if row is None:
        raise NotFound(spec.name, resource_id)
    return row


def get_resource(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> Any:
    """Fetch a resource row for the caller's tenant (``404`` if absent or foreign)."""
    return _fetch(session, spec, principal, resource_id)


# --------------------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------------------
def create_resource(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    body: Mapping[str, Any],
) -> Any:
    """Insert a new resource row in ``spec.machine.initial_state``.

    ``org_id`` comes from the principal, never from the body (``extra="forbid"`` on the
    pydantic model turns a body-supplied ``org_id`` into a 422).
    """
    data = dict(body)
    site_id = spec.site_id_for(data, principal.site_id)
    if not site_id:
        raise Conflict(
            "TENANT_SITE_REQUIRED",
            "site_id 必须由请求体或 X-Site-Id 头提供",
            {"field": "site_id"},
        )
    data.pop("site_id", None)
    _assert_no_float_values(data)

    model = spec.model
    row = model(
        org_id=principal.org_id,
        site_id=site_id,
        created_by=principal.actor_id,
        **data,
    )
    # The machine owns ``spec.status_field``.  2825 carries a second status column
    # (``status``, derived) besides the machine's ``invoice_status``; both are NOT NULL, so
    # both get a value before the flush - the derived one is recomputed below.
    setattr(row, spec.status_field, spec.machine.initial_state)
    if getattr(row, "status", None) is None:
        setattr(row, "status", "pending")
    _coerce_datetimes(row, data)
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:  # unique (contract_id, period_no) and friends
        session.rollback()
        raise Conflict(
            "UNIQUE_CONSTRAINT",
            "违反唯一约束",
            {"error": str(exc.orig).splitlines()[0]},
        ) from exc
    # 2825: a plan's status is *derived* from its amounts rather than supplied by the
    # caller, so it is computed once on creation and maintained on every edit after that.
    # NB: ``spec`` here is the *invoice* machine (its ``status_field`` is ``invoice_status``);
    # the derived payment status is owned by the ``payment-plans-write-off`` spec, which
    # points at the same table with ``status_field="status"``.
    if spec.name == "payment-plans":
        from app.resources import RESOURCES

        _rederive_payment_status(
            session,
            RESOURCES["payment-plans-write-off"],
            row,
            principal,
            now=as_utc(row.created_at) or utcnow(),
        )
        session.flush()
    return row


def patch_resource(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    resource_id: str,
    body: Mapping[str, Any],
) -> Any:
    """Update the fields the machine allows **in the row's current state**.

    The editable set is not hard-coded here: it is ``machine.editable_fields(status)``,
    derived from the ``editable_fields`` declared on the outgoing transitions.  That is
    exactly the ticket sentence 「仅 draft 与 needs_revision 可改」 expressed as data.
    """
    row = _fetch(session, spec, principal, resource_id, for_update=True)
    policy = spec.edit_policy_machine or spec.machine
    # The policy machine may own a *different* status column (2825: edit rules come from
    # the payment-status machine, whose column is ``status``, while the route is the
    # invoice spec reading ``invoice_status``).
    editable_state = getattr(row, spec.edit_policy_status_field)
    status = getattr(row, spec.status_field)
    editable = policy.editable_fields(editable_state)
    data = {k: v for k, v in body.items() if v is not None}
    if not data:
        return row
    blocked = sorted(set(data) - set(editable))
    if blocked:
        raise TransitionRejected(
            InvalidPayload(
                action="patch",
                errors=tuple(
                    f"状态 {status} 下字段 {f} 不可修改" for f in blocked
                ),
            ),
            current_status=status,
        )
    _assert_no_float_values(data)
    for key, value in data.items():
        setattr(row, key, value)
    row.updated_at = utcnow()
    # 2825: 「每次到账登记、修改 due_date 后立即调用」 - every edit of an amount or the due date
    # re-derives the payment status immediately, through the same declared table.
    # The derived status lives on the ``payment-plans-write-off`` spec (status_field
    # ``status``), not on the invoice spec this route was reached through.
    if spec.name == "payment-plans" and {"amount_due_fen", "received_fen", "due_date"} & set(data):
        from app.resources import RESOURCES

        _rederive_payment_status(
            session, RESOURCES["payment-plans-write-off"], row, principal, now=row.updated_at
        )
    session.flush()
    return row


def _rederive_payment_status(
    session: Session,
    spec: ResourceSpec,
    row: Any,
    principal: Principal,
    *,
    now: datetime,
) -> str:
    """Re-derive ``status`` of a payment plan and record an audit event when it changes.

    Ticket 2825 states the derived status is recomputed on every receipt registration and
    on every ``due_date`` edit, and that the daily batch job calls the *same* function.
    Routing it through the machine's declared ``rederive`` edge means:
    the destination set is documented in the transition table, and each real status change
    produces its own audit event (from_status != to_status counts as a transition).

    A no-op derivation (status unchanged) writes **no** row: otherwise every trivial edit
    would bloat the audit log with events that explain nothing.
    """
    from app.resources import derive_plan_status

    current = getattr(row, spec.status_field)
    target = derive_plan_status(row, today=now.date())
    if target == current:
        return current

    ctx: dict[str, Any] = {"target_state": target, "today": now.date()}
    outcome = spec.machine.attempt(
        current,
        "rederive",
        principal.roles,
        {},
        ctx,
        note=f"由 derive_payment_status 派生：{current} -> {target}",
        actor_id=principal.actor_id,
        internal=True,
        now=now,
    )
    if isinstance(outcome, Ok):
        setattr(row, spec.status_field, outcome.new_state)
        seq = next_seq(session, spec, str(row.id))
        event = spec.audit_model(
            **{
                spec.audit_fk_field: str(row.id),
                "seq": seq,
                "from_status": outcome.event.from_status,
                "to_status": outcome.event.to_status,
                "action": outcome.event.action,
                "actor_id": outcome.event.actor_id,
                spec.audit_note_field: outcome.event.note,
                "created_at": now,
            }
        )
        session.add(event)
    return target


def soft_delete(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> Any:
    """Soft delete a row (``deleted_at`` stamped, never ``DELETE``), tenant-scoped."""
    row = _fetch(session, spec, principal, resource_id, for_update=True)
    if row.deleted_at is None:
        row.deleted_at = utcnow()
        row.updated_at = utcnow()
        session.flush()
    return row


def list_resources(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    *,
    status: str | None = None,
    site_id: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[Any], int]:
    """Paginated, tenant-scoped listing excluding soft-deleted rows.

    ``site_id`` from the query string can only *narrow* the caller's scope: a principal
    restricted to site A asking for site B gets an empty page, never site B's rows.
    """
    criteria = list(_base_filter(spec, principal))
    status_col = getattr(spec.model, spec.status_field)
    if status:
        criteria.append(status_col == status)
    if site_id:
        criteria.append(spec.model.site_id == site_id)

    total = session.execute(
        select(func.count()).select_from(spec.model).where(*criteria)
    ).scalar_one()
    rows = list(
        session.execute(
            select(spec.model)
            .where(*criteria)
            .order_by(spec.model.created_at.desc(), spec.model.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).scalars()
    )
    return rows, int(total)


# --------------------------------------------------------------------------------------
# Audit access
# --------------------------------------------------------------------------------------
def list_events(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> list[dict[str, Any]]:
    """Return the audit trail of one resource, validating the tenant first."""
    _fetch(session, spec, principal, resource_id)  # raises NotFound for foreign ids
    rows = list(
        session.execute(
            select(spec.audit_model)
            .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
            .order_by(spec.audit_model.seq)
        ).scalars()
    )
    return map_audit_rows(rows, spec)


def verify_resource_chain(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> list[str]:
    """Run :func:`audit.verify_chain` against the persisted trail of one resource.

    Raises
    ------
    audit.AuditChainError
        If the row's status is not explained by its events.
    """
    row = _fetch(session, spec, principal, resource_id)
    events = session.execute(
        select(spec.audit_model)
        .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
        .order_by(spec.audit_model.seq)
    ).scalars()
    payload = []
    for ev in events:
        payload.append(
            {
                "resource_id": str(getattr(ev, spec.audit_fk_field)),
                "seq": ev.seq,
                "action": ev.action,
                "from_status": ev.from_status,
                "to_status": ev.to_status,
                "actor_id": ev.actor_id,
                "note": getattr(ev, spec.audit_note_field, None),
                "created_at": as_utc(ev.created_at),
            }
        )
    return verify_chain(
        payload,
        resource_id=str(resource_id),
        initial_status=spec.machine.initial_state,
        current_status=getattr(row, spec.status_field),
    )


# --------------------------------------------------------------------------------------
# The transition itself
# --------------------------------------------------------------------------------------
def apply_transition(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    resource_id: str,
    *,
    action: str,
    body: Mapping[str, Any] | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
    internal: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply one transition and write exactly one audit event.

    Parameters
    ----------
    session:
        Caller-owned session; the function flushes but **does not commit**.  The router
        wraps it in :func:`app.db.session_scope` so status + event commit together.
    spec:
        Resource under change.
    principal:
        Authenticated caller (roles drive the 403 path).
    resource_id:
        Row id, looked up inside the caller's tenant scope.
    action:
        Machine action name.
    body:
        Machine payload (validated by pydantic already).
    note:
        Audit note; defaults to ``body["note"]``.
    idempotency_key:
        ``Idempotency-Key`` header.  Missing means "not idempotent" - the caller may
        double-apply, which is the documented, standard behaviour.
    internal:
        ``True`` for in-process callers allowed to fire ``internal_only`` actions.
    now:
        Injectable clock.

    Returns
    -------
    dict
        Wire-ready payload: ``id``, ``status``, ``action``, ``from_status``,
        ``to_status``, ``replayed``, ``event``, ``reasons``.

    Raises
    ------
    NotFound
        Row absent or in another tenant.
    TransitionRejected
        Typed machine failure (409/403/422).
    Conflict
        Idempotency key reused with a different body.
    """
    body = dict(body or {})
    now = now or utcnow()
    # ``_today`` / ``_now`` / ``_target_state`` are test/worker hooks, not user input, and
    # are stripped before the fingerprint so they cannot change idempotency identity.
    hooks = {k: v for k, v in body.items() if k.startswith("_")}
    clean = {k: v for k, v in body.items() if not k.startswith("_")}
    fingerprint = compute_idempotency_fingerprint(action, clean)

    row = _fetch(session, spec, principal, resource_id, for_update=True)

    # -- idempotent replay ---------------------------------------------------------
    if idempotency_key:
        prior = session.execute(
            select(spec.audit_model)
            .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
            .where(spec.audit_model.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if prior is not None:
            prior_fp = getattr(prior, "request_fingerprint", None) or prior.action
            if prior_fp != fingerprint and getattr(prior, "request_fingerprint", None):
                raise Conflict(
                    "IDEMPOTENCY_KEY_REUSED",
                    "同一幂等键被用于不同的请求体",
                    {"idempotency_key": idempotency_key, "action": action},
                )
            # Even without a stored fingerprint, a key bound to another action is a reuse.
            if prior.action != action:
                raise Conflict(
                    "IDEMPOTENCY_KEY_REUSED",
                    "同一幂等键被用于不同的动作",
                    {
                        "idempotency_key": idempotency_key,
                        "original_action": prior.action,
                        "action": action,
                    },
                )
            return {
                "id": str(row.id),
                "status": getattr(row, spec.status_field),
                "action": prior.action,
                "from_status": prior.from_status,
                "to_status": prior.to_status,
                "replayed": True,
                "event": map_audit_rows([prior], spec)[0],
                "reasons": [],
            }

    current = getattr(row, spec.status_field)

    payload = dict(clean)
    if spec.build_payload is not None:
        payload = spec.build_payload(row, {**clean, **hooks})
    context: dict[str, Any] = {"today": date.today(), "now": now}
    if spec.build_context is not None:
        context.update(
            {
                k: v
                for k, v in spec.build_context(row, {**clean, **hooks}).items()
                if v is not None
            }
        )
    context.update({k: v for k, v in hooks.items() if k in {"_now", "_today", "_target_state"}})

    _assert_no_float_values(payload)

    outcome = spec.machine.attempt(
        current,
        action,
        principal.roles,
        payload,
        context,
        note=note if note is not None else clean.get("note") or clean.get("reason"),
        actor_id=principal.actor_id,
        idempotency_key=idempotency_key,
        internal=internal,
        now=now,
    )

    if not isinstance(outcome, Ok):
        raise TransitionRejected(outcome, current_status=current)

    # -- persist status + side columns ---------------------------------------------
    new_status = outcome.new_state
    setattr(row, spec.status_field, new_status)
    row.updated_at = now
    if spec.before_transition is not None:
        spec.before_transition(session, row, new_status, clean, now)

    # -- persist exactly one audit event -------------------------------------------
    seq = next_seq(session, spec, str(resource_id))
    event_kwargs: dict[str, Any] = {
        spec.audit_fk_field: str(resource_id),
        "seq": seq,
        "from_status": outcome.event.from_status,
        "to_status": outcome.event.to_status,
        "action": outcome.event.action,
        "actor_id": outcome.event.actor_id,
        spec.audit_note_field: outcome.event.note,
        "idempotency_key": idempotency_key,
        "created_at": now,
    }
    event = spec.audit_model(**event_kwargs)
    if hasattr(spec.audit_model, "request_fingerprint"):
        event.request_fingerprint = fingerprint
    session.add(event)
    session.flush()

    return {
        "id": str(row.id),
        "status": new_status,
        "action": outcome.event.action,
        "from_status": outcome.event.from_status,
        "to_status": outcome.event.to_status,
        "replayed": False,
        "event": map_audit_rows([event], spec)[0],
        "reasons": list(outcome.event.context.get("reasons", [])) if outcome.event.context else [],
    }


# --------------------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------------------
def _assert_no_float_values(data: Mapping[str, Any]) -> None:
    """Refuse floats in any money field before they reach the database.

    The pydantic models already declare amounts as strict ``int``; this is the second line
    of defence for internal callers that bypass the HTTP layer.
    """
    for key, value in data.items():
        if key.endswith("_fen"):
            require_cents(value, field=key)


def _coerce_datetimes(row: Any, data: Mapping[str, Any]) -> None:
    """Attach UTC to naive datetimes so SQLite and PostgreSQL agree."""
    for key in ("due_date",):
        value = getattr(row, key, None)
        if isinstance(value, datetime) and value.tzinfo is None:
            setattr(row, key, value.replace(tzinfo=timezone.utc))


def coerce_date_range(values: Sequence[Any]) -> list[date]:
    """Normalise a sequence of dates (helper used by tests and the SLA snapshot job)."""
    out: list[date] = []
    for value in values:
        if isinstance(value, datetime):
            out.append(as_utc(value).date())
        elif isinstance(value, date):
            out.append(value)
        else:
            out.append(date.fromisoformat(str(value)))
    return out


def _machine_of(machine_name: str) -> Machine:
    """Reach the catalogue by name (used by the ``/api/machines`` documentation route)."""
    from machines import get_machine

    return get_machine(machine_name)
