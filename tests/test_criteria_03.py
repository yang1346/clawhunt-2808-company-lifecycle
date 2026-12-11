"""验收标准 #3 —— 8 条合法流转与 ≥6 条非法流转（工单 S2-CRM-017）。

对应工单原文：「8 条合法流转与 ≥6 条非法流转用例通过，非法流转返回 409 且 details 含允许目标列表」。

本文件的核心测试节点（``PLAN.md`` 第 5 节点名的来源）::

    test_c03_parametrized_api_contract

它把 8 条合法流转与 6 类非法流转**全部**放在同一个参数化用例里，通过真实 HTTP 调用
``POST /api/crm/companies/{id}/lifecycle`` 断言：

* 合法流转：``200``，且响应里 ``to_status`` 与请求一致、``lifecycle_changed_at`` 被更新、
  库里多出一条审计事件（``from_status`` / ``to_status`` 与本次流转一致）；
* 非法流转：``409``，``error.code == "CRM_LIFECYCLE_INVALID_TRANSITION"``，
  ``error.details.allowed`` 是**当前状态**允许的目标列表，且与声明式流转表导出的值逐字相等。

除了这条主节点，文件里还有两个补充节点，把"表是数据、不是 if 链"和"审计事件完整"这两件事
单独钉住。
"""

from __future__ import annotations

import pytest

from crm.lifecycle import (
    LEGAL_TRANSITIONS,
    LIFECYCLE_INVALID_TRANSITION,
    STATES,
    allowed_targets,
    allowed_targets_map,
    transition_table_rows,
)

from tests.helpers import make_company

# --------------------------------------------------------------------------------------
# 验收数据：8 条合法流转（逐字取自工单原文）
# --------------------------------------------------------------------------------------
#: (起始状态, 目标状态, reason) —— reason 只在进入 at_risk / churned 时必填。
LEGAL_CASES: list[tuple[str, str, str | None]] = [
    ("prospect", "signing", None),
    ("signing", "prospect", None),
    ("signing", "active", None),
    ("active", "at_risk", "连续两季度未提交续约意向"),
    ("at_risk", "active", "风险已解除，恢复正常在驻"),
    ("active", "churned", "合同到期不再续约，已退租"),
    ("at_risk", "churned", "预警期内未能挽回，最终流失"),
    ("churned", "signing", "老会员回流，重新签约"),
]

#: 非法流转的 6 类来源（工单要求 ≥6 条用例）。
#: (起始状态, 目标状态, reason, 说明) —— 每一对都**不在** :data:`LEGAL_TRANSITIONS` 里。
ILLEGAL_CASES: list[tuple[str, str, str | None, str]] = [
    ("prospect", "active", None, "潜客不能跳过签约直接成为在驻会员"),
    ("prospect", "churned", "直接流失", "潜客不能直接流失（必须先签约）"),
    ("signing", "at_risk", "签约期就预警", "签约中不能进入流失预警"),
    ("active", "signing", "回退到签约", "已生效不能退回签约中"),
    ("at_risk", "signing", "预警期直接回签约", "预警只能恢复在驻或流失"),
    ("churned", "active", "直接恢复", "流失后必须重新签约，不能直接复活"),
    ("prospect", "prospect", None, "同状态自流转不允许（没有这一条边）"),
]


def _status_of(payload: dict) -> str:
    return payload.get("status") or payload.get("to_status") or ""


# --------------------------------------------------------------------------------------
# 验收标准 #3 主节点
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("from_status", "to_status", "reason"),
    LEGAL_CASES,
    ids=[f"legal-{a}-to-{b}" for a, b, _ in LEGAL_CASES],
)
def test_c03_parametrized_api_contract_legal(
    api, from_status: str, to_status: str, reason: str | None
) -> None:
    """8 条合法流转：真实 HTTP 调用返回 200，并落审计事件、更新 lifecycle_changed_at。"""
    company = make_company(api, status=from_status)
    before = company["lifecycle_changed_at"]

    response = api.lifecycle(company["id"], to_status=to_status, reason=reason)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["from_status"] == from_status
    assert body["to_status"] == to_status
    assert _status_of(body) == to_status
    assert body["lifecycle_changed_at"] >= before, "成功后必须刷新 lifecycle_changed_at"

    # 审计事件：最后一条必须是本次流转，且 from/to 与请求一致。
    events = api.events(company["id"])
    last = events[-1]
    assert last["from_status"] == from_status
    assert last["to_status"] == to_status

    # 库里状态真的改了。
    assert api.get_company(company["id"])["status"] == to_status


@pytest.mark.parametrize(
    ("from_status", "to_status", "reason", "_why"),
    ILLEGAL_CASES,
    ids=[f"illegal-{a}-to-{b}" for a, b, _, _ in ILLEGAL_CASES],
)
def test_c03_parametrized_api_contract_illegal(
    api, from_status: str, to_status: str, reason: str | None, _why: str
) -> None:
    """6 类非法流转：409 + CRM_LIFECYCLE_INVALID_TRANSITION + details.allowed 列表。"""
    company = make_company(api, status=from_status)
    events_before = len(api.events(company["id"]))

    response = api.lifecycle(company["id"], to_status=to_status, reason=reason)

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == LIFECYCLE_INVALID_TRANSITION
    details = error["details"]
    assert "allowed" in details, "工单要求 409 的 details 列出当前状态允许的目标"
    expected = list(allowed_targets(from_status))
    assert details["allowed"] == expected
    assert details["current_status"] == from_status
    assert details["to_status"] == to_status
    # 允许列表必须真的非空且不含本次被拒的目标（否则 409 就是自相矛盾的）。
    assert expected, f"{from_status} 在表里应该至少有一条出边"
    assert to_status not in expected

    # 被拒的请求不能留下任何副作用。
    assert api.get_company(company["id"])["status"] == from_status
    assert len(api.events(company["id"])) == events_before


def test_c03_parametrized_api_contract(api) -> None:
    """验收标准 #3 的汇总节点：8 合法 + ≥6 非法，一次跑完整张表。"""
    assert len(LEGAL_CASES) == 8, "工单点名 8 条合法流转"
    assert len(ILLEGAL_CASES) >= 6, "工单要求 ≥6 条非法流转用例"

    legal_ok = 0
    for from_status, to_status, reason in LEGAL_CASES:
        company = make_company(api, status=from_status)
        response = api.lifecycle(company["id"], to_status=to_status, reason=reason)
        assert response.status_code == 200, (from_status, to_status, response.text)
        legal_ok += 1
    assert legal_ok == 8

    illegal_ok = 0
    for from_status, to_status, reason, why in ILLEGAL_CASES:
        company = make_company(api, status=from_status)
        response = api.lifecycle(company["id"], to_status=to_status, reason=reason)
        assert response.status_code == 409, (from_status, to_status, why, response.text)
        details = response.json()["error"]["details"]
        assert details["allowed"] == list(allowed_targets(from_status)), (from_status, to_status)
        illegal_ok += 1
    assert illegal_ok >= 6


# --------------------------------------------------------------------------------------
# 补充节点：表是数据，409 的 allowed 由表导出
# --------------------------------------------------------------------------------------
def test_c03_transition_table_is_data_not_if_chain() -> None:
    """流转表必须是 8 行数据结构，且 allowed 完全由它导出。"""
    rows = transition_table_rows()
    assert len(rows) == 8
    assert {(r["from_status"], r["to_status"]) for r in rows} == {
        (a, b) for a, b, _ in LEGAL_CASES
    }
    for row in rows:
        assert row["action"] == f"{row['from_status']}__to__{row['to_status']}"
        assert row["reason_required"] == (row["to_status"] in {"at_risk", "churned"})

    mapping = allowed_targets_map()
    assert set(mapping) == set(STATES)
    assert len(LEGAL_TRANSITIONS) == 8
    # 反向断言：表里没有的边就是非法边。
    declared = {(r["from_status"], r["to_status"]) for r in rows}
    for from_status, to_status, _, _ in ILLEGAL_CASES:
        assert (from_status, to_status) not in declared


def test_c03_audit_event_per_accepted_transition(api) -> None:
    """每条被接受的流转恰好写一条审计事件（串成一条完整路径）。"""
    company = make_company(api, status="prospect")
    path = [
        ("signing", None),
        ("active", None),
        ("at_risk", "续约风险上升"),
        ("active", "风险解除"),
        ("churned", "确认流失"),
        ("signing", "回流重新签约"),
    ]
    for to_status, reason in path:
        assert api.lifecycle(company["id"], to_status=to_status, reason=reason).status_code == 200

    events = api.events(company["id"])
    # 1 条建单事件 + 6 条流转事件
    assert len(events) == 1 + len(path)
    transitions = events[1:]
    assert [e["to_status"] for e in transitions] == [to for to, _ in path]
    for prev, cur in zip(transitions, transitions[1:]):
        assert cur["from_status"] == prev["to_status"], "事件链必须首尾相接"
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
