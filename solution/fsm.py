"""Declarative, typed finite-state machine for Chinese FastAPI ticket delivery kits.

This module is framework-free on purpose: it knows nothing about HTTP, SQLAlchemy or
FastAPI.  The application layer (``app/``) maps the typed outcomes returned by
:meth:`Machine.attempt` onto HTTP status codes:

===========================  ==========================================  ===========
Outcome                      Meaning                                     HTTP status
===========================  ==========================================  ===========
:class:`Ok`                  transition accepted                         ``200``
:class:`IllegalTransition`   action not allowed from ``current``         ``409``
:class:`Forbidden`           actor lacks a ``required_role``             ``403``
:class:`InvalidPayload`      payload fails the action's schema           ``422``
:class:`Prerequisite`        business precondition failed                ``409``/``422``
:class:`Replayed`            idempotency key already used (no-op)        ``200``
===========================  ==========================================  ===========

Design notes
------------
* Every transition is *declared* in a :class:`Machine`, never encoded in ``if``/``elif``
  chains.  The declaration is the single source of truth for validation, for the audit
  writer, for the JSON export used by tests and documentation, and for the README
  transition table.
* ``required_roles`` is a frozenset of role strings.  An empty set means "any
  authenticated actor".  Role checks run **before** payload validation so that an
  unauthorised caller never learns whether their payload would have been valid.
* ``internal_only`` transitions exist to model actions that a background worker or a
  webhook may perform but that the public HTTP surface must refuse (e.g. the guest
  confirmation of a podcast episode).
* Guards are pure functions ``(payload, context) -> None | Prerequisite``.  They must not
  perform I/O; anything needing the database is resolved by the caller and handed in
  through ``context``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Final, Literal

__all__ = [
    "Transition",
    "Machine",
    "MachineDefinitionError",
    "Ok",
    "Replayed",
    "IllegalTransition",
    "Forbidden",
    "InvalidPayload",
    "Prerequisite",
    "Outcome",
    "EventDraft",
    "Guard",
    "PayloadValidator",
    "compute_idempotency_fingerprint",
    "utcnow",
]


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp.

    All timestamps written by the kit are timezone-aware UTC.  PostgreSQL ``timestamptz``
    round-trips this exactly; SQLite has no native timezone type and the ``DateTime``
    binding strips the offset, so the model layer re-attaches UTC on read (see
    ``app/models.py``).  See ``README.md`` for the full caveat list.
    """
    return datetime.now(timezone.utc)


class MachineDefinitionError(ValueError):
    """Raised when a machine definition is internally inconsistent.

    These are *programming* errors, not request errors: they surface at import time so a
    typo in the transition table can never reach production.
    """


# A guard receives the (already validated) payload and the caller-supplied context and
# either returns ``None`` or a :class:`Prerequisite` describing why it failed.
Guard = Callable[[Mapping[str, Any], Mapping[str, Any]], "Prerequisite | None"]

# A payload validator receives the raw payload mapping and returns ``None`` on success or
# a sequence of human readable error strings.
PayloadValidator = Callable[[Mapping[str, Any]], "list[str] | None"]


def compute_idempotency_fingerprint(action: str, payload: Mapping[str, Any] | None) -> str:
    """Return a stable SHA-256 fingerprint of ``(action, payload)``.

    The fingerprint is used to detect *reuse of an idempotency key with a different
    request body*, which must be rejected rather than silently answered from cache.  The
    payload is serialised with sorted keys so that key order never changes the digest.
    """
    canonical = json.dumps(
        {"action": action, "payload": dict(payload or {})},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------
# Declarative transition table
# --------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Transition:
    """One declared edge of the state machine.

    Attributes
    ----------
    state:
        Source status.
    action:
        Action name, unique per ``(state, action)``.
    to_state:
        Destination status - or, for a *single* deterministic edge, the authoritative
        value.  When ``target_states`` is supplied the edge is *derived*: the destination
        is computed by a pure function of the row (e.g. ``derive_payment_status``) so the
        edge is recorded once with its enumerated outcomes instead of being duplicated
        into one row per destination.
    required_roles:
        Frozen set of role strings allowed to fire this action.  Empty set == any
        authenticated actor.
    guards:
        Ordered tuple of pure predicate callables evaluated after role and payload
        validation.  The first failing guard short-circuits with a :class:`Prerequisite`.
    internal_only:
        When true the HTTP layer refuses this action with ``403``; only in-process
        callers that pass ``allow_internal=True`` may fire it.
    editable_fields:
        Informational: which resource fields may be patched while the row sits in
        ``state``.  Consumed by ``app/routers/resources.py`` to build the PATCH policy and
        by the README generator.
    description:
        Buyer-facing Chinese description rendered into the README transition table.
    target_states:
        Enumerated possible outcomes of a *derived* edge.  When non-empty, the caller must
        supply ``context["target_state"]`` and the machine checks membership instead of
        using ``to_state``.  This keeps the table deterministic (one row per
        ``(state, action)``) while still declaring every reachable destination.
    """

    state: str
    action: str
    to_state: str
    required_roles: frozenset[str] = frozenset()
    guards: tuple[Guard, ...] = ()
    internal_only: bool = False
    editable_fields: frozenset[str] = frozenset()
    description: str = ""
    target_states: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for name in ("state", "action", "to_state"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise MachineDefinitionError(f"Transition.{name} must be a non-empty string")
        object.__setattr__(self, "required_roles", frozenset(self.required_roles))
        object.__setattr__(self, "guards", tuple(self.guards))
        object.__setattr__(self, "editable_fields", frozenset(self.editable_fields))
        object.__setattr__(self, "target_states", frozenset(self.target_states))
        if self.target_states and self.to_state not in self.target_states:
            raise MachineDefinitionError(
                f"Transition({self.state!r}, {self.action!r}) declares target_states "
                f"{sorted(self.target_states)} that exclude its own to_state {self.to_state!r}"
            )

    @property
    def is_derived(self) -> bool:
        """``True`` when the destination is computed by a pure function, not fixed."""
        return bool(self.target_states)

    @property
    def destinations(self) -> frozenset[str]:
        """All statuses this edge can produce."""
        return self.target_states or frozenset({self.to_state})

    # -- serialisation -----------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable description of this transition.

        Callables (guards, validators) are described by name rather than value so that
        the export stays diffable in tests and renderable in documentation.
        """
        return {
            "state": self.state,
            "action": self.action,
            "to_state": self.to_state,
            "target_states": sorted(self.target_states),
            "required_roles": sorted(self.required_roles),
            "guards": [getattr(g, "__name__", repr(g)) for g in self.guards],
            "internal_only": self.internal_only,
            "editable_fields": sorted(self.editable_fields),
            "description": self.description,
        }


# --------------------------------------------------------------------------------------
# Typed outcomes
# --------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class EventDraft:
    """An audit event that *should* be written for an accepted transition.

    The machine never writes to the database; it returns this draft and the caller
    (``app/services.py``) persists it in the same transaction as the status update.  That
    keeps "one accepted transition == exactly one audit row" enforceable by construction.
    """

    action: str
    from_status: str
    to_status: str
    actor_id: str
    note: str | None
    created_at: datetime
    idempotency_key: str | None = None
    context: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation, ISO-8601 timestamps included."""
        return {
            "action": self.action,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "actor_id": self.actor_id,
            "note": self.note,
            "created_at": self.created_at.isoformat(),
            "idempotency_key": self.idempotency_key,
            "context": dict(self.context),
        }


@dataclass(frozen=True, slots=True)
class Ok:
    """A transition was accepted; ``event`` must be persisted exactly once."""

    new_state: str
    event: EventDraft
    http_status: Final[int] = 200


@dataclass(frozen=True, slots=True)
class Replayed:
    """An idempotency key was replayed with an identical request: no-op, no new event."""

    new_state: str
    event: EventDraft
    original_result: Mapping[str, Any]
    http_status: Final[int] = 200


@dataclass(frozen=True, slots=True)
class IllegalTransition:
    """``action`` is not declared from ``current`` (or ``current`` is unknown). -> 409."""

    current: str
    action: str
    allowed_actions: tuple[str, ...]
    code: str = "FSM_ILLEGAL_TRANSITION"
    http_status: Final[int] = 409
    detail: str = ""

    @property
    def message(self) -> str:
        """Human readable Chinese message carrying the current status."""
        return self.detail or (
            f"当前状态 {self.current!r} 不允许执行动作 {self.action!r}；"
            f"可用动作：{list(self.allowed_actions) or '无'}"
        )


@dataclass(frozen=True, slots=True)
class Forbidden:
    """The actor does not hold one of ``required_roles``. -> 403."""

    action: str
    actor_roles: tuple[str, ...]
    required_roles: tuple[str, ...]
    code: str = "FSM_FORBIDDEN"
    http_status: Final[int] = 403
    detail: str = ""

    @property
    def message(self) -> str:
        """Human readable Chinese message naming the missing roles."""
        return self.detail or (
            f"无权执行动作 {self.action!r}：需要角色 {list(self.required_roles)}，"
            f"当前角色 {list(self.actor_roles) or '无'}"
        )


@dataclass(frozen=True, slots=True)
class InvalidPayload:
    """Payload failed the action's JSON-Schema-style validation. -> 422."""

    action: str
    errors: tuple[str, ...]
    code: str = "FSM_INVALID_PAYLOAD"
    http_status: Final[int] = 422
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> str:
        """Human readable Chinese message listing the field errors."""
        return f"动作 {self.action!r} 的入参校验失败：{'；'.join(self.errors)}"


@dataclass(frozen=True, slots=True)
class Prerequisite:
    """A business precondition (or the publish gate) failed.

    ``http_status`` is ``422`` for "the request is well formed but the domain forbids it
    right now" and ``409`` for "another transition must happen first".  ``code`` is stable
    and documented per machine so clients can branch on it.
    """

    code: str
    reasons: tuple[str, ...]
    http_status: int = 422
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalise ``reasons`` to a tuple so equality with test fixtures is stable."""
        object.__setattr__(self, "reasons", tuple(self.reasons))

    @property
    def message(self) -> str:
        """Human readable Chinese message listing the failed reasons."""
        return f"前置条件未满足（{self.code}）：{'；'.join(self.reasons)}"


Outcome = Ok | Replayed | IllegalTransition | Forbidden | InvalidPayload | Prerequisite


# --------------------------------------------------------------------------------------
# The machine
# --------------------------------------------------------------------------------------
class Machine:
    """An immutable, introspectable state machine built from a transition table.

    Parameters
    ----------
    name:
        Machine identifier, e.g. ``"sop_improvement_proposal"``.
    states:
        Declared state vocabulary.  Every ``Transition.state``/``to_state`` must appear
        here, and every state must be reachable from ``initial_state``; both invariants
        are verified in :meth:`__post_init__`.
    initial_state:
        Status assigned to a freshly created resource.
    transitions:
        The declarative transition table.
    validators:
        Mapping ``action -> PayloadValidator`` executed before guards.
    terminal_states:
        States from which no declared transition leaves.  Declared explicitly so a
        forgotten edge is reported instead of silently treated as terminal.

    Examples
    --------
    >>> m = Machine(name="demo", states=[("a", "甲"), ("b", "乙")], initial_state="a",
    ...             transitions=[Transition("a", "go", "b")])
    >>> outcome = m.attempt("a", "go", frozenset({"admin"}), actor_id="u1")
    >>> type(outcome).__name__, outcome.new_state, outcome.event.from_status
    ('Ok', 'b', 'a')
    >>> m.attempt("b", "go", frozenset({"admin"}), actor_id="u1").http_status
    409
    """

    __slots__ = (
        "_name",
        "_states",
        "_initial_state",
        "_transitions",
        "_index",
        "_validators",
        "_terminal_states",
        "_outgoing",
    )

    def __init__(
        self,
        *,
        name: str,
        states: Sequence[tuple[str, str]] | Sequence[str],
        initial_state: str,
        transitions: Iterable[Transition],
        validators: Mapping[str, PayloadValidator] | None = None,
        terminal_states: Iterable[str] | None = None,
        check_reachability: bool = True,
    ) -> None:
        if not name:
            raise MachineDefinitionError("Machine.name must be a non-empty string")

        ordered: dict[str, str] = {}
        for item in states:
            if isinstance(item, str):
                ordered[item] = item
            else:
                key, label = item
                ordered[key] = label
        if not ordered:
            raise MachineDefinitionError("Machine declares no states")
        if initial_state not in ordered:
            raise MachineDefinitionError(
                f"initial_state {initial_state!r} is not in the declared state vocabulary"
            )

        index: dict[tuple[str, str], Transition] = {}
        outgoing: dict[str, list[str]] = {s: [] for s in ordered}
        for tr in transitions:
            if not isinstance(tr, Transition):
                raise MachineDefinitionError(f"expected Transition, got {type(tr)!r}")
            if tr.state not in ordered:
                raise MachineDefinitionError(f"transition from undeclared state {tr.state!r}")
            if tr.to_state not in ordered:
                raise MachineDefinitionError(f"transition to undeclared state {tr.to_state!r}")
            key = (tr.state, tr.action)
            if key in index:
                raise MachineDefinitionError(
                    f"duplicate transition ({tr.state!r}, {tr.action!r}); "
                    "a state machine must be deterministic"
                )
            index[key] = tr
            outgoing[tr.state].append(tr.action)

        # Every state except the initial one must be reachable, otherwise the table has a
        # dead branch that no test could ever exercise.
        if check_reachability:
            seen = {initial_state}
            frontier = [initial_state]
            while frontier:
                cur = frontier.pop()
                for action in outgoing[cur]:
                    for nxt in index[(cur, action)].destinations:
                        if nxt not in seen:
                            seen.add(nxt)
                            frontier.append(nxt)
            unreachable = sorted(set(ordered) - seen)
            if unreachable:
                raise MachineDefinitionError(f"unreachable states: {unreachable}")

        derived_terminal = {s for s, acts in outgoing.items() if not acts}
        if terminal_states is None:
            terminal = derived_terminal
        else:
            terminal = set(terminal_states)
            mismatch = terminal.symmetric_difference(derived_terminal)
            if mismatch:
                raise MachineDefinitionError(
                    "declared terminal_states disagree with the transition table: "
                    f"{sorted(mismatch)}"
                )

        for action, validator in (validators or {}).items():
            if action not in {tr.action for tr in index.values()}:
                raise MachineDefinitionError(
                    f"validator registered for unknown action {action!r}"
                )
            if not callable(validator):
                raise MachineDefinitionError(f"validator for {action!r} is not callable")

        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_states", ordered)
        object.__setattr__(self, "_initial_state", initial_state)
        object.__setattr__(
            self, "_transitions", tuple(index[k] for k in sorted(index))
        )
        object.__setattr__(self, "_index", index)
        object.__setattr__(self, "_validators", dict(validators or {}))
        object.__setattr__(self, "_terminal_states", frozenset(terminal))
        object.__setattr__(
            self, "_outgoing", {s: tuple(a) for s, a in outgoing.items()}
        )

    def __setattr__(self, key: str, value: Any) -> None:  # pragma: no cover - defensive
        raise AttributeError("Machine is immutable")

    # -- introspection -----------------------------------------------------------------
    @property
    def name(self) -> str:
        """Machine identifier."""
        return self._name

    @property
    def initial_state(self) -> str:
        """Status of a newly created resource."""
        return self._initial_state

    @property
    def states(self) -> dict[str, str]:
        """Mapping ``state -> human readable label`` in declaration order."""
        return dict(self._states)

    @property
    def state_keys(self) -> tuple[str, ...]:
        """Declared state codes in declaration order."""
        return tuple(self._states)

    @property
    def terminal_states(self) -> frozenset[str]:
        """States with no outgoing transition."""
        return self._terminal_states

    @property
    def transitions(self) -> tuple[Transition, ...]:
        """The transition table sorted by ``(state, action)``."""
        return self._transitions

    @property
    def actions(self) -> tuple[str, ...]:
        """All declared action names, de-duplicated, in sorted order."""
        return tuple(sorted({tr.action for tr in self._transitions}))

    def has_state(self, state: str) -> bool:
        """Return ``True`` when ``state`` is part of the vocabulary."""
        return state in self._states

    def outgoing(self, state: str) -> tuple[str, ...]:
        """Return the actions legal from ``state`` (empty for an unknown state)."""
        return self._outgoing.get(state, ())

    def transition_for(self, state: str, action: str) -> Transition | None:
        """Return the declared transition for ``(state, action)`` or ``None``."""
        return self._index.get((state, action))

    def editable_fields(self, state: str) -> frozenset[str]:
        """Return the union of ``editable_fields`` declared on outgoing transitions.

        This is the PATCH policy: a resource may only be edited while it sits in a state
        whose outgoing transitions declare the field editable.  ``PATCH`` is therefore
        driven by the same table as the transitions.
        """
        fields: set[str] = set()
        for action in self._outgoing.get(state, ()):
            tr = self._index[(state, action)]
            fields |= tr.editable_fields
        return frozenset(fields)

    # -- the decision procedure ---------------------------------------------------------
    def attempt(
        self,
        current: str,
        action: str,
        actor: str | frozenset[str] | Iterable[str],
        payload: Mapping[str, Any] | None = None,
        context: Mapping[str, Any] | None = None,
        *,
        note: str | None = None,
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        internal: bool = False,
        now: datetime | None = None,
    ) -> Outcome:
        """Decide what should happen when ``actor`` tries ``action`` on a row in ``current``.

        The check order is fixed and documented because tests and clients depend on it:

        1. **state vocabulary** - unknown ``current`` is an :class:`IllegalTransition`;
        2. **transition exists** - otherwise :class:`IllegalTransition` (HTTP 409),
           carrying ``allowed_actions`` and ``current`` so the client can render a menu;
        3. **internal surface** - an ``internal_only`` action fired over the public
           surface is refused with :class:`Forbidden` (HTTP 403);
        4. **role** - :class:`Forbidden` (HTTP 403);
        5. **payload** - :class:`InvalidPayload` (HTTP 422);
        6. **guards** - first failing guard wins, :class:`Prerequisite`.

        Parameters
        ----------
        current:
            Current status of the row.
        action:
            Action being attempted.
        actor:
            Role set of the caller (a string is treated as a single role).
        payload:
            Raw request payload forwarded to validators and guards.
        context:
            Server-side facts (``publish_gate`` results, ``today``...).  Never taken from
            the request body.
        note:
            Free-text audit note.
        actor_id:
            Stable identifier of the human/agent performing the action; required on the
            success path.
        idempotency_key:
            Client supplied key, echoed into the :class:`EventDraft`.
        internal:
            Set by in-process callers (workers, webhooks) that are allowed to fire
            ``internal_only`` actions.
        now:
            Injectable clock for deterministic tests.

        Returns
        -------
        Outcome
            One of :class:`Ok`, :class:`IllegalTransition`, :class:`Forbidden`,
            :class:`InvalidPayload`, :class:`Prerequisite`.
            :class:`Replayed` is produced by :meth:`replay` and by the service layer.
        """
        payload = dict(payload or {})
        context = dict(context or {})
        roles = _normalise_roles(actor)

        if current not in self._states:
            return IllegalTransition(
                current=current,
                action=action,
                allowed_actions=(),
                detail=f"未知状态 {current!r}",
            )

        tr = self._index.get((current, action))
        if tr is None:
            return IllegalTransition(
                current=current,
                action=action,
                allowed_actions=self._outgoing.get(current, ()),
            )

        if tr.internal_only and not internal:
            return Forbidden(
                action=action,
                actor_roles=tuple(sorted(roles)),
                required_roles=("internal",),
                detail=f"动作 {action!r} 只能由系统内部任务触发，接口拒绝外部调用",
            )

        if tr.required_roles and not (roles & tr.required_roles):
            return Forbidden(
                action=action,
                actor_roles=tuple(sorted(roles)),
                required_roles=tuple(sorted(tr.required_roles)),
            )

        validator = self._validators.get(action)
        if validator is not None:
            errors = validator(payload)
            if errors:
                return InvalidPayload(action=action, errors=tuple(errors))

        for guard in tr.guards:
            failure = guard(payload, context)
            if failure is not None:
                return failure

        new_state = tr.to_state
        if tr.is_derived:
            target = context.get("target_state")
            if target not in tr.target_states:
                return Prerequisite(
                    code="FSM_TARGET_STATE_REQUIRED",
                    reasons=(
                        f"派生动作 {action!r} 需要 context['target_state'] 且属于 "
                        f"{sorted(tr.target_states)}，收到 {target!r}",
                    ),
                    http_status=422,
                    details={"target_states": sorted(tr.target_states)},
                )
            new_state = target

        if actor_id is None:
            raise TypeError(
                "actor_id is required on the success path so that every accepted "
                "transition can be attributed in the audit trail"
            )

        event = EventDraft(
            action=action,
            from_status=current,
            to_status=new_state,
            actor_id=actor_id,
            note=note,
            created_at=now or utcnow(),
            idempotency_key=idempotency_key,
            context={k: v for k, v in context.items() if isinstance(v, (str, int, float, bool)) or v is None},
        )
        return Ok(new_state=new_state, event=event)

    # -- idempotency --------------------------------------------------------------------
    @staticmethod
    def replay(
        prior_event: EventDraft,
        original_result: Mapping[str, Any] | None = None,
        *,
        action: str,
        payload: Mapping[str, Any] | None,
        current: str,
    ) -> Outcome:
        """Answer a replayed idempotency key without re-running the decision.

        Replay is *always* a no-op: the original :class:`EventDraft` is returned untouched
        (so the caller has nothing new to persist) alongside the original response body.
        A key replayed with a materially different ``(action, payload)`` is **not** a
        replay and is rejected as an :class:`IllegalTransition` conflict; the service layer
        compares fingerprints and calls this method only for genuine replays.
        """
        del action, payload, current  # the decision is already made; kept for symmetry
        return Replayed(
            new_state=prior_event.to_status,
            event=prior_event,
            original_result=dict(original_result or {}),
        )

    # -- serialisation ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Return the full machine definition as JSON-serialisable data.

        The output is used by ``tests/test_fsm.py`` (round-trip equality), by
        ``fixtures/*.json`` (documentation source) and by the README generator.
        """
        return {
            "name": self._name,
            "initial_state": self._initial_state,
            "states": [{"key": k, "label": v} for k, v in self._states.items()],
            "terminal_states": sorted(self._terminal_states),
            "validators": sorted(self._validators),
            "transitions": [tr.to_dict() for tr in self._transitions],
        }

    def to_json(self, *, indent: int = 2) -> str:
        """Return :meth:`to_dict` rendered as UTF-8 friendly JSON."""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Machine(name={self._name!r}, states={len(self._states)}, "
            f"transitions={len(self._transitions)})"
        )


def _normalise_roles(actor: str | frozenset[str] | Iterable[str]) -> frozenset[str]:
    """Coerce the several convenient actor representations into a role frozenset."""
    if isinstance(actor, str):
        return frozenset({actor}) if actor else frozenset()
    return frozenset(actor)


def transitions_from_dicts(
    items: Sequence[Mapping[str, Any]],
    *,
    guard_registry: Mapping[str, Guard] | None = None,
) -> tuple[Transition, ...]:
    """Build transitions from plain data (the ``fixtures/*.json`` format).

    This is the inverse of :meth:`Transition.to_dict`, so a machine can be rendered to
    JSON, shipped as a documented fixture, and loaded back losslessly.

    Parameters
    ----------
    items:
        Transition dictionaries as produced by :meth:`Transition.to_dict`.
    guard_registry:
        ``{guard_name: callable}`` used to resolve the guard *names* recorded in the JSON.
        Without it, a transition that declares guards is rejected instead of silently
        losing them - dropping a guard would turn a publish gate into an unconditional
        publish, which is exactly the kind of"documented but not enforced" drift this kit
        exists to prevent.
    """
    out: list[Transition] = []
    for item in items:
        guard_names = tuple(item.get("guards", ()))
        guards: tuple[Guard, ...] = ()
        if guard_names:
            if guard_registry is None:
                raise MachineDefinitionError(
                    f"transition ({item.get('state')!r}, {item.get('action')!r}) declares "
                    f"guards {list(guard_names)} but no guard_registry was supplied"
                )
            try:
                guards = tuple(guard_registry[name] for name in guard_names)
            except KeyError as exc:
                raise MachineDefinitionError(
                    f"unknown guard {exc.args[0]!r} on transition "
                    f"({item.get('state')!r}, {item.get('action')!r})"
                ) from exc
        out.append(
            Transition(
                state=item["state"],
                action=item["action"],
                to_state=item["to_state"],
                required_roles=frozenset(item.get("required_roles", ())),
                guards=guards,
                internal_only=bool(item.get("internal_only", False)),
                editable_fields=frozenset(item.get("editable_fields", ())),
                description=item.get("description", ""),
                target_states=frozenset(item.get("target_states", ())),
            )
        )
    return tuple(out)


def diff_structure(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> list[str]:
    """Compare two :meth:`Machine.to_dict` payloads and return human readable differences.

    Guards are compared by name so a JSON fixture can declare a guard whose Python
    implementation is checked for presence, not identity.
    """
    problems: list[str] = []
    for key in ("name", "initial_state", "terminal_states"):
        if left.get(key) != right.get(key):
            problems.append(f"{key}: {left.get(key)!r} != {right.get(key)!r}")
    lstates = [s["key"] for s in left.get("states", [])]
    rstates = [s["key"] for s in right.get("states", [])]
    if lstates != rstates:
        problems.append(f"states differ: {lstates} != {rstates}")

    def _key(tr: Mapping[str, Any]) -> tuple[str, str]:
        return (tr["state"], tr["action"])

    lmap = {_key(t): t for t in left.get("transitions", [])}
    rmap = {_key(t): t for t in right.get("transitions", [])}
    for missing in sorted(set(rmap) - set(lmap)):
        problems.append(f"missing transition {missing}")
    for extra in sorted(set(lmap) - set(rmap)):
        problems.append(f"unexpected transition {extra}")
    for key in sorted(set(lmap) & set(rmap)):
        for fld in ("to_state", "target_states", "required_roles", "guards", "internal_only", "editable_fields"):
            if lmap[key].get(fld) != rmap[key].get(fld):
                problems.append(
                    f"{key} {fld}: {lmap[key].get(fld)!r} != {rmap[key].get(fld)!r}"
                )
    return problems


def as_dataclass_dict(tr: Transition) -> dict[str, Any]:
    """Return :func:`dataclasses.asdict` of a transition (convenience for tests)."""
    return dataclasses.asdict(tr)
