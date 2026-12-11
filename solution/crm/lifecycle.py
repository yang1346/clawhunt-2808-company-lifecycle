"""企业生命周期状态机 —— 声明式流转表（工单 S2-CRM-017）。

工单原文（逐字对应）::

    生命周期流转接口 POST /api/crm/companies/{id}/lifecycle，入参 to_status、reason：
    允许 prospect→signing、signing→prospect、signing→active、active→at_risk、
    at_risk→active、active→churned、at_risk→churned、churned→signing；
    转入 at_risk 与 churned 时 reason 必填（2–200 字）；
    非法流转返回 409 CRM_LIFECYCLE_INVALID_TRANSITION，details 列出当前状态允许的目标；
    成功后写 lifecycle_changed_at。流转表写成数据结构而非层层 if 分支，便于后续调整。

设计要点
--------
1. **一张表，不是 if 链**。8 条合法流转就是 :data:`LEGAL_TRANSITIONS` 里的 8 行数据；
   非法流转的判定完全由"表里没有这一行"决定，代码里没有任何
   ``if from_status == "active" and to_status == ...`` 之类的分支。
2. **动作名由边唯一决定**：``<from>__to__<to>``（双下划线分隔）。这样即便将来出现
   "同一对状态、两条语义不同"的边也能区分，且 409 的 ``allowed_actions`` 可读。
3. **每边可带 ``reason_policy``**：``required`` / ``optional``。
   工单只要求转入 ``at_risk``、``churned`` 时必填，所以正好声明在这两条入边上；
   要扩大必填范围时**只改表**，不碰判定代码。
4. **审计事件由内核产出**：每条被接受的流转返回一个 ``EventDraft``（含 ``from_status`` /
   ``to_status`` / ``action`` / ``actor_id``），服务层在同一事务里落库。
5. **409 的 ``details.allowed`` 由表实时导出**（:func:`allowed_targets`），
   所以前端"下一步能去哪"的菜单永远和真实校验逻辑同源，不会漂移。

HTTP 映射（沿用套件的类型化结果）
--------------------------------
============================  ===================================================
结果                           HTTP
============================  ===================================================
``Ok``                        ``200``
``IllegalTransition``         ``409`` + ``CRM_LIFECYCLE_INVALID_TRANSITION``
                              + ``details.allowed``
``InvalidPayload``            ``422`` + ``CRM_LIFECYCLE_REASON_REQUIRED``
``Forbidden``                 ``403``
============================  ===================================================
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final, Iterable, Mapping, Sequence

from fsm import (
    Forbidden,  # noqa: F401 - 重新导出，服务层按类型分派
    IllegalTransition,
    InvalidPayload,
    Machine,
    Ok,
    Outcome,
    Transition,
)

__all__ = [
    "STATES",
    "STATE_LABELS",
    "INITIAL_STATE",
    "TERMINAL_STATES",
    "LEGAL_TRANSITIONS",
    "COMPANY_LIFECYCLE",
    "REASON_REQUIRED_TARGETS",
    "REASON_MIN",
    "REASON_MAX",
    "LIFECYCLE_INVALID_TRANSITION",
    "LIFECYCLE_REASON_REQUIRED",
    "action_for",
    "target_for_action",
    "allowed_targets",
    "allowed_targets_map",
    "reason_policy_for",
    "transition_table_rows",
    "LifecycleRequest",
    "lifecycle_attempt",
]

# --------------------------------------------------------------------------------------
# 状态词表
# --------------------------------------------------------------------------------------
#: 申报状态代码（工单点名的 5 个）。顺序即 README 状态图与前端下拉框的顺序。
STATES: Final[tuple[str, ...]] = ("prospect", "signing", "active", "at_risk", "churned")

#: 状态中文名（买家可见）。
STATE_LABELS: Final[dict[str, str]] = {
    "prospect": "潜客",
    "signing": "签约中",
    "active": "在驻（会员生效）",
    "at_risk": "流失预警",
    "churned": "已流失",
}

#: 新建企业的初始状态。
INITIAL_STATE: Final[str] = "prospect"

#: 没有出边的状态。本表里每个状态都至少有一条出边（churned 可以回到 signing），
#: 所以终态为空集；显式声明是为了让"忘记连边"被内核直接报错。
TERMINAL_STATES: Final[tuple[str, ...]] = ()

# --------------------------------------------------------------------------------------
# 工单指定的错误码与 reason 约束
# --------------------------------------------------------------------------------------
#: 非法流转（409）。
LIFECYCLE_INVALID_TRANSITION: Final[str] = "CRM_LIFECYCLE_INVALID_TRANSITION"

#: 转入 at_risk / churned 缺 reason（422）。
LIFECYCLE_REASON_REQUIRED: Final[str] = "CRM_LIFECYCLE_REASON_REQUIRED"

#: 工单：「reason 必填（2–200 字）」。
REASON_MIN: Final[int] = 2
REASON_MAX: Final[int] = 200

#: 转入这些状态时 reason 必填 —— 唯一来源，判定代码只读它。
REASON_REQUIRED_TARGETS: Final[frozenset[str]] = frozenset({"at_risk", "churned"})


# --------------------------------------------------------------------------------------
# 流转表（8 行数据）
# --------------------------------------------------------------------------------------
def _action_for(from_status: str, to_status: str) -> str:
    """边的动作名：``<from>__to__<to>``。"""
    return f"{from_status}__to__{to_status}"


@dataclass(frozen=True)
class TransitionRow:
    """流转表的一行（工单：「流转表写成数据结构」）。

    Attributes:
        from_status: 源状态。
        to_status: 目标状态。
        reason_policy: ``"required"`` 或 ``"optional"``。
        description: 买家可见的中文说明（README 流转表直接用这一列）。
    """

    from_status: str
    to_status: str
    reason_policy: str = "optional"
    description: str = ""

    @property
    def action(self) -> str:
        """该边的动作名。"""
        return _action_for(self.from_status, self.to_status)

    @property
    def reason_required(self) -> bool:
        """``True`` 表示进入该目标必须先填 reason。"""
        return self.reason_policy == "required"

    def as_dict(self) -> dict[str, Any]:
        """可 JSON 序列化形式（README / fixtures / 测试共用）。"""
        return {
            "from_status": self.from_status,
            "to_status": self.to_status,
            "action": self.action,
            "reason_policy": self.reason_policy,
            "reason_required": self.reason_required,
            "description": self.description,
        }


#: **唯一的流转事实来源**：工单点名的 8 条合法流转，逐条声明。
LEGAL_TRANSITIONS: Final[tuple[TransitionRow, ...]] = (
    TransitionRow(
        "prospect",
        "signing",
        "optional",
        "潜客进入签约流程（合同审批中）",
    ),
    TransitionRow(
        "signing",
        "prospect",
        "optional",
        "签约失败或客户暂时搁置，退回潜客池",
    ),
    TransitionRow(
        "signing",
        "active",
        "optional",
        "合同生效、企业正式入驻，会员权益开始计算",
    ),
    TransitionRow(
        "active",
        "at_risk",
        "required",
        "经营或续约出现风险，转入流失预警（必填原因）",
    ),
    TransitionRow(
        "at_risk",
        "active",
        "optional",
        "风险解除，恢复在驻",
    ),
    TransitionRow(
        "active",
        "churned",
        "required",
        "会员流失/退租（必填原因）",
    ),
    TransitionRow(
        "at_risk",
        "churned",
        "required",
        "预警未能挽回，最终流失（必填原因）",
    ),
    TransitionRow(
        "churned",
        "signing",
        "optional",
        "老会员回流，重新进入签约流程",
    ),
)


def _reason_validator(payload: Mapping[str, Any]) -> list[str]:
    """``lifecycle`` 动作的入参校验（reason 规则统一在这里）。

    由内核在**角色检查之后、守卫之前**调用，所以缺 reason 一定得到
    ``InvalidPayload`` -> 422，而不是 409 或 500。
    """
    return validate_reason(
        target_status=payload.get("to_status"),
        reason=payload.get("reason"),
    )


#: 声明式状态机：所有边都由 :data:`LEGAL_TRANSITIONS` 展开，没有任何手工 if 分支。
COMPANY_LIFECYCLE: Final[Machine] = Machine(
    name="company_lifecycle",
    states=[(code, STATE_LABELS[code]) for code in STATES],
    initial_state=INITIAL_STATE,
    terminal_states=list(TERMINAL_STATES),
    # 每个合法边都挂同一个 reason 校验器：套件要求 ``validators`` 的键必须是表里真实存在的
    # 动作名，所以这里由表展开，而不是写死一个 ``"lifecycle"`` 动作。
    validators={_action_for(row.from_status, row.to_status): _reason_validator for row in LEGAL_TRANSITIONS},
    transitions=[
        Transition(
            state=row.from_status,
            action=row.action,
            to_state=row.to_status,
            editable_fields=frozenset({"name", "uscc", "industry_code"}),
            description=row.description,
        )
        for row in LEGAL_TRANSITIONS
    ],
)


# --------------------------------------------------------------------------------------
# 由表导出的查询（409 details / README / 前端菜单共用）
# --------------------------------------------------------------------------------------
def allowed_targets(from_status: str) -> tuple[str, ...]:
    """返回 ``from_status`` 允许跳转的目标状态（按 STATES 声明顺序，稳定）。

    Unknown 状态返回空元组（调用方应先校验状态词表）。

    Examples:
        >>> allowed_targets("prospect")
        ('signing',)
        >>> allowed_targets("active")
        ('at_risk', 'churned')
        >>> allowed_targets("churned")
        ('signing',)
        >>> allowed_targets("nope")
        ()
    """
    allowed = {row.to_status for row in LEGAL_TRANSITIONS if row.from_status == from_status}
    return tuple(code for code in STATES if code in allowed)


def allowed_targets_map() -> dict[str, list[str]]:
    """整张表的"当前状态 → 允许目标"映射（README 表格与 409 details 同源）。"""
    return {code: list(allowed_targets(code)) for code in STATES}


def action_for(from_status: str, to_status: str) -> str:
    """返回一条合法边的动作名；非法边也返回名字（是否合法由表判定，不由本函数判定）。"""
    return _action_for(from_status, to_status)


def target_for_action(from_status: str, action: str) -> str:
    """由 ``(状态, 动作)`` 反查目标状态；未知组合返回空串。"""
    if from_status not in STATES:
        return ""
    prefix = f"{from_status}__to__"
    if not action.startswith(prefix):
        return ""
    target = action[len(prefix) :]
    return target if target in STATES else ""


def reason_policy_for(to_status: str) -> str:
    """返回转入 ``to_status`` 的 reason 策略（``required`` / ``optional`` / 未知目标 ``unknown``）。"""
    if to_status not in STATES:
        return "unknown"
    return "required" if to_status in REASON_REQUIRED_TARGETS else "optional"


def transition_table_rows() -> list[dict[str, Any]]:
    """流转表的可序列化行（README 由它渲染，测试由它断言 8 条）。"""
    return [row.as_dict() for row in LEGAL_TRANSITIONS]


# --------------------------------------------------------------------------------------
# 入参校验：reason
# --------------------------------------------------------------------------------------
def validate_reason(*, target_status: Any, reason: Any) -> list[str]:
    """校验 ``reason``：转入 at_risk / churned 时必填且 2–200 字，其余可选但同样限长。

    返回错误字符串列表（空表示通过）——与套件的 ``PayloadValidator`` 契约一致，
    错误文本会进入 422 响应的 ``error.details.errors``。

    Examples:
        >>> validate_reason(target_status="churned", reason=None)
        ['转入 churned 时必须填写 reason（2–200 字），错误码 CRM_LIFECYCLE_REASON_REQUIRED']
        >>> validate_reason(target_status="churned", reason="合同到期未续约")
        []
        >>> validate_reason(target_status="active", reason="")
        []
        >>> validate_reason(target_status="active", reason="短") == []
        True
        >>> len(validate_reason(target_status="active", reason="x" * 300))
        1
    """
    required = isinstance(target_status, str) and target_status in REASON_REQUIRED_TARGETS

    if reason is None:
        text = ""
    elif isinstance(reason, str):
        text = reason.strip()
    else:
        return [f"reason 必须是字符串，收到 {type(reason).__name__}（{LIFECYCLE_REASON_REQUIRED}）"]

    if not text:
        if required:
            return [
                f"转入 {target_status} 时必须填写 reason（{REASON_MIN}–{REASON_MAX} 字），"
                f"错误码 {LIFECYCLE_REASON_REQUIRED}"
            ]
        return []

    if len(text) < REASON_MIN:
        return [
            f"reason 至少 {REASON_MIN} 个字（当前 {len(text)} 个），错误码 {LIFECYCLE_REASON_REQUIRED}"
        ]
    if len(text) > REASON_MAX:
        return [
            f"reason 最多 {REASON_MAX} 个字（当前 {len(text)} 个），错误码 {LIFECYCLE_REASON_REQUIRED}"
        ]
    return []


# --------------------------------------------------------------------------------------
# 决策入口（服务层与测试都用它；不碰数据库）
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class LifecycleRequest:
    """一次生命周期流转请求（工单入参：``to_status``、``reason``）。

    Attributes:
        to_status: 目标状态。
        reason: 变更原因；转入 at_risk / churned 时必填。
        actor_id: 操作人（写入审计事件）。
        roles: 调用者角色集合（本表未声明 required_roles，所以任何已认证主体都可发起）。
    """

    to_status: str
    reason: str | None = None
    actor_id: str = "system"
    roles: frozenset[str] = field(default_factory=frozenset)


def lifecycle_attempt(
    current_status: str,
    request: LifecycleRequest,
    *,
    now: Any = None,
) -> Outcome:
    """纯决策：给定当前状态与请求，返回套件的类型化结果（不写库）。

    判定顺序由 :meth:`fsm.Machine.attempt` 固定：状态词表 → 边是否存在（409）→
    角色（403）→ 入参（422）→ 守卫。

    Args:
        current_status: 企业当前状态。
        request: 流转请求。
        now: 可注入时钟（测试用）。

    Returns:
        :class:`fsm.Ok` / :class:`fsm.IllegalTransition` / :class:`fsm.InvalidPayload`。

    Examples:
        >>> outcome = lifecycle_attempt("churned", LifecycleRequest("signing", reason="回流", actor_id="u1"))
        >>> type(outcome).__name__, outcome.new_state
        ('Ok', 'signing')
        >>> lifecycle_attempt("active", LifecycleRequest("signing", actor_id="u1")).http_status
        409
        >>> lifecycle_attempt("active", LifecycleRequest("churned", actor_id="u1")).http_status
        422
    """
    action = _action_for(current_status, request.to_status) if current_status in STATES else "lifecycle"
    kwargs: dict[str, Any] = {
        "payload": {"to_status": request.to_status, "reason": request.reason},
        "context": {},
        "note": request.reason,
        "actor_id": request.actor_id,
    }
    if now is not None:
        kwargs["now"] = now
    return COMPANY_LIFECYCLE.attempt(
        current_status,
        action,
        request.roles,
        **kwargs,
    )
