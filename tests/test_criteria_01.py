"""验收标准 #1 —— 统一社会信用代码校验 ≥15 条参数化用例（工单 S2-CRM-017）。

对应工单原文：「信用代码校验有 ≥15 条参数化用例（合法、校验位错、含 I/O/Z/S/V、长度不符、
带空格与小写），全部通过」。

主测试节点（``PLAN.md`` 第 5 节点名）::

    test_c01_parametrized

**校验位不是背下来的常量表**：本文件的每条"合格代码"都由 ``make_uscc`` 用 GB 32100-2015
算法**现算**；每条"校验位错"的代码都用 ``mutate_check_digit`` 把一个合法代码的第 18 位换成
字符集内另一个字符 —— 前 17 位不动，所以期望校验位不变，新值必然错。另有一条
``test_c01_check_digit_formula_matches_independent_recompute`` 用**字面量权重表**独立重算，
与实现互相印证（而不是两边共用同一个可能写错的常量）。
"""

from __future__ import annotations

import pytest

from crm.service import normalize_company_fields
from crm.validation.uscc import (
    USCC_CHARSET,
    USCC_EXCLUDED,
    USCC_LENGTH,
    USCC_WEIGHTS,
    clean_uscc_input,
    is_valid_uscc,
    make_uscc,
    mutate_check_digit,
    uscc_check_digit,
    uscc_format_check,
    validate_uscc,
)

from tests.helpers import fake_uscc

# --------------------------------------------------------------------------------------
# 由算法现算的合法代码（不是记忆里的列表）
# --------------------------------------------------------------------------------------
VALID_CODE = make_uscc("9", "1", "310115", "MA1K2X3Y")
VALID_CODE_2 = make_uscc("9", "2", "440305", "LX9YQ2P3")
VALID_CODE_3 = make_uscc("5", "2", "110105", "MABC1234")

#: 合法代码的三种"写法噪声"：小写、带空格、带连字符 —— 都应被清洗后判为合法。
#: 用例 id 用 ASCII，避免 pytest 把中文参数名转义成 ``\u...`` 后难以阅读。
VALID_SPELLINGS: list[tuple[str, str]] = [
    ("plain-upper", VALID_CODE),
    ("all-lowercase", VALID_CODE.lower()),
    ("spaced-every-2", " ".join(VALID_CODE[i : i + 2] for i in range(0, 18, 2))),
    ("hyphenated", f"{VALID_CODE[:8]}-{VALID_CODE[8:]}"),
    ("fullwidth-alnum", "".join(chr(ord(c) + 0xFEE0) if c.isalnum() else c for c in VALID_CODE)),
    ("padded-ascii-space", f"  {VALID_CODE}  "),
    ("padded-fullwidth-space", f"\u3000{VALID_CODE}\u3000"),
]

#: 另外两个合法代码（不同的门类/区划/机构类型）。
VALID_OTHERS: list[str] = [VALID_CODE_2, VALID_CODE_3, fake_uscc(11), fake_uscc(22)]


# --------------------------------------------------------------------------------------
# 验收标准 #1 主节点：≥15 条参数化用例
# --------------------------------------------------------------------------------------
#: (用例 id, 输入, 期望 valid, 期望 issue 细分码)
USCC_CASES: list[tuple[str, str, bool, str]] = []

# 1–8：合法代码 + 噪声写法（小写 / 空格 / 连字符 / 全角 / 空白）
for label, spelling in VALID_SPELLINGS:
    USCC_CASES.append((f"valid-{label}", spelling, True, ""))
# 9–12：另外 4 个合法代码
for idx, code in enumerate(VALID_OTHERS, start=1):
    USCC_CASES.append((f"valid-algorithmic-{idx}", code, True, ""))
# 13–16：校验位错（改第 18 位，前 17 位不动）
for idx, code in enumerate([VALID_CODE, VALID_CODE_2, VALID_CODE_3, VALID_OTHERS[0]], start=1):
    USCC_CASES.append((f"invalid-checksum-{idx}", mutate_check_digit(code), False, "USCC_CHECKSUM"))
# 17–21：含 I/O/Z/S/V 五个禁用字母
for idx, letter in enumerate(sorted(USCC_EXCLUDED), start=1):
    mutated = VALID_CODE[:5] + letter + VALID_CODE[6:]
    USCC_CASES.append((f"invalid-charset-{letter}-{idx}", mutated, False, "USCC_CHARSET"))
# 22–25：长度不符
USCC_CASES.extend(
    [
        ("invalid-length-short-17", VALID_CODE[:17], False, "USCC_LENGTH"),
        ("invalid-length-long-19", VALID_CODE + "D", False, "USCC_LENGTH"),
        ("invalid-length-tiny", "9131", False, "USCC_LENGTH"),
        ("invalid-empty", "", False, "USCC_EMPTY"),
    ]
)
# 26：小写 + 空格 + 校验位错 —— 清洗后依然应当被校验位拦下
USCC_CASES.append(
    (
        "invalid-lower-with-spaces-checksum",
        " ".join(mutate_check_digit(VALID_CODE.lower())[i : i + 2] for i in range(0, 18, 2)),
        False,
        "USCC_CHECKSUM",
    )
)
# 27：纯数字 18 位但校验位不符
USCC_CASES.append(("invalid-all-digits", "913501001234567890", False, None))


@pytest.mark.parametrize(
    ("label", "raw", "expected_valid", "expected_issue"),
    USCC_CASES,
    ids=[c[0] for c in USCC_CASES],
)
def test_c01_parametrized(
    label: str, raw: str, expected_valid: bool, expected_issue: str | None
) -> None:
    """单条用例：``validate_uscc`` 的判定与期望一致（合法 + 细分错误码）。"""
    result = validate_uscc(raw)

    assert result.valid is expected_valid, f"{label}: {result.as_dict()}"
    if expected_valid:
        assert result.issues == (), f"{label}: 合法代码不应有 issue"
        assert result.normalized == clean_uscc_input(raw)
        assert len(result.normalized) == USCC_LENGTH
        # 合法代码必须能被纯函数再次确认为合法，且校验位与算法一致。
        assert is_valid_uscc(result.normalized)
        assert result.check_char == uscc_check_digit(result.normalized[:17])
    else:
        codes = result.issue_codes()
        assert codes, f"{label}: 非法代码必须给出 issue"
        if expected_issue is not None:
            assert expected_issue in codes, f"{label}: 期望 {expected_issue}，实际 {codes}"
        assert result.code == "CRM_USCC_INVALID"
        assert result.valid is False


def test_c01_at_least_15_cases() -> None:
    """工单硬要求：≥15 条参数化用例，且覆盖五类情形。"""
    assert len(USCC_CASES) >= 15, f"少于 15 条：{len(USCC_CASES)}"
    ids = [c[0] for c in USCC_CASES]
    joined = " ".join(ids)
    assert any(i.startswith("valid") for i in ids), "缺少合法用例"
    assert "checksum" in joined, "缺少校验位错用例"
    assert "charset" in joined, "缺少含 I/O/Z/S/V 用例"
    assert "length" in joined, "缺少长度不符用例"
    assert "space" in joined or "spaced" in joined, "缺少带空格用例"
    assert "lower" in joined, "缺少小写用例"
    # 五个禁用字母都要有一条自己的用例
    covered = {letter for letter in USCC_EXCLUDED if f"-{letter}-" in joined}
    assert covered == set(USCC_EXCLUDED), f"未覆盖的禁用字母：{set(USCC_EXCLUDED) - covered}"


def test_c01_check_digit_formula_matches_independent_recompute() -> None:
    """用**字面量**权重表独立重算校验位，与实现互相印证（不是共用同一个常量）。"""
    charset = "0123456789ABCDEFGHJKLMNPQRTUWXY"  # 独立写一遍，不 import
    weights = (
        1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28
    )  # 独立写一遍
    assert list(USCC_WEIGHTS) == list(weights), "实现里的权重表与 GB 32100-2015 不一致"
    assert USCC_CHARSET == charset, "实现里的字符集与 GB 32100-2015 不一致"

    def independent_check(head17: str) -> str:
        total = sum(charset.index(ch) * w for ch, w in zip(head17, weights))
        rem = 31 - (total % 31)
        return "0" if rem == 31 else charset[rem]

    for code in [VALID_CODE, VALID_CODE_2, VALID_CODE_3, *VALID_OTHERS]:
        head = clean_uscc_input(code)[:17]
        assert uscc_check_digit(head) == independent_check(head), code
        assert validate_uscc(code).expected_check_char == independent_check(head)

    # 字符集大小与禁用字母：GB 32100-2015 是 31 个字符，且确实不含 I/O/S/V/Z
    assert len(USCC_CHARSET) == 31
    assert not (set(USCC_CHARSET) & set(USCC_EXCLUDED))


def test_c01_feeds_company_validation_422() -> None:
    """合规代码通过企业字段校验；改掉校验位后同一入口回 CRM_USCC_INVALID。"""
    ok = normalize_company_fields(name="示例科技有限公司", uscc=VALID_CODE)
    assert ok.ok, ok.errors
    assert ok.uscc == VALID_CODE

    bad = normalize_company_fields(name="示例科技有限公司", uscc=mutate_check_digit(VALID_CODE))
    assert not bad.ok
    assert [e.code for e in bad.errors] == ["CRM_USCC_INVALID"]

    # 结构不符与清洗后合法这两种边界都走同一个入口
    assert uscc_format_check(VALID_CODE)[0] is True
    assert uscc_format_check(VALID_CODE.lower())[0] is True
    assert uscc_format_check(VALID_CODE[:10])[0] is False


@pytest.mark.parametrize("code", VALID_OTHERS, ids=[f"roundtrip-{i}" for i in range(len(VALID_OTHERS))])
def test_c01_make_and_validate_roundtrip(code: str) -> None:
    """``make_uscc`` 生成的代码必须通过完整校验（生成器与校验器互不矛盾）。"""
    assert validate_uscc(code).valid is True
    assert validate_uscc(code.lower()).valid is True
