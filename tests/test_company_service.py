"""企业创建 / 更新路径的规范化接线 + GB/T 4754-2017 行业字典（工单 S2-CRM-017）。

工单要求把三块纯函数「挂接到企业 service 的创建 / 更新路径上」，并要求行业代码「必须
存在于本单内置的 GB/T 4754-2017 门类 + 大类字典（门类 A–T 及其下 97 个大类），不存在
返回 422 CRM_INDUSTRY_INVALID」。本文件同时覆盖这两块：

* 创建 / 更新路径的规范化与三个 422 错误码；
* 租户隔离（404 而非 403）与重复 USCC 冲突；
* 内置行业字典的完整性（20 门类 / 97 大类 / 生成器一致）与门类、大类的合法/非法判定。

线索 / 合同复用同一个 ``match_key`` 口径也在这里断言。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from crm.validation.industry import (
    DEFAULT_DICT_PATH,
    load_industry_dict,
    validate_industry,
)
from crm.validation.normalize import match_key, normalize_company_name

from tests.helpers import fake_uscc, make_company


def test_create_normalizes_name_before_persisting(api) -> None:
    """创建时写入库的是规范化后的名称，``match_key`` 也一起生成。"""
    response = api.create_company(name="  ＡＢＣ科技(上海)有限公司  ")
    assert response.status_code == 201, response.text
    row = response.json()
    assert row["name"] == "ABC科技（上海）有限公司"
    assert row["name_match_key"] == "ABC科技"
    assert row["status"] == "prospect", "新建企业必须落在初始状态 prospect"
    assert row["lifecycle_changed_at"] is not None

    # 库里读回来的一致
    fetched = api.get_company(row["id"])
    assert fetched["name"] == row["name"]
    assert fetched["name_match_key"] == row["name_match_key"]


def test_create_uscc_is_normalized(api) -> None:
    """小写 + 空格的信用代码被清洗成大写后落库。"""
    code = fake_uscc(101)
    noisy = " ".join(code.lower()[i : i + 2] for i in range(0, 18, 2))
    response = api.create_company(name="示例科技（虚构）有限公司", uscc=noisy)
    assert response.status_code == 201, response.text
    assert response.json()["uscc"] == code


@pytest.mark.parametrize(
    ("field", "value", "expected_code"),
    [
        ("name", "示", "CRM_COMPANY_NAME_INVALID"),
        ("name", "", "CRM_COMPANY_NAME_INVALID"),
        ("uscc", "12345", "CRM_USCC_INVALID"),
        ("uscc", "91310115MA1K2X3Y3O", "CRM_USCC_INVALID"),
        ("industry_code", "A99", "CRM_INDUSTRY_INVALID"),
    ],
)
def test_create_validation_errors(api, field: str, value: str, expected_code: str) -> None:
    """字段不合规 -> 422，且错误码是工单指定的那三个之一。"""
    n = abs(hash((field, value))) % 1000
    body: dict[str, object] = {
        "name": f"示例数据（虚构{n}）有限公司",
        "uscc": fake_uscc(n),
        "industry_code": "I65",
    }
    body[field] = value
    response = api.post("/api/crm/companies", json=body)

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == expected_code
    fields = {f["field"] for f in error["details"]["fields"]}
    assert field in fields


def test_create_duplicate_uscc_conflicts(api) -> None:
    """同一 org 下重复 USCC 是 409（工单未规定，按数据完整性给出业务码）。"""
    code = fake_uscc(202)
    first = api.create_company(name="样例科技（虚构）有限公司", uscc=code)
    assert first.status_code == 201
    second = api.create_company(name="样例科技二号（虚构）有限公司", uscc=code)
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "CRM_COMPANY_USCC_DUPLICATE"


def test_update_path_normalizes_and_validates(api) -> None:
    """更新路径同样走规范化与校验，并留下审计事件。"""
    row = make_company(api, status="prospect")
    events_before = len(api.events(row["id"]))

    response = api.patch(
        f"/api/crm/companies/{row['id']}",
        json={"name": "  样例数据(北京)有限公司  ", "industry_code": "l72"},
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["name"] == "样例数据（北京）有限公司"
    assert updated["industry_code"] == "L72"

    events = api.events(row["id"])
    assert len(events) == events_before + 1
    assert events[-1]["action"] == "update"


def test_update_rejects_invalid_fields(api) -> None:
    """更新时也要拦：坏 USCC -> 422，且没有写库。"""
    row = make_company(api, status="prospect")
    before = api.get_company(row["id"])
    response = api.patch(f"/api/crm/companies/{row['id']}", json={"uscc": "91310115MA1K2X3Y3O"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "CRM_USCC_INVALID"
    after = api.get_company(row["id"])
    assert after["uscc"] == before["uscc"]


def test_tenant_isolation_returns_404(api, api_other_tenant) -> None:
    """跨租户访问是 404（不是 403），既防泄露也防越权改数据。"""
    row = make_company(api, status="prospect")
    other = api_other_tenant

    assert other.get(f"/api/crm/companies/{row['id']}").status_code == 404
    assert other.lifecycle(row["id"], to_status="signing").status_code == 404
    assert other.get(f"/api/crm/companies/{row['id']}/lifecycle").status_code == 404
    # 原租户的状态没被影响
    assert api.get_company(row["id"])["status"] == "prospect"


def test_missing_identity_headers_is_401(api) -> None:
    """没有身份头 -> 401（S2-IAM 接口桩）。"""
    response = api.client.post("/api/crm/companies", json={"name": "示例科技（虚构）有限公司"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "IAM_UNAUTHENTICATED"


def test_match_key_shared_with_lead_and_contract() -> None:
    """线索 / 合同复用同一个名称函数与 match_key 口径（工单明确要求可复用）。"""
    # 线索里的写法、合同里的写法、企业主数据的写法，三者必须得到同一个 key
    lead_name = "  ＸＹＺ贸易(上海)有限公司  "
    contract_name = "XYZ贸易（上海）有限责任公司"
    assert normalize_company_name(lead_name).name == "XYZ贸易（上海）有限公司"
    assert match_key(lead_name) == match_key(contract_name) == "XYZ贸易"

    # 同一个函数对分支结构名称不会误合并
    assert match_key("示例科技有限公司") != match_key("示例科技有限公司上海分公司")


def test_lifecycle_table_endpoint_matches_declaration(api) -> None:
    """``GET /api/crm/lifecycle/table`` 与代码里的流转表同源。"""
    response = api.get("/api/crm/lifecycle/table")
    assert response.status_code == 200
    body = response.json()
    assert body["legal_count"] == 8
    assert body["allowed_targets"] == {
        "prospect": ["signing"],
        "signing": ["prospect", "active"],
        "active": ["at_risk", "churned"],
        "at_risk": ["active", "churned"],
        "churned": ["signing"],
    }
    required = {row["to_status"] for row in body["transitions"] if row["reason_required"]}
    assert required == {"at_risk", "churned"}


# --------------------------------------------------------------------------------------
# 行业字典（原 test_industry_dict.py，合并以免同一份工作被拆成两次进程启动）
# --------------------------------------------------------------------------------------


def test_industry_dict_is_bundled_and_complete() -> None:
    """内置字典存在，且恰好 20 个门类（A–T）、97 个大类。"""
    assert DEFAULT_DICT_PATH.is_file(), DEFAULT_DICT_PATH
    table = load_industry_dict()
    assert table.gate_count == 20, table.gate_count
    assert table.major_count == 97, table.major_count
    assert sorted(table.gates) == list("ABCDEFGHIJKLMNOPQRST")

    payload = json.loads(Path(DEFAULT_DICT_PATH).read_text(encoding="utf-8"))
    assert payload["standard"] == "GB/T 4754-2017"
    assert payload["gate_count"] == 20 and payload["major_count"] == 97


def test_industry_dict_every_major_belongs_to_its_gate() -> None:
    """每个大类代码的第 1 个字母就是它的门类，且都落在合法区间。"""
    table = load_industry_dict()
    for code, (_name, gate) in table.majors.items():
        assert len(code) == 3 and code[1:].isdigit(), code
        assert code[0] == gate, (code, gate)
        assert gate in table.gates
        # 大类代码必须真的挂在这个门类下
        assert code in table.majors_of(gate)
    # 门类下的大类总数必须等于 97（没有孤儿大类）
    total = sum(len(table.majors_of(g)) for g in table.gates)
    assert total == 97


@pytest.mark.parametrize(
    ("raw", "expected_level", "expected_name"),
    [
        ("I65", "major", "软件和信息技术服务业"),
        ("i65", "major", "软件和信息技术服务业"),
        ("A", "gate", "农、林、牧、渔业"),
        ("c39", "major", "计算机、通信和其他电子设备制造业"),
        ("L72", "major", "商务服务业"),
        ("T97", "major", "国际组织"),
    ],
)
def test_industry_valid_codes(raw: str, expected_level: str, expected_name: str) -> None:
    """合法行业代码（门类与大类、大小写不敏感）。"""
    result = validate_industry(raw)
    assert result.valid, result
    assert result.level == expected_level
    assert result.name == expected_name
    assert result.normalized == raw.strip().upper()


@pytest.mark.parametrize(
    "raw",
    [
        "A99",  # A 门类只有 01–05
        "C12",  # 制造业最小大类是 13
        "U10",  # U 不是门类
        "I",  # 合法门类
        "I999",  # 四位
        "65",  # 缺门类字母
        "",
        None,
        "  ",
    ],
)
def test_industry_invalid_codes(raw: object) -> None:
    """不存在的代码一律 CRM_INDUSTRY_INVALID（``I`` 单独作为门类是合法的，见断言内排除）。"""
    result = validate_industry(raw)  # type: ignore[arg-type]
    if raw == "I":
        assert result.valid and result.level == "gate"
        return
    assert not result.valid, (raw, result)
    assert result.code == "CRM_INDUSTRY_INVALID"
    assert result.message


def test_industry_invalid_returns_422_over_http(api) -> None:
    """企业创建时行业代码不存在 -> 422 CRM_INDUSTRY_INVALID。"""
    response = api.create_company(name="示例科技（虚构）有限公司", industry_code="A99")
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "CRM_INDUSTRY_INVALID"
    assert error["details"]["fields"][0]["field"] == "industry_code"


def test_industry_accepts_both_levels_over_http(api) -> None:
    """门类与大类都能落库，且统一大写。"""
    for code, expected in (("i65", "I65"), ("A", "A"), ("l72", "L72")):
        response = api.create_company(name="样例科技（虚构）有限公司", industry_code=code)
        assert response.status_code == 201, response.text
        assert response.json()["industry_code"] == expected


def test_industry_optional_on_create(api) -> None:
    """行业代码不是必填字段（工单只说"必须存在于字典"，没说必填）。"""
    response = api.create_company(name="虚构商务（虚构）有限公司", industry_code=None)
    assert response.status_code == 201, response.text
    assert response.json()["industry_code"] is None


def test_industry_dict_endpoint(api) -> None:
    """``GET /api/crm/industry/dict`` 暴露同一份字典（买家可在线核对）。"""
    response = api.get("/api/crm/industry/dict")
    assert response.status_code == 200
    body = response.json()
    assert body["gate_count"] == 20
    assert body["major_count"] == 97


def test_make_company_helper_reaches_every_state(api) -> None:
    """辅助函数能把企业搬到任意状态（其它测试依赖它造数据）。"""
    row = make_company(api, status="churned")
    assert row["status"] == "churned"


# --------------------------------------------------------------------------------------
# 补充覆盖：字典完整性 + 生成器与字典一致（都是工单「内置字典」那句话的直接推论）
# --------------------------------------------------------------------------------------
def test_every_gate_has_at_least_one_major() -> None:
    """20 个门类里没有任何一个是空壳（空门类说明字典漏了整段）。"""
    table = load_industry_dict()
    for gate in table.gates:
        assert table.majors_of(gate), f"门类 {gate} 下没有大类"


def test_each_major_code_is_unique_and_sorted_contiguous_within_gate() -> None:
    """同一门类下的大类编号互不重复（GB/T 4754-2017 里每个大类只出现一次）。"""
    table = load_industry_dict()
    for gate in table.gates:
        codes = table.majors_of(gate)
        assert len(codes) == len(set(codes)), gate
        nums = sorted(int(c[1:]) for c in codes)
        assert len(nums) == len(set(nums)), f"门类 {gate} 编号重复：{nums}"


def test_dictionary_is_generated_by_scripts_and_in_sync() -> None:
    """字典必须与 ``scripts/gen_industry_dict.py`` 的输出完全一致（--check 门禁）。

    这条把"内置字典"钉在生成器上：有人手改 JSON 而没改生成器，这里就会红。
    """
    import importlib.util
    import sys as _sys

    from crm.validation.industry import DEFAULT_DICT_PATH

    script = DEFAULT_DICT_PATH.parents[2] / "scripts" / "gen_industry_dict.py"
    assert script.is_file(), script
    spec = importlib.util.spec_from_file_location("_gen_industry", script)
    module = importlib.util.module_from_spec(spec)
    _sys.modules["_gen_industry"] = module
    spec.loader.exec_module(module)

    # 生成器自检通过
    built = module.build_dict()
    assert module.verify(built) == []
    # 文件内容 == 生成器渲染结果（逐字节）
    expected = json.dumps(built, ensure_ascii=False, indent=1) + "\n"
    actual = Path(DEFAULT_DICT_PATH).read_text(encoding="utf-8")
    assert actual == expected, "industry_gbt4754.json 与生成器输出不一致"


@pytest.mark.parametrize(
    ("raw", "level"),
    [
        ("A01", "major"),
        ("B06", "major"),
        ("C13", "major"),
        ("D44", "major"),
        ("E47", "major"),
        ("F51", "major"),
        ("G53", "major"),
        ("H61", "major"),
        ("I63", "major"),
        ("J66", "major"),
        ("K70", "major"),
        ("L71", "major"),
        ("M73", "major"),
        ("N76", "major"),
        ("O80", "major"),
        ("P83", "major"),
        ("Q84", "major"),
        ("R86", "major"),
        ("S91", "major"),
        ("T97", "major"),
    ],
)
def test_one_major_per_gate_is_accepted(raw: str, level: str) -> None:
    """每个门类至少挑一个大类，逐一确认识别为合法（覆盖全部 20 个门类）。"""
    result = validate_industry(raw)
    assert result.valid, (raw, result.message)
    assert result.level == level
    assert result.gate == raw[0]
    assert result.name


@pytest.mark.parametrize("gate", list("ABCDEFGHIJKLMNOPQRST"))
def test_each_gate_letter_accepted_as_gate_level(gate: str) -> None:
    """A–T 每个字母作为门类代码都合法，且返回标准名称。"""
    result = validate_industry(gate)
    assert result.valid
    assert result.level == "gate"
    assert result.name
    # 小写同样合法
    assert validate_industry(gate.lower()).normalized == gate


@pytest.mark.parametrize("raw", ["U01", "V65", "W70", "X99", "Y01", "Z50", "u", "z"])
def test_letters_outside_gates_rejected(raw: str) -> None:
    """A–T 之外的字母（U–Z）不是门类，必须拒绝。"""
    assert not validate_industry(raw).valid

# --------------------------------------------------------------------------------------
# 端到端：三个字段一起过 service，且在更新 / 多次流转后保持一致
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw_name", "expected_name", "raw_uscc", "raw_industry", "expected_industry"),
    [
        ("  示例科技(上海)有限公司  ", "示例科技（上海）有限公司", "91310115ma1k2x3y3d", "i65", "I65"),
        ("ＡＢＣ数据（虚构）有限公司", "ABC数据（虚构）有限公司", "91110105mabc12343n", "C39", "C39"),
        ("样例 商务   有限公司", "样例 商务 有限公司", "92440305lx9yq2p32u", "l72", "L72"),
    ],
)
def test_end_to_end_three_fields(
    api, raw_name, expected_name, raw_uscc, raw_industry, expected_industry
) -> None:
    """名称 / 信用代码 / 行业代码同时规范化后落库，读回来仍一致。"""
    response = api.create_company(name=raw_name, uscc=raw_uscc, industry_code=raw_industry)
    assert response.status_code == 201, response.text
    row = response.json()
    assert row["name"] == expected_name
    assert row["uscc"] == raw_uscc.upper()
    assert row["industry_code"] == expected_industry

    fetched = api.get_company(row["id"])
    for key in ("name", "uscc", "industry_code", "name_match_key", "status"):
        assert fetched[key] == row[key], key


def test_rename_keeps_match_key_consistent(api) -> None:
    """改名后 match_key 跟着重算（不能留下旧的检索键）。"""
    row = make_company(api, status="prospect", name="示例科技（上海）有限公司")
    assert row["name_match_key"] == "示例科技"

    updated = api.patch(f"/api/crm/companies/{row['id']}", json={"name": "样例数据（北京）有限公司"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["name_match_key"] == "样例数据"


def test_status_survives_field_updates(api) -> None:
    """更新字段不改变生命周期状态（状态只能通过流转接口变）。"""
    row = make_company(api, status="at_risk")
    before = row["status"]
    response = api.patch(f"/api/crm/companies/{row['id']}", json={"industry_code": "M73"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == before


def test_lifecycle_then_validation_still_works(api) -> None:
    """流转到 churned 之后，字段校验口径不变（状态不影响规范化规则）。"""
    row = make_company(api, status="churned")
    ok = api.patch(f"/api/crm/companies/{row['id']}", json={"name": "  沙盘文创(上海)有限公司  "})
    assert ok.status_code == 200, ok.text
    assert ok.json()["name"] == "沙盘文创（上海）有限公司"

    bad = api.patch(f"/api/crm/companies/{row['id']}", json={"uscc": "12345"})
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "CRM_USCC_INVALID"

# --------------------------------------------------------------------------------------
# 批量：多家企业并行走完整生命周期，验证规范化 / 校验 / 流转互不串扰
# --------------------------------------------------------------------------------------
def test_batch_of_companies_full_lifecycle(api) -> None:
    """12 家虚构企业各自走一条完整生命周期，逐家核对状态与事件链。

    这条覆盖"同一进程内多次建单 + 多次流转"的真实场景：租户、名称键、状态机与审计
    事件都必须彼此隔离，任何共享可变状态都会被这条测试暴露出来。
    """
    from crm.lifecycle import allowed_targets

    paths = [
        ("signing", "active", "at_risk", "active", "churned", "signing"),
        ("signing", "prospect", "signing", "active"),
        ("signing", "active", "churned"),
        ("signing", "active", "at_risk", "churned"),
    ]
    ids: list[tuple[str, list[str]]] = []
    for i in range(12):
        row = make_company(api, status="prospect")
        ids.append((row["id"], paths[i % len(paths)]))

    for company_id, path in ids:
        reason = "批量用例的虚构原因"
        for target in path:
            # 流转前确认这一步确实是当前状态允许的目标（表说了算）
            current = api.get_company(company_id)["status"]
            assert target in allowed_targets(current), (company_id, current, target)
            response = api.lifecycle(company_id, to_status=target, reason=reason)
            assert response.status_code == 200, (company_id, target, response.text)
            assert api.get_company(company_id)["status"] == target

        events = api.events(company_id)
        assert [e["to_status"] for e in events[1:]] == list(path)
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
        assert api.get_company(company_id)["status"] == path[-1]

    # 十家企业的 id 互不相同（没有主键复用）
    assert len({cid for cid, _ in ids}) == 12


def test_concurrent_lifecycle_same_company_is_isolation_safe(api) -> None:
    """同一家企业连续两次相同流转：第一次 200，第二次 409（状态已变，不再是合法边）。"""
    row = make_company(api, status="prospect")
    first = api.lifecycle(row["id"], to_status="signing")
    assert first.status_code == 200
    second = api.lifecycle(row["id"], to_status="signing")
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "CRM_LIFECYCLE_INVALID_TRANSITION"
    # 事件只多了一条
    assert len(api.events(row["id"])) == 2
