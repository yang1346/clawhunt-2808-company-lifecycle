"""企业对象规范化 + 业务校验 + 生命周期流转（工单 S2-CRM-017 服务层）。

本模块把三块纯函数接到企业 service 的**创建 / 更新**路径上，并实现生命周期流转：

=========================  ==========================================================
入口                        行为
=========================  ==========================================================
``normalize_company_fields`` 名称 / 信用代码 / 行业代码的规范化 + 校验，返回结构化结果
``create_company``         校验 → 落库（初始状态 ``prospect``）→ 写审计事件
``update_company``         校验 → 更新 → 字段变化也写审计事件
``change_lifecycle``       声明式流转（409 / 422 / 403）→ 写 ``lifecycle_changed_at`` + 审计事件
=========================  ==========================================================

错误码（工单指定）
------------------
=============================  ==============  ========================================
情形                            HTTP            错误码
=============================  ==============  ========================================
名称规范化后不在 2–200          ``422``         ``CRM_COMPANY_NAME_INVALID``
USCC 不合规                     ``422``         ``CRM_USCC_INVALID``
行业代码不在 GB/T 4754 字典     ``422``         ``CRM_INDUSTRY_INVALID``
非法生命周期流转                ``409``         ``CRM_LIFECYCLE_INVALID_TRANSITION``
转入 at_risk/churned 无 reason  ``422``         ``CRM_LIFECYCLE_REASON_REQUIRED``
=============================  ==============  ========================================

服务层只管事务边界与落库；所有业务判断都在 ``crm/validation/*`` 与 ``crm/lifecycle.py``
的纯函数里，因此可以脱离数据库单测（见 ``tests/test_crm_validation.py``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crm.lifecycle import (
    COMPANY_LIFECYCLE,
    LIFECYCLE_INVALID_TRANSITION,
    LIFECYCLE_REASON_REQUIRED,
    INITIAL_STATE,
    LifecycleRequest,
    STATES,
    STATE_LABELS,
    allowed_targets,
    lifecycle_attempt,
)
from crm.models import Company, CompanyLifecycleEvent, as_utc
from crm.validation.industry import validate_industry
from crm.validation.normalize import normalize_company_name
from crm.validation.uscc import validate_uscc
from fsm import IllegalTransition, InvalidPayload, Ok, utcnow

__all__ = [
    "FieldError",
    "ValidationFailed",
    "NormalizedCompany",
    "normalize_company_fields",
    "create_company",
    "update_company",
    "get_company",
    "change_lifecycle",
    "list_lifecycle_events",
    "LifecycleApplied",
]


# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class FieldError:
    """一个字段级的错误（映射到 422 响应 ``error.details.fields``）。"""

    field: str
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        """可 JSON 序列化形式。"""
        return {"field": self.field, "code": self.code, "message": self.message}


class ValidationFailed(Exception):
    """字段校验失败 -> 422。

    ``code`` 取第一条错误的错误码（工单每类字段一个码），``errors`` 保留全部，
    便于前端一次把所有问题标出来。
    """

    def __init__(self, errors: Sequence[FieldError]) -> None:
        if not errors:
            raise ValueError("ValidationFailed 需要至少一条错误")
        self.errors = tuple(errors)
        self.code = self.errors[0].code
        self.http_status = 422
        self.message = "；".join(e.message for e in self.errors)
        super().__init__(self.message)

    def details(self) -> dict[str, Any]:
        """422 响应里的 ``details``。"""
        return {"fields": [e.as_dict() for e in self.errors], "code": self.code}


class NotFound(Exception):
    """企业不存在或不属于当前租户 -> 404（两者故意不可区分，避免泄露 id 存在性）。"""

    def __init__(self, resource_id: str) -> None:
        self.resource_id = resource_id
        super().__init__(f"企业 {resource_id} 不存在或不属于当前组织")


class LifecycleRejected(Exception):
    """生命周期流转被拒（409 / 422 / 403），携带类型化结果供路由器翻译。"""

    def __init__(
        self,
        outcome: IllegalTransition | InvalidPayload,
        *,
        current_status: str,
        to_status: str,
    ) -> None:
        self.outcome = outcome
        self.current_status = current_status
        self.to_status = to_status
        self.http_status = outcome.http_status
        self.code = (
            LIFECYCLE_INVALID_TRANSITION
            if isinstance(outcome, IllegalTransition)
            else outcome.code
        )
        super().__init__(outcome.message)

    def details(self) -> dict[str, Any]:
        """响应 ``error.details``：非法流转列出当前状态允许的目标（工单硬要求）。"""
        outcome = self.outcome
        if isinstance(outcome, IllegalTransition):
            allowed = list(allowed_targets(self.current_status))
            return {
                "current_status": self.current_status,
                "to_status": self.to_status,
                "allowed": allowed,
                "allowed_targets": allowed,
                "allowed_actions": list(outcome.allowed_actions),
                "state_labels": STATE_LABELS,
            }
        return {
            "current_status": self.current_status,
            "to_status": self.to_status,
            "errors": list(outcome.errors),
        }


# --------------------------------------------------------------------------------------
# Normalization + validation of the three company fields
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class NormalizedCompany:
    """规范化 + 校验后的企业字段。

    ``errors`` 非空时调用方必须拒绝请求（422）；``name_result`` / ``uscc_result`` /
    ``industry_result`` 保留完整证据，方便前端提示"建议值"（如 ``O``→``0``）。
    """

    name: str = ""
    uscc: str = ""
    industry_code: str = ""
    errors: tuple[FieldError, ...] = ()
    name_result: Any = None
    uscc_result: Any = None
    industry_result: Any = None
    applied_rules: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """``True`` 表示三个字段都合规，可以落库。"""
        return not self.errors

    def as_dict(self) -> dict[str, Any]:
        """可 JSON 序列化形式（测试与 CLI 共用）。"""
        return {
            "name": self.name,
            "uscc": self.uscc,
            "industry_code": self.industry_code,
            "applied_rules": list(self.applied_rules),
            "errors": [e.as_dict() for e in self.errors],
        }


def normalize_company_fields(
    *,
    name: Any = None,
    uscc: Any = None,
    industry_code: Any = None,
    require_name: bool = True,
    require_uscc: bool = False,
    require_industry: bool = False,
) -> NormalizedCompany:
    """规范化并校验企业名称 / 统一社会信用代码 / 行业代码（纯函数，不碰数据库）。

    这是「创建 / 更新路径」上唯一的校验入口：线索与合同侧调用
    :func:`crm.validation.normalize.normalize_company_name` 得到同一个 ``name``，
    因此三处写进库的名称格式永远一致。

    Args:
        name: 原始企业名称。
        uscc: 原始统一社会信用代码。
        industry_code: 原始行业代码。
        require_name: 名称是否必填（更新时可以只改某一个字段）。
        require_uscc: USCC 是否必填。
        require_industry: 行业代码是否必填。

    Returns:
        :class:`NormalizedCompany`；``errors`` 非空即应回 422。

    Examples:
        >>> r = normalize_company_fields(name=" 示例科技(上海)有限公司 ", uscc="91310115MA1K2X3Y3D", industry_code="i65")
        >>> r.ok, r.name, r.uscc, r.industry_code
        (True, '示例科技（上海）有限公司', '91310115MA1K2X3Y3D', 'I65')
        >>> r.applied_rules
        ('strip', 'brackets')
        >>> normalize_company_fields(name="x").errors[0].code
        'CRM_COMPANY_NAME_INVALID'
        >>> normalize_company_fields(name="示例科技", uscc="12345").errors[0].code
        'CRM_USCC_INVALID'
        >>> normalize_company_fields(name="示例科技", industry_code="A99").errors[0].code
        'CRM_INDUSTRY_INVALID'
    """
    errors: list[FieldError] = []

    # -- 名称 -------------------------------------------------------------
    has_name = name is not None and str(name).strip() != ""
    name_result = normalize_company_name(None if name is None else str(name))
    normalized_name = name_result.name if name_result.ok else ""
    if not has_name and require_name:
        errors.append(
            FieldError(
                "name",
                "CRM_COMPANY_NAME_INVALID",
                "企业名称不能为空（2–200 字）",
            )
        )
    elif has_name and not name_result.ok:
        for issue in name_result.issues:
            errors.append(FieldError("name", issue["code"], issue["message"]))

    # -- USCC -------------------------------------------------------------
    has_uscc = uscc is not None and str(uscc).strip() != ""
    uscc_result = validate_uscc(None if uscc is None else str(uscc))
    normalized_uscc = uscc_result.normalized if uscc_result.valid else ""
    if not has_uscc and require_uscc:
        errors.append(FieldError("uscc", "CRM_USCC_INVALID", "统一社会信用代码不能为空"))
    elif has_uscc and not uscc_result.valid:
        for issue in uscc_result.issues:
            if issue["severity"] == "error":
                errors.append(FieldError("uscc", "CRM_USCC_INVALID", issue["message"]))

    # -- 行业代码 -----------------------------------------------------------
    has_industry = industry_code is not None and str(industry_code).strip() != ""
    industry_result = validate_industry(None if industry_code is None else str(industry_code))
    normalized_industry = industry_result.normalized if industry_result.valid else ""
    if not has_industry and require_industry:
        errors.append(
            FieldError("industry_code", "CRM_INDUSTRY_INVALID", "行业代码不能为空")
        )
    elif has_industry and not industry_result.valid:
        errors.append(
            FieldError("industry_code", "CRM_INDUSTRY_INVALID", industry_result.message)
        )

    return NormalizedCompany(
        name=normalized_name,
        uscc=normalized_uscc,
        industry_code=normalized_industry,
        errors=tuple(errors),
        name_result=name_result,
        uscc_result=uscc_result,
        industry_result=industry_result,
        applied_rules=name_result.applied_rules if name_result else (),
    )


# --------------------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------------------
def _scope(session: Session, org_id: str):
    """租户范围条件（``org_id`` 只能来自身份，不能来自请求体）。"""
    return [Company.org_id == org_id, Company.deleted_at.is_(None)]


def get_company(session: Session, *, org_id: str, company_id: str) -> Company:
    """按 id 取企业（租户隔离 + 软删除过滤）。

    Raises:
        NotFound: 不存在或属于其它租户。
    """
    row = session.execute(
        select(Company).where(Company.id == company_id).where(*_scope(session, org_id))
    ).scalar_one_or_none()
    if row is None:
        raise NotFound(company_id)
    return row


def _next_seq(session: Session, company_id: str) -> int:
    """该企业下一条审计事件序号（从 1 开始，连续递增）。"""
    existing = session.execute(
        select(CompanyLifecycleEvent.seq)
        .where(CompanyLifecycleEvent.company_id == company_id)
        .order_by(CompanyLifecycleEvent.seq.desc())
        .limit(1)
    ).scalar_one_or_none()
    return int(existing or 0) + 1


def create_company(
    session: Session,
    *,
    org_id: str,
    actor_id: str,
    name: Any,
    uscc: Any = None,
    industry_code: Any = None,
    company_id: str | None = None,
    now: datetime | None = None,
) -> Company:
    """创建企业：先校验三个字段，再落库到初始状态 ``prospect``。

    Raises:
        ValidationFailed: 任一字段不合规（422）。
        IntegrityError 包装：``uscc`` 在同一 ``org_id`` 下重复 -> 409 由路由器处理。
    """
    result = normalize_company_fields(
        name=name, uscc=uscc, industry_code=industry_code, require_name=True
    )
    if not result.ok:
        raise ValidationFailed(result.errors)

    when = now or utcnow()
    row = Company(
        id=company_id,
        org_id=org_id,
        name=result.name,
        name_match_key=result.name_result.match_key,
        uscc=result.uscc or None,
        industry_code=result.industry_code or None,
        status=INITIAL_STATE,
        lifecycle_changed_at=when,
        created_by=actor_id,
        created_at=when,
        updated_at=when,
    )
    session.add(row)
    session.flush()

    session.add(
        CompanyLifecycleEvent(
            company_id=row.id,
            seq=1,
            action="create",
            from_status="",
            to_status=INITIAL_STATE,
            actor_id=actor_id,
            note="创建企业",
            created_at=when,
        )
    )
    session.flush()
    return row


def update_company(
    session: Session,
    *,
    org_id: str,
    actor_id: str,
    company_id: str,
    name: Any = None,
    uscc: Any = None,
    industry_code: Any = None,
    now: datetime | None = None,
) -> Company:
    """更新企业字段：只校验本次真正要改的字段，改动写一条审计事件。

    Raises:
        NotFound: 企业不存在。
        ValidationFailed: 字段不合规（422）。
    """
    row = get_company(session, org_id=org_id, company_id=company_id)
    result = normalize_company_fields(
        name=name,
        uscc=uscc,
        industry_code=industry_code,
        require_name=False,
    )
    if not result.ok:
        raise ValidationFailed(result.errors)

    when = now or utcnow()
    changed: list[str] = []
    if name is not None and str(name).strip() != "":
        if row.name != result.name:
            row.name = result.name
            row.name_match_key = result.name_result.match_key
            changed.append("name")
    if uscc is not None and str(uscc).strip() != "":
        if row.uscc != (result.uscc or None):
            row.uscc = result.uscc or None
            changed.append("uscc")
    if industry_code is not None and str(industry_code).strip() != "":
        if row.industry_code != (result.industry_code or None):
            row.industry_code = result.industry_code or None
            changed.append("industry_code")

    if changed:
        row.updated_at = when
        session.add(
            CompanyLifecycleEvent(
                company_id=row.id,
                seq=_next_seq(session, row.id),
                action="update",
                from_status=row.status,
                to_status=row.status,
                actor_id=actor_id,
                note="更新字段：" + "、".join(changed),
                created_at=when,
            )
        )
        session.flush()
    return row


# --------------------------------------------------------------------------------------
# Lifecycle
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class LifecycleApplied:
    """一次成功的流转结果（路由器直接序列化）。"""

    company_id: str
    from_status: str
    to_status: str
    action: str
    lifecycle_changed_at: datetime
    event_seq: int
    allowed_targets: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        """422/200 响应体形状。"""
        return {
            "id": self.company_id,
            "status": self.to_status,
            "status_label": STATE_LABELS.get(self.to_status, self.to_status),
            "from_status": self.from_status,
            "to_status": self.to_status,
            "action": self.action,
            "lifecycle_changed_at": self.lifecycle_changed_at.isoformat(),
            "event_seq": self.event_seq,
            "allowed_targets": list(allowed_targets(self.to_status)),
        }


def change_lifecycle(
    session: Session,
    *,
    org_id: str,
    actor_id: str,
    company_id: str,
    to_status: str,
    reason: str | None = None,
    roles: Iterable[str] = (),
    now: datetime | None = None,
) -> LifecycleApplied:
    """执行一次生命周期流转（工单核心接口的服务层）。

    流程：租户内取行 → 声明式状态机判定 → 写 ``status`` + ``lifecycle_changed_at``
    → 写且仅写一条审计事件。

    Raises:
        NotFound: 企业不存在或属于其它租户。
        LifecycleRejected: 非法流转（409）或缺 reason（422）。

    Examples:
        >>> # 见 tests/test_criteria_03.py / test_criteria_04.py 的真实 HTTP 断言
    """
    row = get_company(session, org_id=org_id, company_id=company_id)
    current = row.status
    when = now or utcnow()

    request = LifecycleRequest(
        to_status=str(to_status or ""),
        reason=reason,
        actor_id=actor_id,
        roles=frozenset(roles),
    )
    outcome = lifecycle_attempt(current, request, now=when)
    if isinstance(outcome, InvalidPayload):
        # 套件的 InvalidPayload 默认码是通用的 FSM_INVALID_PAYLOAD；本单工单指定
        # reason 类 422 必须回 CRM_LIFECYCLE_REASON_REQUIRED，所以在这里换成业务码
        # （不改套件内核，内核只负责"入参不合规 -> 422"这一层语义）。
        outcome = InvalidPayload(
            action=outcome.action,
            errors=outcome.errors,
            code=LIFECYCLE_REASON_REQUIRED,
            details=dict(outcome.details),
        )
    if not isinstance(outcome, Ok):
        raise LifecycleRejected(outcome, current_status=current, to_status=request.to_status)

    row.status = outcome.new_state
    row.lifecycle_changed_at = when
    row.updated_at = when
    seq = _next_seq(session, row.id)
    session.add(
        CompanyLifecycleEvent(
            company_id=row.id,
            seq=seq,
            action=outcome.event.action,
            from_status=outcome.event.from_status,
            to_status=outcome.event.to_status,
            actor_id=actor_id,
            note=reason,
            created_at=when,
        )
    )
    # 乐观锁：只有当库里状态仍是本次读到的 current 时才落库。两个请求并发流转同一家
    # 企业时，后到者的 UPDATE 命中 0 行，于是回 409 而不是写出"事件链不连续"的数据。
    updated = session.execute(
        update(Company)
        .where(Company.id == row.id)
        .where(Company.status == current)
        .values(status=outcome.new_state, lifecycle_changed_at=when, updated_at=when)
    ).rowcount
    if not updated:
        session.rollback()
        raise LifecycleRejected(
            IllegalTransition(
                current=current,
                action=outcome.event.action,
                allowed_actions=tuple(
                    f"{current}__to__{t}" for t in allowed_targets(current)
                ),
                detail=(
                    f"企业状态已被其它请求修改（乐观锁冲突），请重新读取后再操作；"
                    f"读到的是 {current!r}"
                ),
            ),
            current_status=current,
            to_status=request.to_status,
        )
    session.flush()
    return LifecycleApplied(
        company_id=row.id,
        from_status=current,
        to_status=outcome.new_state,
        action=outcome.event.action,
        lifecycle_changed_at=when,
        event_seq=seq,
        allowed_targets=allowed_targets(outcome.new_state),
    )


def list_lifecycle_events(
    session: Session, *, org_id: str, company_id: str
) -> list[dict[str, Any]]:
    """返回企业的审计事件（含 ``from_status`` / ``to_status``），按 seq 升序。"""
    get_company(session, org_id=org_id, company_id=company_id)  # 404 优先
    rows = session.execute(
        select(CompanyLifecycleEvent)
        .where(CompanyLifecycleEvent.company_id == company_id)
        .order_by(CompanyLifecycleEvent.seq)
    ).scalars()
    return [
        {
            "seq": r.seq,
            "action": r.action,
            "from_status": r.from_status,
            "to_status": r.to_status,
            "actor_id": r.actor_id,
            "note": r.note,
            "created_at": as_utc(r.created_at).isoformat() if r.created_at else None,
        }
        for r in rows
    ]