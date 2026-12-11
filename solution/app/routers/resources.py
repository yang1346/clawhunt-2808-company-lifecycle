"""Generic FastAPI router driven by :class:`app.resources.ResourceSpec`.

One implementation serves every stateful resource in the kit:

===============================  ==========================================
Route                            Behaviour
===============================  ==========================================
``POST /api/{resource}``         create in ``machine.initial_state``      -> 201
``GET /api/{resource}``          list with ``status``/``site_id``/paging  -> 200
``GET /api/{resource}/{id}``     fetch one row (tenant-scoped)            -> 200 / 404
``PATCH /api/{resource}/{id}``   edit fields legal in the current state   -> 200 / 422
``DELETE /api/{resource}/{id}``  soft delete                              -> 204
``POST /api/{resource}/{id}/transitions``  fire an action                 -> 200 / 403 / 409 / 422
``GET /api/{resource}/{id}/events``        audit trail                  -> 200
===============================  ==========================================

HTTP mapping (the acceptance criteria this kit exists for)
----------------------------------------------------------
* illegal transition  -> **409** (body carries ``current_status`` and ``allowed_actions``);
* wrong role          -> **403**;
* payload/JSON-Schema -> **422** (structural via pydantic, semantic via machine validators);
* cross-tenant id     -> **404** (never 403 - that would leak existence).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.deps import CurrentUser
from app.models import as_utc
from app.resources import ResourceSpec, get_spec
from app.schemas import AuditEventOut, TransitionRequest, TransitionResponse
from app.services import (
    Conflict,
    NotFound,
    TransitionRejected,
    apply_transition,
    create_resource,
    get_resource,
    list_events,
    list_resources,
    patch_resource,
    soft_delete,
)

__all__ = ["router", "get_session", "install_session_factory"]


# --------------------------------------------------------------------------------------
# Session dependency
# --------------------------------------------------------------------------------------
_SESSION_FACTORY: Any = None


def install_session_factory(factory: Any) -> None:
    """Install the process-wide session factory.

    ``app/main.py`` calls this at import with the factory from ``STATEMACHINE_DATABASE_URL``;
    ``tests/conftest.py`` calls it again with the test database so the very same app object
    runs against SQLite with no monkeypatching of the routers.
    """
    global _SESSION_FACTORY
    _SESSION_FACTORY = factory


def get_session() -> Iterator[Session]:
    """Yield a session and commit on success / roll back on failure.

    This is the transaction boundary: a transition's ``UPDATE`` and its audit ``INSERT``
    are committed together, so a crash can never leave a status change without an event.
    """
    if _SESSION_FACTORY is None:  # pragma: no cover - main always installs first
        raise RuntimeError("session factory not installed; call install_session_factory()")
    session: Session = _SESSION_FACTORY()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


SessionDep = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/api", tags=["resources"])


# --------------------------------------------------------------------------------------
# Error translation
# --------------------------------------------------------------------------------------
def _rejection_to_http(exc: TransitionRejected) -> HTTPException:
    """Translate a typed machine failure into the documented HTTP status."""
    outcome = exc.outcome
    detail: dict[str, Any] = {
        "code": exc.code,
        "message": outcome.message,
        "current_status": exc.current_status,
    }
    if hasattr(outcome, "allowed_actions"):
        detail["allowed_actions"] = list(outcome.allowed_actions)  # type: ignore[attr-defined]
    if hasattr(outcome, "required_roles"):
        detail["required_roles"] = list(outcome.required_roles)  # type: ignore[attr-defined]
        detail["actor_roles"] = list(outcome.actor_roles)  # type: ignore[attr-defined]
    if hasattr(outcome, "errors"):
        detail["errors"] = list(outcome.errors)  # type: ignore[attr-defined]
    if hasattr(outcome, "reasons"):
        detail["reasons"] = list(outcome.reasons)  # type: ignore[attr-defined]
    if hasattr(outcome, "details") and outcome.details:  # type: ignore[attr-defined]
        detail["details"] = dict(outcome.details)  # type: ignore[attr-defined]
    return HTTPException(status_code=exc.http_status, detail=detail)


def _get_spec_or_404(resource: str) -> ResourceSpec:
    """Resolve ``{resource}`` to a spec, or 404 for an unknown segment."""
    from app.resources import RESOURCES

    spec = RESOURCES.get(resource)
    if spec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "RESOURCE_NOT_FOUND", "message": f"未知资源 {resource!r}"},
        )
    return spec


def _to_wire(spec: ResourceSpec, row: Any) -> dict[str, Any]:
    """Serialise a row, normalising datetimes to UTC-aware values.

    SQLite returns naive datetimes; PostgreSQL returns aware ones.  Normalising here makes
    the JSON identical on both backends (``...+00:00``), which is exactly what the tests
    assert.
    """
    data = spec.out_model.model_validate(row).model_dump()
    for key in _DATETIME_FIELDS:
        value = data.get(key)
        if isinstance(value, datetime_types):
            data[key] = as_utc(value)
    return data


_DATETIME_FIELDS: tuple[str, ...] = (
    "created_at",
    "updated_at",
    "deleted_at",
    "due_date",
    "scheduled_at",
    "published_at",
    "invoice_date",
    "written_off_at",
)
datetime_types = (datetime, date)


# --------------------------------------------------------------------------------------
# CRUD routes
# --------------------------------------------------------------------------------------

# --------------------------------------------------------------------------------------
# Dedicated routes (must be registered BEFORE the generic /{resource}/... routes,
# otherwise ``POST /api/payment-plans/{id}`` would swallow them via /api/{resource}/{id})
# --------------------------------------------------------------------------------------
@router.post("/payment-plans/{resource_id}/write-off", response_model=TransitionResponse)
def write_off(
    resource_id: str,
    body: dict[str, Any],
    principal: CurrentUser,
    session: SessionDep,
) -> dict[str, Any]:
    """Write off an overdue payment plan (ticket 2825).

    Dedicated route because the ticket fixes its path and body (``{reason}``) even though
    the transition itself is just ``write_off`` on the ``payment_plan_status`` machine.
    Only ``overdue`` may be written off (409 otherwise); the ``finance`` role is required
    (403 otherwise); ``reason`` is mandatory (422 otherwise).
    """
    from app.resources import RESOURCES
    from app.schemas import TransitionRequest

    spec = get_spec("payment-plans-write-off")
    try:
        request = TransitionRequest.model_validate({"action": "write_off", **body})
    except Exception as exc:  # pydantic.ValidationError
        from app.errors import raise_validation

        raise_validation(exc, source="write_off")
    try:
        result = apply_transition(
            session,
            spec,
            principal,
            resource_id,
            action="write_off",
            body=request.machine_payload(),
            note=request.note,
        )
    except NotFound as exc:
        raise _not_found(exc) from exc
    except TransitionRejected as exc:
        raise _rejection_to_http(exc) from exc
    except Conflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message, "details": exc.details},
        ) from exc
    return result

@router.post("/{resource}", status_code=status.HTTP_201_CREATED, response_model=None)
def create(
    resource: str,
    principal: CurrentUser,
    session: SessionDep,
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """Create a resource in its machine's initial state.

    The body is validated by the resource's pydantic model *inside* the handler so that
    ``extra="forbid"`` and the strict integer-cents fields produce a uniform 422 envelope
    (see :func:`app.errors.validation_handler`).
    """
    from app.errors import raise_validation

    spec = _get_spec_or_404(resource)
    try:
        model = spec.create_model.model_validate(body)
    except Exception as exc:  # pydantic.ValidationError
        raise_validation(exc, source="create")
    try:
        row = create_resource(session, spec, principal, model.model_dump())
    except Conflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message, "details": exc.details},
        ) from exc
    return _to_wire(spec, row)


@router.get("/{resource}", response_model=None)
def list_(
    resource: str,
    principal: CurrentUser,
    session: SessionDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    site_id: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """List resources with ``status`` / ``site_id`` filters and pagination."""
    spec = _get_spec_or_404(resource)
    rows, total = list_resources(
        session,
        spec,
        principal,
        status=status_filter,
        site_id=site_id,
        page=page,
        page_size=page_size,
    )
    return {
        "items": [_to_wire(spec, r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": page * page_size < total,
    }


@router.get("/{resource}/{resource_id}", response_model=None)
def get_one(
    resource: str, resource_id: str, principal: CurrentUser, session: SessionDep
) -> dict[str, Any]:
    """Fetch one resource inside the caller's tenant scope."""
    spec = _get_spec_or_404(resource)
    try:
        row = get_resource(session, spec, principal, resource_id)
    except NotFound as exc:
        raise _not_found(exc) from exc
    return _to_wire(spec, row)


@router.patch("/{resource}/{resource_id}", response_model=None)
def patch(
    resource: str,
    resource_id: str,
    principal: CurrentUser,
    session: SessionDep,
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """Edit fields that are legal in the row's current state (422 otherwise)."""
    from app.errors import raise_validation

    spec = _get_spec_or_404(resource)
    try:
        model = spec.patch_model.model_validate(body)
    except Exception as exc:
        raise_validation(exc, source="patch")
    try:
        row = patch_resource(session, spec, principal, resource_id, model.model_dump())
    except NotFound as exc:
        raise _not_found(exc) from exc
    except TransitionRejected as exc:
        raise _rejection_to_http(exc) from exc
    return _to_wire(spec, row)


@router.delete("/{resource}/{resource_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete(
    resource: str, resource_id: str, principal: CurrentUser, session: SessionDep
) -> Response:
    """Soft delete: stamps ``deleted_at`` and hides the row from every query."""
    spec = _get_spec_or_404(resource)
    try:
        soft_delete(session, spec, principal, resource_id)
    except NotFound as exc:
        raise _not_found(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------------------
# Transition route
# --------------------------------------------------------------------------------------
@router.post("/{resource}/{resource_id}/transitions", response_model=TransitionResponse)
def transition(
    resource: str,
    resource_id: str,
    body: TransitionRequest,
    principal: CurrentUser,
    session: SessionDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """Fire a state-machine action.

    Status codes are the acceptance criteria of the target tickets:

    * ``200`` - accepted (or an idempotent replay, ``replayed: true``);
    * ``403`` - actor lacks the required role, or the action is internal-only;
    * ``409`` - the action is not legal from the current status (body has
      ``current_status`` + ``allowed_actions``) or an idempotency key was reused;
    * ``422`` - payload/semantic validation failed (body has ``errors`` or ``reasons``);
    * ``404`` - unknown resource id or another tenant's row.
    """
    spec = _get_spec_or_404(resource)
    payload = body.machine_payload()
    try:
        result = apply_transition(
            session,
            spec,
            principal,
            resource_id,
            action=body.action,
            body=payload,
            note=body.note,
            idempotency_key=idempotency_key,
        )
    except NotFound as exc:
        raise _not_found(exc) from exc
    except TransitionRejected as exc:
        raise _rejection_to_http(exc) from exc
    except Conflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message, "details": exc.details},
        ) from exc
    return result


@router.get("/{resource}/{resource_id}/events", response_model=list[AuditEventOut])
def events(
    resource: str, resource_id: str, principal: CurrentUser, session: SessionDep
) -> list[dict[str, Any]]:
    """Return the audit trail of one resource, oldest first."""
    spec = _get_spec_or_404(resource)
    try:
        return list_events(session, spec, principal, resource_id)
    except NotFound as exc:
        raise _not_found(exc) from exc




# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def _not_found(exc: NotFound) -> HTTPException:
    """Uniform 404 that never reveals whether the row exists in another tenant."""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={
            "code": "RESOURCE_NOT_FOUND",
            "message": f"{exc.resource} 不存在或不属于当前组织",
            "resource_id": exc.resource_id,
        },
    )
