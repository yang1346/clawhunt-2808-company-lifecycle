"""测试公共工具：真实 HTTP 客户端 + 走到指定状态的辅助函数。

**所有企业数据都是虚构的**：名称由「示例 / 样例 / 虚构 / 沙盘」等封闭词表拼接，
统一社会信用代码用 ``crm.validation.uscc.make_uscc`` 的 GB 32100-2015 算法现算
（校验位正确，但对应的登记记录并不存在）。没有任何真实企业或个人数据。
"""

from __future__ import annotations

import itertools
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from crm.app import create_crm_app
from crm.lifecycle import STATE_LABELS, allowed_targets
from crm.validation.uscc import make_uscc

#: 虚构名称词表（只用这几个词拼，**不出现任何真实企业名**）。
_SAMPLE_BRANDS: tuple[str, ...] = (
    "示例科技",
    "样例数据",
    "虚构智能",
    "沙盘商务",
    "示例咨询",
    "样例新能源",
    "虚构物流",
    "沙盘文创",
)

#: 虚构行政区划码（GB/T 2260 的公开代码段，不代表任何真实企业）。
_SAMPLE_AREAS: tuple[str, ...] = ("110105", "310115", "440305", "510107", "330106")

#: 组织代码主体用字符（GB 32100-2015 字符集，不含 I/O/S/Z/V）。
_SAMPLE_BODIES: tuple[str, ...] = (
    "MA1K2X3Y",
    "MABC1234",
    "LX9YQ2P3",
    "MA2XN9LK",
    "M000100Y",
    "NX7RQ4T6",
)

_counter = itertools.count(1)


def fake_uscc(index: int | None = None) -> str:
    """生成一个**按算法合法**的虚构统一社会信用代码。"""
    n = next(_counter) if index is None else index
    return make_uscc(
        "9",
        "1",
        _SAMPLE_AREAS[n % len(_SAMPLE_AREAS)],
        _SAMPLE_BODIES[n % len(_SAMPLE_BODIES)],
    )


@dataclass
class ApiHelper:
    """薄封装：带身份头的 TestClient，加上按状态造数据的能力。"""

    client: TestClient
    headers: dict[str, str]

    # -- 原始 HTTP ------------------------------------------------------
    def post(self, path: str, **kwargs: Any) -> Any:
        return self.client.post(path, headers=self.headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.client.get(path, headers=self.headers, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> Any:
        return self.client.patch(path, headers=self.headers, **kwargs)

    # -- 业务便利 -------------------------------------------------------
    def create_company(
        self,
        *,
        name: str | None = None,
        uscc: str | None = None,
        industry_code: str | None = "I65",
    ) -> Any:
        """POST /api/crm/companies 并返回原始响应。"""
        n = next(_counter)
        body: dict[str, Any] = {
            "name": name if name is not None else f"{_SAMPLE_BRANDS[n % len(_SAMPLE_BRANDS)]}（虚构{n}）有限公司",
        }
        if uscc is not False:  # type: ignore[comparison-overlap]
            body["uscc"] = uscc if uscc is not None else fake_uscc(n)
        if industry_code is not None:
            body["industry_code"] = industry_code
        return self.post("/api/crm/companies", json=body)

    def get_company(self, company_id: str) -> dict[str, Any]:
        """按 id 取企业（断言 200）。"""
        response = self.get(f"/api/crm/companies/{company_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def lifecycle(self, company_id: str, *, to_status: Any, reason: Any = None) -> Any:
        """POST lifecycle，返回原始响应（供断言状态码）。"""
        body: dict[str, Any] = {"to_status": to_status}
        if reason is not None:
            body["reason"] = reason
        return self.post(f"/api/crm/companies/{company_id}/lifecycle", json=body)

    def events(self, company_id: str) -> list[dict[str, Any]]:
        """审计事件列表。"""
        response = self.get(f"/api/crm/companies/{company_id}/lifecycle")
        assert response.status_code == 200, response.text
        return response.json()["items"]

    def move_to(self, company_id: str, target: str, *, reason: str = "测试用虚构原因") -> None:
        """沿声明式流转表把企业从当前状态搬到 ``target``（BFS 最短路径）。"""
        current = self.get_company(company_id)["status"]
        if current == target:
            return
        path = _path_to(current, target)
        assert path, f"流转表里 {current} 走不到 {target}（{STATE_LABELS}）"
        for step in path:
            response = self.lifecycle(company_id, to_status=step, reason=reason)
            assert response.status_code == 200, (current, step, response.text)


def _path_to(source: str, target: str) -> list[str]:
    """在声明式流转表上做 BFS，返回状态序列（不含起点）。"""
    queue: list[tuple[str, list[str]]] = [(source, [])]
    seen = {source}
    while queue:
        node, path = queue.pop(0)
        for nxt in allowed_targets(node):
            if nxt == target:
                return path + [nxt]
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, path + [nxt]))
    return []


def make_company(
    api: ApiHelper,
    *,
    status: str = "prospect",
    name: str | None = None,
    uscc: str | None = None,
    industry_code: str | None = "I65",
) -> dict[str, Any]:
    """造一个处于指定 ``status`` 的企业，返回其 JSON。"""
    response = api.create_company(name=name, uscc=uscc, industry_code=industry_code)
    assert response.status_code == 201, response.text
    row = response.json()
    api.move_to(row["id"], status)
    return api.get_company(row["id"])


# --------------------------------------------------------------------------------------
# fixtures 必须放在 conftest.py 里 pytest 才会自动发现；
# 这里用普通的具名函数实现，由 tests/conftest.py 包装成 fixture。
# --------------------------------------------------------------------------------------
def build_api(tmp_path: Path) -> ApiHelper:
    """一个独立的临时 SQLite 库 + 带身份头的 TestClient。"""
    db_file = tmp_path / f"crm_test_{os.getpid()}_{next(_counter)}.db"
    app = create_crm_app(database_url=f"sqlite+pysqlite:///{db_file.as_posix()}")
    client = TestClient(app, raise_server_exceptions=True)
    headers = {
        "X-Actor-Id": "test-actor-1",
        "X-Org-Id": "org-fictional-1",
        "X-Roles": "crm_admin",
    }
    return ApiHelper(client=client, headers=headers)


def build_other_tenant(api: ApiHelper) -> ApiHelper:
    """**同一个库里的另一个租户**，用来验证租户隔离。

    故意复用 ``api`` 的 client：只有连同一个数据库，跨租户取行才会真的被 ``org_id``
    过滤掉（换成两个独立的内存库，隔离测试就会因为"库不同"而假通过）。
    隔离后的行为是 404 而不是 403 —— 403 会泄露"这个 id 存在"。
    """
    return ApiHelper(
        client=api.client,
        headers={
            "X-Actor-Id": "test-actor-2",
            "X-Org-Id": "org-fictional-2",
            "X-Roles": "crm_admin",
        },
    )
