"""验收标准 #4 —— 转入 churned 未填 reason 返回 422（工单 S2-CRM-017）。

对应工单原文：「转入 churned 未填 reason 返回 422（测试断言）」。

主测试节点（``PLAN.md`` 第 5 节点名）::

    test_c04_api_contract

断言要点：

* ``active → churned`` 与 ``at_risk → churned`` **两条入边**都必须拦（工单说"转入 churned"，
  不区分来源状态）；
* 没填 / 空串 / 全是空格 / 只有 1 个字 / 超过 200 字 → 都是 ``422``；
* ``error.code == "CRM_LIFECYCLE_REASON_REQUIRED"``，且 ``error.code != 409 的码``
  （不能把"缺 reason"误报成"非法流转"）；
* 被拒之后状态**没有变化**，也没有多出审计事件；
* 同一批次里，``active → at_risk`` 缺 reason 同样是 422（工单同一条规则的另一个目标状态）；
* 反面：填了合法 reason 就应当 200 成功 —— 否则 422 可能只是"churned 永远走不通"的假阳性。
"""

from __future__ import annotations

import pytest

from crm.lifecycle import (
    LIFECYCLE_INVALID_TRANSITION,
    LIFECYCLE_REASON_REQUIRED,
    REASON_MAX,
    REASON_MIN,
    validate_reason,
)

from tests.helpers import make_company

#: 所有「转入 churned 的缺失/违规 reason」写法（工单只要求覆盖"未填"，
#: 这里把"看起来填了但实际上无效"的写法也一并钉住）。
INVALID_REASONS: list[tuple[str, object]] = [
    ("missing-field", None),
    ("empty-string", ""),
    ("whitespace-only", "   "),
    ("fullwidth-space-only", "\u3000\u3000"),
    ("one-char", "流"),
    ("too-long-201", "流" * (REASON_MAX + 1)),
]


def _post_lifecycle_raw(api, company_id: str, body: dict) -> object:
    """直接发原始 body，用来表达"字段完全缺失"（helper 会省略 None）。"""
    return api.post(f"/api/crm/companies/{company_id}/lifecycle", json=body)


def test_c04_api_contract(api) -> None:
    """验收标准 #4 主断言：转入 churned 不填 reason -> 422 CRM_LIFECYCLE_REASON_REQUIRED。"""
    for from_status in ("active", "at_risk"):
        company = make_company(api, status=from_status)
        events_before = len(api.events(company["id"]))

        response = _post_lifecycle_raw(api, company["id"], {"to_status": "churned"})

        assert response.status_code == 422, f"{from_status} -> churned：{response.text}"
        error = response.json()["error"]
        assert error["code"] == LIFECYCLE_REASON_REQUIRED
        assert error["code"] != LIFECYCLE_INVALID_TRANSITION, "缺 reason 不是非法流转"
        assert error["details"]["to_status"] == "churned"
        assert error["details"]["current_status"] == from_status

        # 被拒请求无副作用
        assert api.get_company(company["id"])["status"] == from_status
        assert len(api.events(company["id"])) == events_before


@pytest.mark.parametrize(
    ("label", "reason"),
    INVALID_REASONS,
    ids=[c[0] for c in INVALID_REASONS],
)
def test_c04_reason_variants_are_422(api, label: str, reason: object) -> None:
    """各种"无效 reason"写法一律 422（缺字段 / 空串 / 空白 / 过短 / 过长）。"""
    company = make_company(api, status="active")
    body: dict = {"to_status": "churned"}
    if reason is not None:
        body["reason"] = reason

    response = api.post(f"/api/crm/companies/{company['id']}/lifecycle", json=body)

    assert response.status_code == 422, f"{label}: {response.text}"
    error = response.json()["error"]
    assert error["code"] == LIFECYCLE_REASON_REQUIRED
    assert api.get_company(company["id"])["status"] == "active"


def test_c04_at_risk_also_requires_reason(api) -> None:
    """工单同一句话里的另一个目标状态：转入 at_risk 缺 reason 也是 422。"""
    company = make_company(api, status="active")
    response = _post_lifecycle_raw(api, company["id"], {"to_status": "at_risk"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == LIFECYCLE_REASON_REQUIRED
    assert api.get_company(company["id"])["status"] == "active"


def test_c04_valid_reason_succeeds(api) -> None:
    """反面对照：填了合法 reason 的 churned 流转必须 200 —— 证明 422 不是假阳性。"""
    company = make_company(api, status="active")
    reason = "合同到期未续约，已办理退租"
    response = api.lifecycle(company["id"], to_status="churned", reason=reason)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["to_status"] == "churned"
    assert api.get_company(company["id"])["status"] == "churned"
    # reason 进了审计事件
    assert api.events(company["id"])[-1]["note"] == reason

    # 边界值：恰好 2 个字可以过
    other = make_company(api, status="active")
    assert api.lifecycle(other["id"], to_status="churned", reason="流失").status_code == 200

    # 边界值：恰好 200 个字可以过
    third = make_company(api, status="active")
    assert (
        api.lifecycle(third["id"], to_status="churned", reason="流" * REASON_MAX).status_code
        == 200
    )


def test_c04_reason_rule_is_declared_in_table() -> None:
    """reason 必填是**流转表里的数据**（reason_policy），不是散落的 if 判断。"""
    assert REASON_MIN == 2 and REASON_MAX == 200
    assert validate_reason(target_status="churned", reason=None)
    assert validate_reason(target_status="at_risk", reason="  ")
    assert validate_reason(target_status="churned", reason="合同到期未续约") == []
    assert validate_reason(target_status="signing", reason=None) == []
    assert validate_reason(target_status="active", reason=None) == []


# --------------------------------------------------------------------------------------
# 补充覆盖：reason 规则在真实系统里的边界（都是工单这句话的直接推论）
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("length", [REASON_MIN, 3, 50, 199, REASON_MAX])
def test_c04_reason_length_boundaries_accepted(api, length: int) -> None:
    """2–200 字全部接受（含两个端点），证明 422 只在**越界**时触发，不是"有 reason 就拒"。"""
    company = make_company(api, status="active")
    reason = "流" * length
    response = api.lifecycle(company["id"], to_status="churned", reason=reason)
    assert response.status_code == 200, (length, response.text)
    assert api.get_company(company["id"])["status"] == "churned"
    # reason 原文进了审计事件，不被截断
    assert api.events(company["id"])[-1]["note"] == reason


@pytest.mark.parametrize("length", [0, 1, REASON_MAX + 1, REASON_MAX + 50])
def test_c04_reason_length_boundaries_rejected(api, length: int) -> None:
    """越界一律 422，且状态与事件都没有变化。"""
    company = make_company(api, status="at_risk")
    before = len(api.events(company["id"]))
    response = api.lifecycle(company["id"], to_status="churned", reason="流" * length)
    assert response.status_code == 422, (length, response.text)
    assert response.json()["error"]["code"] == LIFECYCLE_REASON_REQUIRED
    assert api.get_company(company["id"])["status"] == "at_risk"
    assert len(api.events(company["id"])) == before


def test_c04_reason_validated_before_transition_legality(api) -> None:
    """入参校验发生在流转合法性之后：非法流转即使带 reason 也必须是 409（不是 422）。

    这条钉住判定顺序 —— 若把 reason 校验提到流转判定之前，非法流转会被误报成 422，
    前端就无法区分"这条路不通"和"你的原因没填"。
    """
    company = make_company(api, status="prospect")
    # prospect -> churned 不在表里；即便带了合法 reason 也必须是 409
    response = api.lifecycle(company["id"], to_status="churned", reason="这理由本身是合法的")
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == LIFECYCLE_INVALID_TRANSITION
    assert response.json()["error"]["details"]["allowed"] == ["signing"]


def test_c04_reason_required_on_every_churned_entry_edge(api) -> None:
    """转入 churned 的**每一条**入边都要求 reason（active→churned 与 at_risk→churned）。"""
    from crm.lifecycle import LEGAL_TRANSITIONS

    entries = [r for r in LEGAL_TRANSITIONS if r.to_status == "churned"]
    assert {r.from_status for r in entries} == {"active", "at_risk"}
    for row in entries:
        assert row.reason_required is True, row
        company = make_company(api, status=row.from_status)
        assert api.lifecycle(company["id"], to_status="churned").status_code == 422
        ok = api.lifecycle(company["id"], to_status="churned", reason="覆盖每条入边")
        assert ok.status_code == 200, (row.from_status, ok.text)


def test_c04_reason_is_optional_for_non_risk_targets(api) -> None:
    """反过来：非 at_risk/churned 的目标不因缺 reason 被拦（否则就是过度拦截）。"""
    company = make_company(api, status="prospect")
    assert api.lifecycle(company["id"], to_status="signing", reason=None).status_code == 200
    assert api.lifecycle(company["id"], to_status="active", reason=None).status_code == 200
    # at_risk -> active 恢复也不需要 reason
    api.lifecycle(company["id"], to_status="at_risk", reason="风险出现")
    assert api.lifecycle(company["id"], to_status="active").status_code == 200


def test_c04_tenant_isolation_applies_to_reason_error(api, api_other_tenant) -> None:
    """跨租户请求拿不到 reason 细则：先 404，不泄露该企业是否存在。"""
    company = make_company(api, status="active")
    response = api_other_tenant.lifecycle(company["id"], to_status="churned")
    assert response.status_code == 404
    assert "error" in response.json()
    assert api.get_company(company["id"])["status"] == "active"
