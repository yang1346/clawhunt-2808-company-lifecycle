"""企业对象 HTTP 接口（工单 S2-CRM-017）。

路由（工单只点名一个，其余按同一资源补齐，便于买家自测）::

    POST   /api/crm/companies                    创建（规范化 + 校验）
    GET    /api/crm/companies/{id}               查询
    PATCH  /api/crm/companies/{id}               更新（规范化 + 校验）
    POST   /api/crm/companies/{id}/lifecycle     生命周期流转（本单核心）
    GET    /api/crm/companies/{id}/lifecycle     审计事件列表
    GET    /api/crm/lifecycle/table              流转表（供前端/审核员核对）

状态码约定（工单指定）::

    200  流转成功 / 查询成功
    201  创建成功
    404  企业不存在或不属于当前租户
    409  非法流转（error.code = CRM_LIFECYCLE_INVALID_TRANSITION，details.allowed 列出允许目标）
    422  字段校验失败（CRM_COMPANY_NAME_INVALID / CRM_USCC_INVALID / CRM_INDUSTRY_INVALID）
         或转入 at_risk/churned 未填 reason（CRM_LIFECYCLE_REASON_REQUIRED）
    401  缺少身份头（S2-IAM 接口桩）

错误信封统一为 ``{"error": {"code", "message", "details"}}``（沿用套件 ``app/errors.py``）。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.deps import CurrentUser
from app.routers.resources import get_session
from app.services import NotFound as ResourceNotFound
from crm.lifecycle import (
    STATE_LABELS,
    STATES,
    allowed_targets_map,
    transition_table_rows,
)
from crm.service import (
    LifecycleRejected,
    NotFound,
    ValidationFailed,
    change_lifecycle,
    create_company,
    get_company,
    list_lifecycle_events,
    update_company,
)
from crm.validation.industry import load_industry_dict

__all__ = ["router"]

SessionDep = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/api/crm", tags=["crm-companies"])


def _http(exc: Exception) -> HTTPException:
    """把服务层的类型化异常翻译成统一信封的 HTTPException。"""
    if isinstance(exc, ValidationFailed):
        return HTTPException(
            status_code=422,
            detail={"code": exc.code, "message": exc.message, "details": exc.details()},
        )
    if isinstance(exc, LifecycleRejected):
        return HTTPException(
            status_code=exc.http_status,
            detail={"code": exc.code, "message": str(exc), "details": exc.details()},
        )
    if isinstance(exc, (NotFound, ResourceNotFound)):
        rid = getattr(exc, "resource_id", "")
        return HTTPException(
            status_code=404,
            detail={
                "code": "RESOURCE_NOT_FOUND",
                "message": f"企业 {rid} 不存在或不属于当前组织",
            },
        )
    raise exc  # pragma: no cover - 其它异常交给 500 处理器


@router.get("/lifecycle/table", summary="生命周期流转表（8 条合法流转）")
def lifecycle_table() -> dict[str, Any]:
    """返回声明式流转表与"当前状态 → 允许目标"映射。

    这张表就是 409 响应里 ``details.allowed`` 的来源，前端可以据此渲染操作菜单。
    """
    return {
        "states": [{"code": c, "label": STATE_LABELS[c]} for c in STATES],
        "transitions": transition_table_rows(),
        "allowed_targets": allowed_targets_map(),
        "legal_count": len(transition_table_rows()),
    }


@router.get("/industry/dict", summary="GB/T 4754-2017 行业字典（门类 + 大类）")
def industry_dict() -> dict[str, Any]:
    """返回内置行业字典摘要（门类 20 / 大类 97 + 完整代码表）。"""
    table = load_industry_dict()
    return table.as_dict()


@router.post("/companies", status_code=status.HTTP_201_CREATED, summary="创建企业")
def create(
    body: dict[str, Any],
    principal: CurrentUser,
    session: SessionDep,
) -> dict[str, Any]:
    """创建企业：名称 / USCC / 行业代码先规范化与校验，再落库到 ``prospect``。

    422 时 ``details.fields`` 逐字段给出错误码与中文说明；若 ``O``→``0`` 能修好代码，
    ``details.fix_candidate`` 给出建议值（不自动改）。
    """
    try:
        row = create_company(
            session,
            org_id=principal.org_id,
            actor_id=principal.actor_id,
            name=body.get("name"),
            uscc=body.get("uscc"),
            industry_code=body.get("industry_code"),
        )
    except ValidationFailed as exc:
        http_exc = _http(exc)
        # 把"建议值"一并带给前端（例如 USCC 里的 O 应写成 0）。
        details = dict(http_exc.detail.get("details") or {})
        if "uscc" in body:
            from crm.validation.uscc import validate_uscc

            candidate = validate_uscc(body.get("uscc")).fix_candidate
            if candidate:
                details["fix_candidate"] = {"uscc": candidate}
        http_exc.detail["details"] = details
        raise http_exc from exc
    except LifecycleRejected as exc:  # pragma: no cover - create 不产生流转
        raise _http(exc) from exc
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CRM_COMPANY_USCC_DUPLICATE",
                "message": "同一组织下该统一社会信用代码已存在",
                "details": {"uscc": body.get("uscc")},
            },
        ) from exc
    return row.as_dict()


@router.get("/companies/{company_id}", summary="查询企业")
def get_one(company_id: str, principal: CurrentUser, session: SessionDep) -> dict[str, Any]:
    """按 id 查询（租户隔离；不存在与跨租户都回 404）。"""
    try:
        row = get_company(session, org_id=principal.org_id, company_id=company_id)
    except NotFound as exc:
        raise _http(exc) from exc
    return row.as_dict()


@router.patch("/companies/{company_id}", summary="更新企业字段")
def patch(
    company_id: str,
    body: dict[str, Any],
    principal: CurrentUser,
    session: SessionDep,
) -> dict[str, Any]:
    """更新名称 / USCC / 行业代码（走与创建相同的规范化与校验）。"""
    try:
        row = update_company(
            session,
            org_id=principal.org_id,
            actor_id=principal.actor_id,
            company_id=company_id,
            name=body.get("name"),
            uscc=body.get("uscc"),
            industry_code=body.get("industry_code"),
        )
    except NotFound as exc:
        raise _http(exc) from exc
    except ValidationFailed as exc:
        raise _http(exc) from exc
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CRM_COMPANY_USCC_DUPLICATE",
                "message": "同一组织下该统一社会信用代码已存在",
            },
        ) from exc
    return row.as_dict()


@router.post("/companies/{company_id}/lifecycle", summary="生命周期流转（本单核心接口）")
def lifecycle(
    company_id: str,
    body: dict[str, Any],
    principal: CurrentUser,
    session: SessionDep,
    x_reason: Annotated[str | None, Header(alias="X-Reason")] = None,
) -> dict[str, Any]:
    """执行一次状态流转。

    请求体（工单入参）：``{"to_status": "churned", "reason": "合同到期未续约"}``。

    * 合法流转 → ``200``，响应含 ``from_status`` / ``to_status`` / ``lifecycle_changed_at``；
    * 非法流转 → ``409``，``error.code = CRM_LIFECYCLE_INVALID_TRANSITION``，
      ``error.details.allowed`` 列出**当前状态**允许的目标（例如 ``active`` → ``["at_risk","churned"]``）；
    * 转入 ``at_risk`` / ``churned`` 未填 reason → ``422``，
      ``error.code = CRM_LIFECYCLE_REASON_REQUIRED``。

    缺 ``to_status`` 或 ``to_status`` 不在状态词表内，都按"非法流转"回 409 并附允许目标，
    这样前端拿到的永远是同一份可操作菜单。
    """
    to_status = body.get("to_status")
    raw_reason = body.get("reason")
    reason = x_reason if raw_reason is None and x_reason is not None else raw_reason

    try:
        applied = change_lifecycle(
            session,
            org_id=principal.org_id,
            actor_id=principal.actor_id,
            company_id=company_id,
            to_status="" if to_status is None else str(to_status),
            reason=reason if reason is None else str(reason),
            roles=principal.roles,
        )
    except NotFound as exc:
        raise _http(exc) from exc
    except LifecycleRejected as exc:
        raise _http(exc) from exc
    return applied.as_dict()


@router.get("/companies/{company_id}/lifecycle", summary="生命周期审计事件")
def lifecycle_events(
    company_id: str,
    principal: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """返回该企业的审计事件（含每条 ``from_status`` / ``to_status``）。"""
    try:
        events = list_lifecycle_events(
            session, org_id=principal.org_id, company_id=company_id
        )
    except NotFound as exc:
        raise _http(exc) from exc
    return {"items": events[-limit:], "total": len(events)}
