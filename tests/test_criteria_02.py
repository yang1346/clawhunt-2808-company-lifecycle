"""验收标准 #2 —— 名称规范化 ≥10 条用例（工单 S2-CRM-017）。

对应工单原文：「名称规范化有 ≥10 条用例（全角字母、英文括号、首尾空格、连续空格），
输出与期望一致」。

主测试节点（``PLAN.md`` 第 5 节点名）::

    test_c02_parametrized

用例覆盖工单点名的四类情形，并额外覆盖「多规则叠加」「长度边界 2 / 200」「message
与匹配键」：每条用例同时断言 ``name``（期望输出）、``ok`` 与 ``applied_rules``
（实际命中了哪几条规则），所以"输出对了但规则没生效"这种巧合也过不了。
"""

from __future__ import annotations

import pytest

from crm.service import normalize_company_fields
from crm.validation.normalize import (
    MAX_NAME_LENGTH,
    MIN_NAME_LENGTH,
    NORMALIZE_RULES,
    collapse_spaces,
    match_key,
    normalize_company_name,
    unicode_halfwidth,
    unify_brackets_to_cjk,
)

# --------------------------------------------------------------------------------------
# 验收数据：(用例 id, 输入, 期望 name, 期望 applied_rules, 期望 ok)
# --------------------------------------------------------------------------------------
NAME_CASES: list[tuple[str, str, str, tuple[str, ...], bool]] = [
    # --- 首尾空格 ---
    (
        "strip-halfwidth-spaces",
        "  示例科技有限公司  ",
        "示例科技有限公司",
        ("strip",),
        True,
    ),
    (
        "strip-fullwidth-spaces",
        "\u3000示例科技有限公司\u3000",
        "示例科技有限公司",
        ("strip",),
        True,
    ),
    (
        "strip-tabs-and-newlines",
        "\t示例科技有限公司\n",
        "示例科技有限公司",
        ("strip",),
        True,
    ),
    # --- 全角字母数字 ---
    (
        "halfwidth-letters",
        "ＡＢＣ科技有限公司",
        "ABC科技有限公司",
        ("halfwidth",),
        True,
    ),
    (
        "halfwidth-digits-and-space",
        "示例１２３科技\u3000发展有限公司",
        "示例123科技 发展有限公司",
        ("halfwidth",),
        True,
    ),
    # --- 英文括号 -> 中文括号（） ---
    (
        "brackets-english-to-cjk",
        "示例科技(上海)有限公司",
        "示例科技（上海）有限公司",
        ("brackets",),
        True,
    ),
    (
        "brackets-square-to-cjk",
        "示例科技[上海]有限公司",
        "示例科技（上海）有限公司",
        ("brackets",),
        True,
    ),
    (
        "brackets-mixed-pairs",
        "示例(北京)科技〔发展〕有限公司",
        "示例（北京）科技（发展）有限公司",
        ("brackets",),
        True,
    ),
    # --- 连续空格压成一个 ---
    (
        "collapse-inner-spaces",
        "示例    科技有限公司",
        "示例 科技有限公司",
        ("collapse_spaces",),
        True,
    ),
    (
        "collapse-mixed-width-spaces",
        "示例  \u3000  科技有限公司",
        "示例 科技有限公司",
        # 全角空格 \u3000 属于"全角空格转半角"（规则 2），压成一个空格是规则 4，
        # 两条都会命中 —— 这正是"全角字母数字**与空格**转半角"的字面含义。
        ("halfwidth", "collapse_spaces"),
        True,
    ),
    (
        "collapse-tab-and-space",
        "示例\t\t科技有限公司",
        "示例 科技有限公司",
        ("collapse_spaces",),
        True,
    ),
    # --- 多规则叠加（工单四类情形同时出现）---
    (
        "combined-all-four-rules",
        "  ＡＢＣ(示例)科技有限公司   ",
        "ABC（示例）科技有限公司",
        # 全角→半角后没有连续空白，所以规则 4 不命中（applied_rules 只记真实生效的规则）。
        ("strip", "halfwidth", "brackets"),
        True,
    ),
    (
        "combined-fullwidth-space-brackets",
        "\u3000示例科技(上海)\u3000有限公司\u3000",
        "示例科技（上海） 有限公司",
        # 全角空格先转半角（规则 2），再压成一个（规则 4）—— 见下一行"嵌套括号内空格"用例。
        ("strip", "halfwidth", "brackets"),
        True,
    ),
    (
        "combined-space-then-brackets",
        "  示例科技  (上海)  有限公司  ",
        "示例科技 （上海） 有限公司",
        ("strip", "brackets", "collapse_spaces"),
        True,
    ),
    # --- 边界：已经合规的输入不该被改动 ---
    (
        "already-normal-no-rules",
        "示例科技有限公司",
        "示例科技有限公司",
        (),
        True,
    ),
    # --- 长度边界 2 / 200 ---
    (
        "min-length-2",
        "示例",
        "示例",
        (),
        True,
    ),
    (
        "max-length-200",
        "  " + "示" * MAX_NAME_LENGTH + "  ",
        "示" * MAX_NAME_LENGTH,
        ("strip",),
        True,
    ),
    # --- 不合规 ---
    (
        "too-short-after-normalization",
        "  示  ",
        "示",
        ("strip",),
        False,
    ),
    (
        "empty-name",
        "   ",
        "",
        ("strip",),
        False,
    ),
    (
        "over-max-length-201",
        "  " + "示" * (MAX_NAME_LENGTH + 1) + "  ",
        "示" * (MAX_NAME_LENGTH + 1),
        ("strip",),
        False,
    ),
]


@pytest.mark.parametrize(
    ("label", "raw", "expected_name", "expected_rules", "expected_ok"),
    NAME_CASES,
    ids=[c[0] for c in NAME_CASES],
)
def test_c02_parametrized(
    label: str,
    raw: str,
    expected_name: str,
    expected_rules: tuple[str, ...],
    expected_ok: bool,
) -> None:
    """单条用例：输出与期望逐字一致，且命中规则列表与期望一致。"""
    result = normalize_company_name(raw)

    assert result.name == expected_name, f"{label}: {raw!r} -> {result.name!r}"
    assert result.ok is expected_ok, f"{label}: {result.as_dict()}"
    assert result.applied_rules == expected_rules, f"{label}: 命中规则 {result.applied_rules}"
    if expected_ok:
        assert result.issue_codes() == []
        assert MIN_NAME_LENGTH <= len(result.name) <= MAX_NAME_LENGTH
    else:
        assert "CRM_COMPANY_NAME_INVALID" in result.issue_codes()


def test_c02_at_least_10_cases() -> None:
    """工单硬要求：≥10 条用例，且覆盖点名的四类情形。"""
    assert len(NAME_CASES) >= 10, f"少于 10 条：{len(NAME_CASES)}"
    ids = " ".join(c[0] for c in NAME_CASES)
    assert "strip" in ids, "缺少首尾空格用例"
    assert "halfwidth" in ids, "缺少全角字母数字用例"
    assert "brackets" in ids, "缺少英文括号用例"
    assert "collapse" in ids, "缺少连续空格用例"


def test_c02_rule_order_is_documented_order() -> None:
    """规则标识顺序稳定且与 README 规则表一致（1 strip / 2 halfwidth / 3 brackets / 4 collapse）。"""
    assert NORMALIZE_RULES == ("strip", "halfwidth", "brackets", "collapse_spaces")
    # 单个规则函数各自独立可用（可复用性：线索/合同可以只调某一层）
    assert unicode_halfwidth("ＡＢ１２") == "AB12"
    assert unify_brackets_to_cjk("a(b)[c]") == "a（b）（c）"
    assert collapse_spaces("a    b\tc") == "a b c"


def test_c02_match_key_folds_spellings() -> None:
    """同一家企业的不同写法得到同一个 match_key（检索/查重复用）。"""
    spellings = [
        "示例科技有限公司",
        "  示例科技(上海)有限公司  ",
        "\u3000示例科技（上海）有限公司\u3000",
        "示例科技（上海）有限责任公司",
    ]
    keys = {match_key(s) for s in spellings}
    assert len(keys) == 1, keys
    assert keys == {"示例科技"}


def test_c02_feeds_company_validation_422() -> None:
    """名称进企业字段校验时：合规名称被规范化写库，过短名称回 CRM_COMPANY_NAME_INVALID。"""
    ok = normalize_company_fields(name="  ＡＢＣ科技(上海)有限公司  ")
    assert ok.ok
    assert ok.name == "ABC科技（上海）有限公司"
    assert ok.applied_rules == ("strip", "halfwidth", "brackets")

    bad = normalize_company_fields(name="  示  ")
    assert not bad.ok
    assert [e.code for e in bad.errors] == ["CRM_COMPANY_NAME_INVALID"]
    assert bad.errors[0].field == "name"
