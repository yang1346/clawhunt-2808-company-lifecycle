"""Audit-trail writer and chain verifier.

The acceptance criterion shared by tickets 3148 / 2563 / 2825 is literal:

    「每次流转后 sop_proposal_event 新增一条记录，from_status 与 to_status 正确」

so this module guarantees three things:

1. **exactly one event per accepted transition** - :func:`record_event` is only ever
   called from the service layer with an :class:`fsm.EventDraft`, and
   :class:`AuditSink` counts what it wrote so tests can assert ``n_transitions ==
   n_events``;
2. **the row's status and its event are written in the same transaction** - the caller
   owns the transaction; this module never commits;
3. **verifiability** - :func:`verify_chain` replays the event stream for a resource and
   proves that every status the row ever held is explained by an event, and that the
   final event's ``to_status`` matches the row's persisted ``status``.

``verify_chain`` therefore catches the two realistic failure modes:

* a status change written without an event (``orphan status change``);
* an event whose ``from_status`` does not match the status left by the previous event
  (``broken chain``);

plus corruption of the sequence itself (duplicate ``seq``, events for another resource,
naive timestamps).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final, Protocol, runtime_checkable

from fsm import EventDraft

__all__ = [
    "AuditEventRow",
    "TransitionEventLike",
    "AuditChainError",
    "verify_chain",
    "record_event",
    "AuditSink",
    "build_event",
]


class AuditChainError(AssertionError):
    """Raised when the audit chain does not explain the resource's state history.

    Subclasses ``AssertionError`` because it is always surfaced by a test assertion or a
    startup self-check, never used for request handling.
    """


@runtime_checkable
class TransitionEventLike(Protocol):
    """Structural type of an audit event row (satisfied by the ORM model).

    Declaring the protocol keeps :func:`verify_chain` usable against the SQLAlchemy model,
    a plain dataclass, or a dict-like test double without importing SQLAlchemy here.
    """

    action: str
    from_status: str
    to_status: str
    actor_id: str
    note: str | None
    created_at: datetime
    seq: int


@dataclass(frozen=True, slots=True)
class AuditEventRow:
    """In-memory audit event row.

    Mirrors the ``*_events`` tables exactly (``seq`` is the monotonic per-resource
    sequence number used by :func:`verify_chain`).  Used by unit tests that do not need a
    database and by :class:`AuditSink` when running without persistence.
    """

    resource_id: str
    action: str
    from_status: str
    to_status: str
    actor_id: str
    note: str | None
    created_at: datetime
    seq: int
    idempotency_key: str | None = None
    org_id: str | None = None
    site_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "resource_id": self.resource_id,
            "action": self.action,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "actor_id": self.actor_id,
            "note": self.note,
            "created_at": self.created_at.isoformat(),
            "seq": self.seq,
            "idempotency_key": self.idempotency_key,
            "org_id": self.org_id,
            "site_id": self.site_id,
        }


def _field(obj: Any, name: str) -> Any:
    """Read ``name`` from a mapping-like or attribute-like event."""
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name)


def _normalise_dt(value: Any, *, label: str) -> datetime:
    """Coerce a timestamp to timezone-aware UTC, rejecting naive values."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AuditChainError(f"{label}: unparseable timestamp {value!r}") from exc
    if not isinstance(value, datetime):
        raise AuditChainError(f"{label}: timestamp must be datetime, got {type(value).__name__}")
    if value.tzinfo is None:
        # A naive timestamp means the writer dropped the timezone; PostgreSQL would have
        # kept it, so this is a genuine data-integrity problem, not a display detail.
        raise AuditChainError(
            f"{label}: naive timestamp {value.isoformat()} - audit timestamps must be "
            "timezone-aware UTC"
        )
    return value.astimezone(timezone.utc)


def verify_chain(
    events: Iterable[TransitionEventLike | Mapping[str, Any]],
    *,
    resource_id: Any | None = None,
    initial_status: str | None = None,
    current_status: str | None = None,
    expected_first_from: str | None = None,
) -> list[str]:
    """Assert that the audit events explain every status the resource ever held.

    Parameters
    ----------
    events:
        Iterable of audit events (ORM rows, :class:`AuditEventRow` or mappings).  Order is
        irrelevant - the function sorts by ``seq`` - but ``seq`` must be unique.
    resource_id:
        When supplied, every event must carry this ``resource_id``; catches queries that
        forgot their tenant/resource filter.
    initial_status:
        Status of the row at creation.  Defaults to ``expected_first_from``.
    current_status:
        Status persisted on the row *now*.  Must equal the last event's ``to_status``;
        catches a status write that skipped the audit writer.
    expected_first_from:
        Alias for ``initial_status`` kept for readability at call sites.

    Returns
    -------
    list[str]
        The status history replayed from the events, starting with the initial status and
        ending with the current status (useful for debugging output in tests).

    Raises
    ------
    AuditChainError
        With a message that names the exact problem, e.g.
        ``event seq=3: from_status 'rejected' != previous to_status 'accepted'
        (orphan status change)``.

    Examples
    --------
    >>> from datetime import datetime, timezone
    >>> t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    >>> ev = {"resource_id": "r1", "seq": 1, "action": "submit", "from_status": "draft",
    ...       "to_status": "submitted", "actor_id": "u1", "note": None, "created_at": t}
    >>> verify_chain([ev], resource_id="r1", initial_status="draft",
    ...              current_status="submitted")
    ['draft', 'submitted']
    >>> verify_chain([ev], resource_id="r1", initial_status="draft",
    ...              current_status="accepted")
    Traceback (most recent call last):
    ...
    audit.AuditChainError: row status 'accepted' != last event to_status 'submitted' (status change without a matching audit event)
    >>> orphan = dict(ev, seq=2, action="withdraw", from_status="rejected",
    ...               to_status="withdrawn")
    >>> verify_chain([ev, orphan], resource_id="r1", initial_status="draft")
    Traceback (most recent call last):
    ...
    audit.AuditChainError: event seq=2: from_status 'rejected' != previous to_status 'submitted' (orphan status change)
    """
    if initial_status is None:
        initial_status = expected_first_from

    rows = list(events)
    if not rows:
        if current_status is not None and current_status != initial_status:
            raise AuditChainError(
                f"no audit events but status changed from {initial_status!r} to "
                f"{current_status!r} (orphan status change)"
            )
        return [initial_status] if initial_status is not None else []

    seen_seq: dict[int, int] = {}
    for idx, raw in enumerate(rows):
        seq = _field(raw, "seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise AuditChainError(f"event #{idx}: seq must be int, got {seq!r}")
        if seq in seen_seq:
            raise AuditChainError(f"duplicate event seq={seq} (events #{seen_seq[seq]} and #{idx})")
        seen_seq[seq] = idx

    ordered = sorted(rows, key=lambda r: _field(r, "seq"))

    history: list[str] = []
    expected_from: str | None = initial_status
    if initial_status is not None:
        history.append(initial_status)
    prev_ts: datetime | None = None

    for row in ordered:
        seq = _field(row, "seq")
        label = f"event seq={seq}"
        rid = _field(row, "resource_id")
        if resource_id is not None and rid is not None and str(rid) != str(resource_id):
            raise AuditChainError(
                f"{label}: belongs to resource {rid!r}, expected {resource_id!r}"
            )
        for required in ("action", "from_status", "to_status", "actor_id"):
            value = _field(row, required)
            if not isinstance(value, str) or not value:
                raise AuditChainError(f"{label}: field {required!r} must be a non-empty string")
        note = _field(row, "note")
        if note is not None and not isinstance(note, str):
            raise AuditChainError(f"{label}: note must be str or None")

        ts = _normalise_dt(_field(row, "created_at"), label=label)
        if prev_ts is not None and ts < prev_ts:
            raise AuditChainError(
                f"{label}: created_at {ts.isoformat()} precedes the previous event "
                f"{prev_ts.isoformat()} (clock moved backwards)"
            )
        prev_ts = ts

        from_status = _field(row, "from_status")
        to_status = _field(row, "to_status")
        if expected_from is not None and from_status != expected_from:
            raise AuditChainError(
                f"{label}: from_status {from_status!r} != previous to_status "
                f"{expected_from!r} (orphan status change)"
            )
        if from_status == to_status:
            # Re-derivation edges are allowed to be no-ops, but they must not silently
            # rewrite history: the same status pair must be recorded as an explicit
            # "state unchanged" action, and only for the documented actions.
            action = _field(row, "action")
            if action not in {"rederive", "stage_change", "noop"}:
                raise AuditChainError(
                    f"{label}: action {action!r} records a no-op transition "
                    f"{from_status!r} -> {from_status!r}"
                )
        history.append(to_status)
        expected_from = to_status

    if initial_status is None:
        history.insert(0, _field(ordered[0], "from_status"))

    if current_status is not None:
        last = _field(ordered[-1], "to_status")
        if last != current_status:
            raise AuditChainError(
                f"row status {current_status!r} != last event to_status {last!r} "
                "(status change without a matching audit event)"
            )
    return history


def record_event(
    *,
    seq: int,
    action: str,
    from_status: str,
    to_status: str,
    actor_id: str,
    note: str | None,
    created_at: datetime,
    resource_id: Any,
    org_id: Any | None = None,
    site_id: Any | None = None,
    idempotency_key: str | None = None,
) -> AuditEventRow:
    """Build one :class:`AuditEventRow`.

    Deliberately a pure constructor (no DB access) so the service layer can persist it
    with whatever session/transaction it already holds, and so tests can build chains
    without a database.
    """
    if not action:
        raise ValueError("action must be non-empty")
    if not actor_id:
        raise ValueError("actor_id must be non-empty")
    if not isinstance(seq, int) or seq < 1:
        raise ValueError("seq must be a positive int")
    return AuditEventRow(
        resource_id=str(resource_id),
        action=action,
        from_status=from_status,
        to_status=to_status,
        actor_id=actor_id,
        note=note,
        created_at=_normalise_dt(created_at, label="created_at"),
        seq=seq,
        idempotency_key=idempotency_key,
        org_id=None if org_id is None else str(org_id),
        site_id=None if site_id is None else str(site_id),
    )


@dataclass
class AuditSink:
    """In-memory audit sink used by unit tests and by ``--dry-run`` style tooling.

    Tracks ``written`` events per resource, so a test can assert the two acceptance
    properties directly: ``sink.count(resource_id) == number_of_accepted_transitions``
    and "replaying an idempotency key writes nothing".
    """

    rows: list[AuditEventRow] = field(default_factory=list)

    def write(self, draft: EventDraft, *, resource_id: Any, org_id: Any = None, site_id: Any = None) -> AuditEventRow:
        """Append the event described by ``draft`` and return the stored row."""
        seq = self.count(resource_id) + 1
        row = record_event(
            seq=seq,
            action=draft.action,
            from_status=draft.from_status,
            to_status=draft.to_status,
            actor_id=draft.actor_id,
            note=draft.note,
            created_at=draft.created_at,
            resource_id=resource_id,
            org_id=org_id,
            site_id=site_id,
            idempotency_key=draft.idempotency_key,
        )
        self.rows.append(row)
        return row

    def count(self, resource_id: Any) -> int:
        """Number of events recorded for ``resource_id``."""
        return sum(1 for r in self.rows if r.resource_id == str(resource_id))

    def events(self, resource_id: Any) -> Sequence[AuditEventRow]:
        """Events recorded for ``resource_id`` in insertion order."""
        return [r for r in self.rows if r.resource_id == str(resource_id)]

    def find_by_key(self, resource_id: Any, idempotency_key: str) -> AuditEventRow | None:
        """Return the event written under ``idempotency_key`` for ``resource_id``, if any."""
        for row in self.events(resource_id):
            if row.idempotency_key == idempotency_key:
                return row
        return None

    def verify(self, resource_id: Any, *, initial_status: str, current_status: str) -> list[str]:
        """Run :func:`verify_chain` over everything recorded for ``resource_id``."""
        return verify_chain(
            self.events(resource_id),
            resource_id=str(resource_id),
            initial_status=initial_status,
            current_status=current_status,
        )


#: Event actions that are allowed to record an unchanged status.
NOOP_ACTIONS: Final[frozenset[str]] = frozenset({"rederive", "stage_change", "noop"})
