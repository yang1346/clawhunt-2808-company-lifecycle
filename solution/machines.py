"""The machine catalogue: one declarative :class:`fsm.Machine` per target ticket.

Every machine in this module is *declared* as a transition table.  Nothing here performs
I/O, which is why the whole catalogue can be exercised in-memory by
``tests/test_fsm.py`` and exported to ``fixtures/*.json`` for the README.

Machines
--------
``sop_improvement_proposal`` (ticket 3148 -- S6-SOPR-013)
    draft -> submitted -> in_review -> {accepted, rejected, needs_revision};
    needs_revision -> submitted; accepted -> scheduled -> released;
    draft/submitted -> withdrawn.  Only the SOP owner may review/accept/schedule.
    PATCH is allowed only in draft and needs_revision (acceptance criterion 3148-1/2).

``podcast_episode`` (ticket 2563 -- S6-POD-004)
    draft -> staff_review -> guest_confirming -> ready -> {scheduled, published} ...
    ``guest_confirmed`` / ``guest_requested_changes`` are ``internal_only`` because the
    ticket says those two actions may only be fired by the guest-confirmation worker.
    ``publish``/``republish``/``scheduled_publish`` carry the ``check_publish_gate``
    guard which fails with 422 and a reason list (acceptance criterion 2563-4).

``payment_plan_invoice`` (ticket 2825 -- S2-CRM-024)
    not_invoiced -> applied -> invoiced -> red_reversed -> applied (re-apply).
    ``issue`` additionally validates the invoice number is 8 or 20 digits and the invoice
    date is not in the future, both as 422 (criterion 2825-4).

``payment_plan_status`` (ticket 2825 -- S2-CRM-024)
    pending/due/partial/overdue/paid are *derived* by ``derive_payment_status`` (pure
    function, see :func:`derive_payment_status`); ``written_off`` is terminal and can be
    reached only from ``overdue`` (criterion 2825-3).

``sop_step_sla`` (ticket 3057 -- S6-SOPR-003)
    The objective of 3057 is an analytics materialized view, not a workflow.  That ticket
    still names the delivery contract (Alembic migration + pytest + a documented 口径), so
    the kit ships the same transition-table discipline for the only stateful object a
    refresh job needs: the snapshot lifecycle ``stale -> refreshing -> fresh /
    refresh_failed``, which is what makes ``as_of`` back-fills auditable.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Final, Mapping

from fsm import Machine, Prerequisite, Transition

__all__ = [
    "SOP_PROPOSAL",
    "PODCAST_EPISODE",
    "PAYMENT_PLAN_INVOICE",
    "PAYMENT_PLAN_STATUS",
    "SLA_SNAPSHOT",
    "MACHINES",
    "get_machine",
    "derive_payment_status",
    "check_publish_gate_stub",
    "validate_invoice_issue",
    "validate_scheduled_at",
    "VALID_PAYMENT_STATUSES",
    "PAYMENT_STATUS_LABELS",
]


# --------------------------------------------------------------------------------------
# Shared guards / validators
# --------------------------------------------------------------------------------------
def _gate_passed(payload: Mapping[str, Any], context: Mapping[str, Any]) -> Prerequisite | None:
    """Guard for podcast publish/republish/scheduled_publish.

    The real gate belongs to another ticket; per the ticket contract this kit ships a
    **stub** that reads ``context["publish_gate"]`` (a mapping with ``passed`` and
    ``reasons``).  When it is missing the guard fails closed - publishing without a gate
    result must never succeed silently.
    """
    gate = context.get("publish_gate")
    if gate is None:
        return Prerequisite(
            code="POD_PUBLISH_GATE_MISSING",
            reasons=("未提供的发布闸门结果（本单使用桩函数）",),
            http_status=422,
            details={"gate": None},
        )
    passed = bool(getattr(gate, "passed", None) if not isinstance(gate, Mapping) else gate.get("passed"))
    reasons_raw = (
        getattr(gate, "reasons", ()) if not isinstance(gate, Mapping) else gate.get("reasons", ())
    )
    reasons = tuple(reasons_raw or ())
    if not passed:
        return Prerequisite(
            code="POD_PUBLISH_GATE_FAILED",
            reasons=reasons or ("发布闸门未通过，未给出原因",),
            http_status=422,
            details={"reasons": list(reasons)},
        )
    return None


def check_publish_gate_stub(episode: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Stub for the real ``check_publish_gate`` owned by another ticket (2563).

    Returns ``{"passed": bool, "reasons": [...]}``.  The stub reports failure when the
    episode has no ``audio_url`` or no ``guest_confirmed_at`` so that the 422 path is
    reachable in tests without inventing a real media pipeline.  **Integration point**:
    replace this function with the real gate and keep the return contract.

    Examples
    --------
    >>> class E: audio_url = "https://example.invalid/a.mp3"; guest_confirmed_at = 1
    >>> check_publish_gate_stub(E())["passed"]
    True
    >>> check_publish_gate_stub(object())["passed"]
    False
    """
    now = now or datetime.now(timezone.utc)
    reasons: list[str] = []
    if not getattr(episode, "audio_url", None):
        reasons.append("音频尚未上传")
    if not getattr(episode, "guest_confirmed_at", None):
        reasons.append("嘉宾尚未确认")
    return {"passed": not reasons, "reasons": reasons, "checked_at": now.isoformat()}


_INVOICE_NO_RE: Final[re.Pattern[str]] = re.compile(r"^(?:\d{8}|\d{20})$")


def validate_invoice_issue(payload: Mapping[str, Any]) -> list[str]:
    """Validate the ``issue`` action payload (ticket 2825 acceptance criterion 4).

    Rules
    -----
    * ``invoice_no`` must be exactly 8 or 20 digits -- a 10 digit number is rejected with
      422 ``CRM_INVOICE_INVALID_INVOICE_NO``;
    * ``invoice_date`` must be an ISO date not later than *today*.

    ``today`` may be supplied as ``context``-independent payload field ``_today`` for
    deterministic tests; when absent the real UTC date is used.  The field is stripped by
    the request model before persistence.
    """
    errors: list[str] = []
    invoice_no = payload.get("invoice_no")
    if not isinstance(invoice_no, str) or not _INVOICE_NO_RE.match(invoice_no):
        errors.append(
            "invoice_no 必须为 8 位或 20 位数字（CRM_INVOICE_INVALID_INVOICE_NO）"
        )
    raw_date = payload.get("invoice_date")
    if raw_date is None:
        errors.append("invoice_date 不能为空（CRM_INVOICE_INVALID_INVOICE_DATE）")
    else:
        try:
            parsed = _coerce_date(raw_date)
        except ValueError:
            errors.append("invoice_date 必须为 YYYY-MM-DD（CRM_INVOICE_INVALID_INVOICE_DATE）")
        else:
            today = _coerce_date(payload.get("_today") or date.today())
            if parsed > today:
                errors.append("invoice_date 不得晚于今天（CRM_INVOICE_INVALID_INVOICE_DATE）")
    return errors


def validate_scheduled_at(payload: Mapping[str, Any]) -> list[str]:
    """``schedule`` requires a future ``scheduled_at``; ``cancel_schedule`` does not."""
    errors: list[str] = []
    raw = payload.get("scheduled_at")
    if raw is None:
        errors.append("schedule 动作必须提供 scheduled_at")
        return errors
    try:
        when = _coerce_datetime(raw)
    except ValueError:
        errors.append("scheduled_at 必须为 ISO-8601 时间")
        return errors
    now = _coerce_datetime(payload.get("_now") or datetime.now(timezone.utc))
    if when <= now:
        errors.append("scheduled_at 必须晚于当前时间")
    return errors


def validate_write_off(payload: Mapping[str, Any]) -> list[str]:
    """``write_off`` requires a non-empty ``reason`` (ticket 2825)."""
    reason = payload.get("reason") or payload.get("note")
    if not isinstance(reason, str) or not reason.strip():
        return ["核销必须提供 reason"]
    return []


def _coerce_date(value: Any) -> date:
    """Coerce ``date``/``datetime``/ISO string into a :class:`datetime.date`."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    raise ValueError(f"not a date: {value!r}")


def _coerce_datetime(value: Any) -> datetime:
    """Coerce to a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise ValueError(f"not a datetime: {value!r}")


# --------------------------------------------------------------------------------------
# 3148 -- SOP improvement proposal
# --------------------------------------------------------------------------------------
SOP_SUBMITTER: Final[frozenset[str]] = frozenset({"submitter", "sop_owner", "admin"})
SOP_OWNER: Final[frozenset[str]] = frozenset({"sop_owner", "admin"})
SOP_ANY: Final[frozenset[str]] = frozenset()

SOP_PROPOSAL: Final[Machine] = Machine(
    name="sop_improvement_proposal",
    states=[
        ("draft", "草稿"),
        ("submitted", "已提交"),
        ("in_review", "评审中"),
        ("accepted", "已采纳"),
        ("rejected", "已否决"),
        ("needs_revision", "需修改"),
        ("scheduled", "已排期"),
        ("released", "已发布"),
        ("withdrawn", "已撤回"),
    ],
    initial_state="draft",
    terminal_states=["rejected", "released", "withdrawn"],
    validators={},
    transitions=[
        Transition(
            "draft",
            "submit",
            "submitted",
            required_roles=SOP_SUBMITTER,
            editable_fields=["title", "body", "priority", "template_id", "estimate_fen"],
            description="提交人把草稿提交评审",
        ),
        Transition(
            "needs_revision",
            "resubmit",
            "submitted",
            required_roles=SOP_SUBMITTER,
            editable_fields=["title", "body", "priority", "template_id", "estimate_fen"],
            description="按评审意见修改后重新提交",
        ),
        Transition(
            "submitted",
            "start_review",
            "in_review",
            required_roles=SOP_OWNER,
            description="SOP 负责人开始评审",
        ),
        Transition(
            "submitted",
            "withdraw",
            "withdrawn",
            required_roles=SOP_SUBMITTER,
            description="提交人撤回（仅 submitted 可撤回）",
        ),
        Transition(
            "draft",
            "withdraw",
            "withdrawn",
            required_roles=SOP_SUBMITTER,
            description="提交人撤回草稿",
        ),
        Transition(
            "in_review",
            "accept",
            "accepted",
            required_roles=SOP_OWNER,
            description="SOP 负责人采纳",
        ),
        Transition(
            "in_review",
            "reject",
            "rejected",
            required_roles=SOP_OWNER,
            description="SOP 负责人否决（终态）",
        ),
        Transition(
            "in_review",
            "needs_revision",
            "needs_revision",
            required_roles=SOP_OWNER,
            description="SOP 负责人退回修改",
        ),
        Transition(
            "accepted",
            "schedule",
            "scheduled",
            required_roles=SOP_OWNER,
            description="绑定目标版本号并排期（target_version_no 必填）",
        ),
        Transition(
            "scheduled",
            "release",
            "released",
            required_roles=SOP_OWNER,
            description="目标版本发布后置位（终态）",
        ),
    ],
)

#: ``schedule`` binds a target version, so the payload must carry it.
SOP_PROPOSAL_VALIDATORS = {
    "schedule": lambda p: (
        []
        if isinstance(p.get("target_version_no"), int) and not isinstance(p.get("target_version_no"), bool)
        else ["schedule 动作必须提供整数 target_version_no"]
    )
}


# --------------------------------------------------------------------------------------
# 2563 -- Podcast episode
# --------------------------------------------------------------------------------------
POD_STAFF: Final[frozenset[str]] = frozenset({"editor", "producer", "admin"})
POD_ADMIN: Final[frozenset[str]] = frozenset({"producer", "admin"})

PODCAST_EPISODE: Final[Machine] = Machine(
    name="podcast_episode",
    states=[
        ("draft", "草稿"),
        ("staff_review", "内部审核"),
        ("guest_confirming", "嘉宾确认中"),
        ("ready", "待发布"),
        ("scheduled", "定时发布"),
        ("published", "已发布"),
        ("unpublished", "已下线"),
        ("archived", "已归档"),
    ],
    initial_state="draft",
    terminal_states=["archived"],
    transitions=[
        Transition(
            "draft",
            "submit",
            "staff_review",
            required_roles=POD_STAFF,
            editable_fields=["title", "summary", "audio_url", "guest_id"],
            description="提交内部审核",
        ),
        Transition(
            "staff_review",
            "approve",
            "guest_confirming",
            required_roles=POD_STAFF,
            description="内部审核通过，进入嘉宾确认",
        ),
        Transition(
            "staff_review",
            "reject",
            "draft",
            required_roles=POD_STAFF,
            description="内部审核驳回回草稿",
        ),
        Transition(
            "guest_confirming",
            "guest_confirmed",
            "ready",
            required_roles=SOP_ANY,
            internal_only=True,
            description="嘉宾确认（仅嘉宾确认任务内部触发，接口拒绝外部调用）",
        ),
        Transition(
            "guest_confirming",
            "guest_requested_changes",
            "draft",
            required_roles=SOP_ANY,
            internal_only=True,
            editable_fields=["title", "summary", "audio_url", "guest_id"],
            description="嘉宾要求修改（仅嘉宾确认任务内部触发，接口拒绝外部调用）",
        ),
        Transition(
            "ready",
            "schedule",
            "scheduled",
            required_roles=POD_ADMIN,
            description="定时发布，需提供未来 scheduled_at",
        ),
        Transition(
            "ready",
            "publish",
            "published",
            required_roles=POD_ADMIN,
            guards=(_gate_passed,),
            description="立即发布，需通过发布闸门",
        ),
        Transition(
            "scheduled",
            "scheduled_publish",
            "published",
            required_roles=SOP_ANY,
            internal_only=True,
            guards=(_gate_passed,),
            description="定时任务到点发布（内部触发，需通过闸门）",
        ),
        Transition(
            "scheduled",
            "cancel_schedule",
            "ready",
            required_roles=POD_ADMIN,
            description="取消定时，回到待发布",
        ),
        Transition(
            "published",
            "unpublish",
            "unpublished",
            required_roles=POD_ADMIN,
            description="下线",
        ),
        Transition(
            "unpublished",
            "republish",
            "published",
            required_roles=POD_ADMIN,
            guards=(_gate_passed,),
            description="重新发布（需重新通过授权闸门）",
        ),
        Transition(
            "unpublished",
            "archive",
            "archived",
            required_roles=POD_ADMIN,
            description="归档（终态）",
        ),
    ],
)


# --------------------------------------------------------------------------------------
# 2825 -- Payment plan invoice machine
# --------------------------------------------------------------------------------------
INVOICE_MACHINE: Final[Machine] = Machine(
    name="payment_plan_invoice",
    states=[
        ("not_invoiced", "未开票"),
        ("applied", "已申请开票"),
        ("invoiced", "已开票"),
        ("red_reversed", "已红冲"),
    ],
    initial_state="not_invoiced",
    terminal_states=[],
    transitions=[
        Transition(
            "not_invoiced",
            "apply",
            "applied",
            description="申请开票",
        ),
        Transition(
            "red_reversed",
            "apply",
            "applied",
            description="红冲后可再次申请开票",
        ),
        Transition(
            "applied",
            "issue",
            "invoiced",
            description="开具发票：invoice_no 为 8 或 20 位数字，invoice_date 不晚于今天",
        ),
        Transition(
            "invoiced",
            "red_reverse",
            "red_reversed",
            description="红冲已开具的发票",
        ),
    ],
)

INVOICE_VALIDATORS = {"issue": validate_invoice_issue}


# --------------------------------------------------------------------------------------
# 2825 -- Payment plan derived status + write-off machine
# --------------------------------------------------------------------------------------
VALID_PAYMENT_STATUSES: Final[tuple[str, ...]] = (
    "pending",
    "due",
    "partial",
    "overdue",
    "paid",
    "written_off",
)

PAYMENT_STATUS_LABELS: Final[dict[str, str]] = {
    "pending": "未到期",
    "due": "已到期未收",
    "partial": "部分回款",
    "overdue": "逾期",
    "paid": "已结清",
    "written_off": "已核销",
}

#: Every non-terminal payment status.  ``derive_payment_status`` is a pure function of the
#: amounts and dates, so *any* live status can follow *any* other: e.g. moving ``due_date``
#: into the future legitimately turns ``overdue`` back into ``pending``.  Declaring the full
#: live set (rather than a hand-maintained subset) keeps the table complete and was the
#: source of two real bugs found by the tests.
PAYMENT_STATUS_DERIVABLE: Final[frozenset[str]] = frozenset(
    {"pending", "due", "partial", "overdue", "paid"}
)

#: Fields an operator may edit while a plan is in any *live* (non terminal) status.
#: Editing any of these re-runs ``derive_payment_status`` immediately (ticket 2825).
PAYMENT_PLAN_EDITABLE: Final[frozenset[str]] = frozenset(
    {"amount_due_fen", "received_fen", "due_date"}
)

PAYMENT_PLAN_STATUS: Final[Machine] = Machine(
    name="payment_plan_status",
    states=[(s, PAYMENT_STATUS_LABELS[s]) for s in VALID_PAYMENT_STATUSES],
    initial_state="pending",
    terminal_states=["written_off"],
    transitions=[
        Transition(
            "overdue",
            "write_off",
            "written_off",
            required_roles=frozenset({"finance", "admin"}),
            description="核销：仅允许 overdue；权限码 crm.payment.write_off",
        ),
        # The derived statuses are reached by re-deriving from the amounts (ticket 2825
        # calls derive_payment_status after every receipt / due-date edit), not by an
        # operator action.  Declaring this as ONE derived edge - with every reachable
        # destination enumerated - keeps `(state, action)` deterministic while still
        # making the destination set a documented, testable part of the table.
        Transition(
            "pending",
            "rederive",
            "pending",
            required_roles=SOP_ANY,
            internal_only=True,
            # Deriving is a pure function of amounts + dates, so any live status may follow
            # any other (a plan created already overdue jumps pending -> overdue; moving the
            # due date forward turns overdue back into pending).
            target_states=PAYMENT_STATUS_DERIVABLE,
            editable_fields=PAYMENT_PLAN_EDITABLE,
            description="由 derive_payment_status 重新派生（内部调用）",
        ),
        Transition(
            "due",
            "rederive",
            "due",
            required_roles=SOP_ANY,
            internal_only=True,
            target_states=PAYMENT_STATUS_DERIVABLE,
            editable_fields=PAYMENT_PLAN_EDITABLE,
            description="由 derive_payment_status 重新派生（内部调用）",
        ),
        Transition(
            "partial",
            "rederive",
            "partial",
            required_roles=SOP_ANY,
            internal_only=True,
            target_states=PAYMENT_STATUS_DERIVABLE,
            editable_fields=PAYMENT_PLAN_EDITABLE,
            description="由 derive_payment_status 重新派生（内部调用）",
        ),
        Transition(
            "overdue",
            "rederive",
            "overdue",
            required_roles=SOP_ANY,
            internal_only=True,
            target_states=PAYMENT_STATUS_DERIVABLE,
            editable_fields=PAYMENT_PLAN_EDITABLE,
            description="由 derive_payment_status 重新派生（内部调用）",
        ),
        Transition(
            "paid",
            "rederive",
            "paid",
            required_roles=SOP_ANY,
            internal_only=True,
            target_states=frozenset({"paid"}),
            description="已结清后继续派生（幂等，状态不变）",
        ),
    ],
)
PAYMENT_PLAN_STATUS_VALIDATORS = {"write_off": validate_write_off}


# --------------------------------------------------------------------------------------
# 3057 -- SLA snapshot lifecycle
# --------------------------------------------------------------------------------------
SLA_SNAPSHOT: Final[Machine] = Machine(
    name="sop_sla_snapshot",
    states=[
        ("stale", "待刷新"),
        ("refreshing", "刷新中"),
        ("fresh", "已刷新"),
        ("refresh_failed", "刷新失败"),
    ],
    initial_state="stale",
    terminal_states=[],
    transitions=[
        Transition("stale", "begin_refresh", "refreshing", required_roles=SOP_ANY,
                   internal_only=True, description="调度器开始刷新物化视图"),
        Transition("refresh_failed", "begin_refresh", "refreshing", required_roles=SOP_ANY,
                   internal_only=True, description="失败后重试刷新"),
        Transition("refreshing", "finish_refresh", "fresh", required_roles=SOP_ANY,
                   internal_only=True, description="刷新成功，记录 as_of"),
        Transition("refreshing", "fail_refresh", "refresh_failed", required_roles=SOP_ANY,
                   internal_only=True, description="刷新失败"),
        Transition("fresh", "invalidate", "stale", required_roles=SOP_ANY,
                   internal_only=True, description="新数据写入后标记为待刷新"),
    ],
)


# --------------------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------------------
def _validated(machine: Machine, validators: Mapping[str, Any]) -> Machine:
    """Return a copy of ``machine`` with ``validators`` attached.

    :class:`fsm.Machine` validates that every registered validator belongs to a declared
    action, so this helper is also a cheap consistency check on the catalogue.
    """
    return Machine(
        name=machine.name,
        states=[(k, v) for k, v in machine.states.items()],
        initial_state=machine.initial_state,
        transitions=machine.transitions,
        validators=validators,
        terminal_states=machine.terminal_states,
    )


SOP_PROPOSAL = _validated(SOP_PROPOSAL, SOP_PROPOSAL_VALIDATORS)  # type: ignore[misc]
PODCAST_EPISODE = _validated(PODCAST_EPISODE, {"schedule": validate_scheduled_at})  # type: ignore[misc]
PAYMENT_PLAN_INVOICE = _validated(INVOICE_MACHINE, INVOICE_VALIDATORS)  # type: ignore[misc]
PAYMENT_PLAN_STATUS = _validated(PAYMENT_PLAN_STATUS, PAYMENT_PLAN_STATUS_VALIDATORS)  # type: ignore[misc]

MACHINES: Final[dict[str, Machine]] = {
    m.name: m
    for m in (SOP_PROPOSAL, PODCAST_EPISODE, PAYMENT_PLAN_INVOICE, PAYMENT_PLAN_STATUS, SLA_SNAPSHOT)
}

#: Guard functions by name, so a machine exported to JSON can be rebuilt losslessly
#: (``fsm.transitions_from_dicts(..., guard_registry=GUARD_REGISTRY)``).  Add every guard
#: here when you declare it in a transition table - ``tests/test_fixtures.py`` proves this
#: registry covers every guard the catalogue actually uses.
GUARD_REGISTRY: Final[dict[str, Any]] = {
    "_gate_passed": _gate_passed,
}

#: Per-action payload validators by name (same purpose as :data:`GUARD_REGISTRY`).
VALIDATOR_REGISTRY: Final[dict[str, Any]] = {
    "validate_invoice_issue": validate_invoice_issue,
    "validate_scheduled_at": validate_scheduled_at,
    "validate_write_off": validate_write_off,
}


def get_machine(name: str) -> Machine:
    """Look up a machine by name.

    Raises
    ------
    KeyError
        If ``name`` is not registered; the message lists the known machines.
    """
    try:
        return MACHINES[name]
    except KeyError as exc:  # pragma: no cover - defensive
        raise KeyError(f"unknown machine {name!r}; known: {sorted(MACHINES)}") from exc


# --------------------------------------------------------------------------------------
# 2825 -- Pure derived-status function
# --------------------------------------------------------------------------------------
def derive_payment_status(
    plan: Mapping[str, Any] | Any,
    today: date,
    *,
    grace_days: int = 7,
) -> str:
    """Derive a payment plan's status. **Pure function, integer cents only.**

    Rules (verbatim from ticket 2825 「本单范围」, evaluated in this order):

    1. ``written_off`` is sticky - it is never overwritten by derivation;
    2. ``received_fen == amount_due_fen`` -> ``paid``;
    3. ``today > due_date + grace_days`` and not settled -> ``overdue``;
    4. ``0 < received_fen < amount_due_fen`` -> ``partial``;
    5. ``today >= due_date`` and ``received_fen == 0`` -> ``due``;
    6. otherwise -> ``pending``.

    Parameters
    ----------
    plan:
        Mapping or object exposing ``status``, ``amount_due_fen``, ``received_fen`` and
        ``due_date``.  Amounts must be ``int`` cents; a ``float`` raises
        :class:`money.MoneyTypeError` (no float ever touches money).
    today:
        Reference date, injected so the function stays pure and testable.
    grace_days:
        Grace period in days; defaults to 7 and in the app is read from the environment
        variable ``CRM_PAYMENT_GRACE_DAYS``.

    Returns
    -------
    str
        One of :data:`VALID_PAYMENT_STATUSES`.

    Examples
    --------
    >>> from datetime import date
    >>> plan = {"status": "pending", "amount_due_fen": 10000, "received_fen": 0,
    ...         "due_date": date(2026, 3, 1)}
    >>> derive_payment_status(plan, date(2026, 3, 1))
    'due'
    >>> derive_payment_status(plan, date(2026, 3, 8))   # due_date + 7 == today: still due
    'due'
    >>> derive_payment_status(plan, date(2026, 3, 9))   # day 8 -> overdue
    'overdue'
    >>> derive_payment_status({"status": "written_off", "amount_due_fen": 1,
    ...                        "received_fen": 1, "due_date": date(2026, 3, 1)}, date(2026, 5, 1))
    'written_off'
    """
    from money import require_cents  # local import keeps ``fsm``-only users light

    def _get(name: str) -> Any:
        if isinstance(plan, Mapping):
            return plan.get(name)
        return getattr(plan, name)

    current = _get("status")
    if current not in VALID_PAYMENT_STATUSES:
        raise ValueError(f"unknown payment status {current!r}")
    if current == "written_off":
        return "written_off"

    amount_due = require_cents(_get("amount_due_fen"), field="amount_due_fen")
    received = require_cents(_get("received_fen"), field="received_fen")
    due_date = _get("due_date")
    due_date = _coerce_date(due_date)
    if isinstance(today, datetime):
        today = today.date()
    if not isinstance(today, date):
        raise TypeError("today must be a date")
    if isinstance(grace_days, bool) or not isinstance(grace_days, int):
        raise TypeError("grace_days must be int")
    if amount_due < 0 or received < 0:
        raise ValueError("amounts must be non-negative")

    settled = received == amount_due
    if settled:
        return "paid"
    overdue_at = due_date.fromordinal(due_date.toordinal() + grace_days)
    if today > overdue_at:
        return "overdue"
    if 0 < received < amount_due:
        return "partial"
    if today >= due_date and received == 0:
        return "due"
    return "pending"
