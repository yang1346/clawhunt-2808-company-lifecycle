"""统一社会信用代码（USCC）校验 —— GB 32100-2015（工单 S2-CRM-017）。

工单原文：去空格与连字符、转大写；必须 18 位，字符集为数字与大写字母但不含 I、O、Z、S、V；
第 18 位按 GB 32100-2015 加权模 31 算法校验，不通过返回 **422** ``CRM_USCC_INVALID``。

算法（GB 32100-2015 第 6 章，逐位可手算核对）
-----------------------------------------------
字符集共 31 个字符，按此顺序编号 0–30::

    0 1 2 3 4 5 6 7 8 9 A B C D E F G H J K L M N P Q R T U W X Y

注意：字符集**不含** I、O、S、V、Z —— 正是工单点名的五个字母。

加权因子（前 17 位，第 i 位乘第二个表的第 i 个数）::

    1 3 9 27 19 26 16 17 20 29 25 13 8 24 10 30 28

计算::

    total = Σ index(ch_i) × weight_i        (i = 1..17)
    rem   = 31 - (total mod 31)
    check = '0' if rem == 31 else CHARSET[rem]

第 18 位必须等于 ``check``。

``rem`` 不会等于 0（``31 - (total mod 31)`` 在 ``total mod 31 == 0`` 时为 31，映射到 ``'0'``，
仍落在字符集内），所以校验位始终是字符集中的 31 个字符之一。

前置处理（工单：「去空格与连字符、转大写」）
------------------------------------------
* 去所有空白（半角/全角/制表换行）与连字符 ``-``、``—``、``–``、下划线 ``_``、点号 ``.``、间隔号 ``·``；
  —— 这比工单字面要求略宽（额外吃下划线与点号），理由是这些是**粘贴来源**造成的噪声，
  而不是业务语义差异；多吞掉它们只会让伪造/抄录的代码更早被拒绝，不会让错误代码通过校验位。
* 全角字母数字转半角（避免 ``９１３５…`` 被当作 18 个"非法字符"）；
* 转大写（工单要求）。

设计约束
--------
* 纯函数，零网络、零全局可变状态。
* 不抛异常：坏输入返回带 ``issues`` 的 :class:`UsccResult`。
* **不静默纠错**：``O``→``0`` / ``I``→``1`` 这类替换只在 ``fix_candidate`` 里给出建议值，
  ``normalized`` 永远保持校验失败的原值，必须人工确认。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from crm.validation.normalize_kit import (
    USCC_WEIGHTS,
    org_code_check_digit,
    strip_zero_width,
    to_halfwidth,
)

__all__ = [
    "USCC_CHARSET",
    "USCC_WEIGHTS",
    "USCC_EXCLUDED",
    "USCC_LENGTH",
    "USCC_INVALID",
    "USCC_ISSUE_CODES",
    "UsccResult",
    "clean_uscc_input",
    "uscc_charset",
    "uscc_check_digit",
    "uscc_format_check",
    "validate_uscc",
    "is_valid_uscc",
    "make_uscc",
    "mutate_check_digit",
]

#: GB 32100-2015 字符集，按编号 0–30 排列（**不含 I/O/S/V/Z**）。
USCC_CHARSET: str = "0123456789ABCDEFGHJKLMNPQRTUWXY"

#: 加权因子，前 17 位（GB 32100-2015）。
USCC_WEIGHTS: tuple[int, ...] = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)

#: 工单点名不得出现的五个字母。
USCC_EXCLUDED: frozenset[str] = frozenset("IOSVZ")

#: 工单规定的长度。
USCC_LENGTH: int = 18

#: 工单指定的错误码。
USCC_INVALID: str = "CRM_USCC_INVALID"

#: 细分 issue 编码 → 中文说明（全部会被服务层映射为同一个 422 码 CRM_USCC_INVALID，
#: 细分码放在 ``details.reason`` 里便于前端做差异化提示）。
USCC_ISSUE_CODES: dict[str, str] = {
    "USCC_EMPTY": "统一社会信用代码不能为空",
    "USCC_LENGTH": "统一社会信用代码必须为 18 位",
    "USCC_CHARSET": "统一社会信用代码含非法字符（字符集不含 I/O/S/V/Z）",
    "USCC_CHECKSUM": "统一社会信用代码第 18 位校验位不匹配（GB 32100-2015）",
}

_STRIP_RE = re.compile(r"[\s\-—–_·.]+")


def clean_uscc_input(raw: str | None) -> str:
    """工单前置处理：去空格与连字符、全角转半角、转大写。

    Examples:
        >>> clean_uscc_input("91350100m000100y43")
        '91350100M000100Y43'
        >>> clean_uscc_input("　9135-0100 M000 100Y43 ")
        '91350100M000100Y43'
    """
    if raw is None:
        return ""
    s = strip_zero_width(str(raw))
    s = to_halfwidth(s)
    s = _STRIP_RE.sub("", s)
    return s.upper()


def uscc_charset(code: str) -> bool:
    """``True`` 当且仅当 ``code`` 非空且每个字符都在 GB 32100-2015 字符集内。"""
    return bool(code) and all(ch in USCC_CHARSET for ch in code)


def uscc_check_digit(code17: str) -> str:
    """按 GB 32100-2015 计算前 17 位的第 18 位校验字符。

    本函数**独立实现**算法（不使用套件里同名的便利函数），因为它是本单的核心交付：
    测试用同一份权重/字符集常量、但以字面量重算一次，两者互相印证。

    Args:
        code17: 恰好 17 个字符集内字符。允许带空格/连字符/小写，会被前置清洗。

    Returns:
        单个校验字符（``USCC_CHARSET`` 之一）。

    Raises:
        ValueError: 清洗后不是 17 个合法字符。

    Examples:
        >>> uscc_check_digit("91350100M000100Y43"[:17])
        '3'
    """
    s = clean_uscc_input(code17)
    if len(s) != 17:
        raise ValueError(f"需要恰好 17 个字符，实际 {len(s)} 个")
    bad = sorted({ch for ch in s if ch not in USCC_CHARSET})
    if bad:
        raise ValueError(f"字符集非法：{'、'.join(bad)}（不含 I/O/S/V/Z）")
    total = 0
    for ch, weight in zip(s, USCC_WEIGHTS):
        total += USCC_CHARSET.index(ch) * weight
    rem = 31 - (total % 31)
    return "0" if rem == 31 else USCC_CHARSET[rem]


def uscc_format_check(raw: str | None) -> tuple[bool, str]:
    """只校验结构与字符集（**不校验**校验位）。

    Returns:
        ``(ok, reason)``；``ok`` 为 ``False`` 时 ``reason`` 是 issue 编码。

    Examples:
        >>> uscc_format_check("91350100M000100Y43")
        (True, '')
        >>> uscc_format_check("91350100M000100Y4")[0]
        False
    """
    s = clean_uscc_input(raw)
    if not s:
        return False, "USCC_EMPTY"
    if len(s) != USCC_LENGTH:
        return False, "USCC_LENGTH"
    if not uscc_charset(s):
        return False, "USCC_CHARSET"
    return True, ""


@dataclass(frozen=True)
class UsccResult:
    """USCC 校验结果。

    Attributes:
        valid: 长度、字符集、校验位三项全部通过才为 ``True``。
        normalized: 清洗后的大写 18 位代码（无法清洗到 18 位时为空串）。
        raw: 原始输入。
        check_char: 实际第 18 位（不足 18 位为空串）。
        expected_check_char: 按算法算出的第 18 位（结构不合规时为空串）。
        parts: 分段拆解 ``registration_dept`` / ``entity_type`` / ``area_code`` /
            ``org_code`` / ``check_char``。
        issues: ``[{"code", "severity", "message"}]``，``code`` 取自
            :data:`USCC_ISSUE_CODES`；服务层统一回 422 ``CRM_USCC_INVALID``。
        fix_candidate: 把 ``O``→``0`` / ``I``→``1`` 后可校验通过的建议值（需人工确认）。
        org_code_warning: 内嵌第 9–17 位组织机构代码校验位与 GB 11714 不一致时的提示。
            **不改变 valid** —— USCC 校验位才是权威值，内嵌组织机构代码是 2015 年前的历史遗留。
    """

    valid: bool
    normalized: str = ""
    raw: str = ""
    check_char: str = ""
    expected_check_char: str = ""
    parts: dict[str, str] = field(default_factory=dict)
    issues: tuple[dict[str, str], ...] = ()
    fix_candidate: str = ""
    org_code_warning: str = ""

    @property
    def code(self) -> str:
        """校验失败时的 422 错误码（成功时为空串）。"""
        return "" if self.valid else USCC_INVALID

    def issue_codes(self) -> list[str]:
        """返回细分 issue 编码列表。"""
        return [i["code"] for i in self.issues]

    def as_dict(self) -> dict[str, object]:
        """可 JSON 序列化形式。"""
        return {
            "valid": self.valid,
            "normalized": self.normalized,
            "raw": self.raw,
            "check_char": self.check_char,
            "expected_check_char": self.expected_check_char,
            "parts": dict(self.parts),
            "issues": list(self.issues),
            "fix_candidate": self.fix_candidate,
            "org_code_warning": self.org_code_warning,
        }


def _issue(code: str) -> dict[str, str]:
    return {"code": code, "severity": "error", "message": USCC_ISSUE_CODES[code]}


def _split(code: str) -> dict[str, str]:
    if len(code) != USCC_LENGTH:
        return {}
    return {
        "registration_dept": code[0],
        "entity_type": code[1],
        "area_code": code[2:8],
        "org_code": code[8:17],
        "check_char": code[17],
    }


def _fix_candidate(code: str) -> str:
    """``O``→``0`` / ``I``→``1`` 后若能通过，返回建议值；否则空串。"""
    if "O" not in code and "I" not in code:
        return ""
    swapped = code.replace("O", "0").replace("I", "1")
    if swapped == code:
        return ""
    ok, _ = uscc_format_check(swapped)
    if not ok:
        return ""
    try:
        return swapped if uscc_check_digit(swapped[:17]) == swapped[17] else ""
    except ValueError:  # pragma: no cover - 结构已校验
        return ""


def validate_uscc(raw: str | None) -> UsccResult:
    """完整校验统一社会信用代码（长度 + 字符集 + GB 32100-2015 校验位）。

    检查顺序（与工单描述一致，任一失败即返回，不继续算校验位）::

        1. 清洗后为空            -> USCC_EMPTY
        2. 长度 ≠ 18             -> USCC_LENGTH
        3. 含 I/O/S/V/Z 或其它非法字符 -> USCC_CHARSET（附 fix_candidate 建议）
        4. 第 18 位 ≠ 计算值     -> USCC_CHECKSUM（附 expected_check_char）

    Args:
        raw: 原始代码，``None`` 视作空串。

    Returns:
        :class:`UsccResult`。

    Examples:
        >>> validate_uscc("91350100M000100Y43").valid
        True
        >>> validate_uscc("91350100M000100Y45").issue_codes()
        ['USCC_CHECKSUM']
        >>> validate_uscc("91350100M000100Y4O").issue_codes()
        ['USCC_CHARSET']
    """
    text = "" if raw is None else str(raw)
    code = clean_uscc_input(text)

    if not code:
        return UsccResult(valid=False, raw=text, issues=(_issue("USCC_EMPTY"),))

    if len(code) != USCC_LENGTH:
        return UsccResult(
            valid=False,
            normalized=code,
            raw=text,
            issues=(_issue("USCC_LENGTH"),),
        )

    bad = sorted({ch for ch in code if ch not in USCC_CHARSET})
    if bad:
        cand = _fix_candidate(code)
        issues = [_issue("USCC_CHARSET")]
        if cand:
            issues.append(
                {
                    "code": "USCC_FIX_SUGGESTED",
                    "severity": "warning",
                    "message": f"把字母 O 换成 0、I 换成 1 后可校验通过，建议值：{cand}（需人工确认）",
                }
            )
        return UsccResult(
            valid=False,
            normalized=code,
            raw=text,
            check_char=code[17],
            parts=_split(code),
            issues=tuple(issues),
            fix_candidate=cand,
        )

    expected = uscc_check_digit(code[:17])
    if code[17] != expected:
        cand = _fix_candidate(code)
        return UsccResult(
            valid=False,
            normalized=code,
            raw=text,
            check_char=code[17],
            expected_check_char=expected,
            parts=_split(code),
            issues=(
                {
                    "code": "USCC_CHECKSUM",
                    "severity": "error",
                    "message": (
                        f"第 18 位校验位不匹配：按 GB 32100-2015 计算应为 {expected}，"
                        f"实际为 {code[17]}（CRM_USCC_INVALID）"
                    ),
                },
            ),
            fix_candidate=cand,
        )

    # 校验位通过；内嵌组织机构代码（第 9–17 位）只作提示，不改变 valid。
    warning = ""
    try:
        if org_code_check_digit(code[8:16]) != code[16]:
            warning = "第 9–17 位组织机构代码校验位与 GB 11714 不一致（USCC 校验值为准，建议人工核对）"
    except ValueError:  # pragma: no cover - 字符集已保证
        warning = ""

    return UsccResult(
        valid=True,
        normalized=code,
        raw=text,
        check_char=code[17],
        expected_check_char=expected,
        parts=_split(code),
        org_code_warning=warning,
    )


def is_valid_uscc(raw: str | None) -> bool:
    """``True`` 当且仅当 :func:`validate_uscc` 判定合法。"""
    return validate_uscc(raw).valid


def make_uscc(
    registration_dept: str,
    entity_type: str,
    area_code: str,
    org_body8: str,
) -> str:
    """构造一个**按算法真实合法**的 18 位代码（用于生成虚构测试数据）。

    生成的代码校验位正确，但对应的登记记录并不存在（见 README 数据声明）。

    Args:
        registration_dept: 第 1 位（登记管理部门，如 ``9`` = 工商）。
        entity_type: 第 2 位（机构类别，如 ``1`` = 企业）。
        area_code: 第 3–8 位，6 位数字行政区划码。
        org_body8: 第 9–16 位，8 个字符集内字符（组织机构代码主体）。

    Returns:
        18 位合法代码。

    Raises:
        ValueError: 分段长度/字符不合规。

    Examples:
        >>> make_uscc("9", "1", "310115", "MA1K2X3Y")[:17]
        '91310115MA1K2X3Y3'
        >>> is_valid_uscc(make_uscc("9", "1", "310115", "MA1K2X3Y"))
        True
    """
    reg = clean_uscc_input(registration_dept)
    ent = clean_uscc_input(entity_type)
    area = clean_uscc_input(area_code)
    body8 = clean_uscc_input(org_body8)
    if len(reg) != 1:
        raise ValueError("registration_dept 必须是 1 个字符")
    if len(ent) != 1:
        raise ValueError("entity_type 必须是 1 个字符")
    if len(area) != 6 or not area.isdigit():
        raise ValueError("area_code 必须是 6 位数字")
    if len(body8) != 8:
        raise ValueError("org_body8 必须是 8 个字符")
    org_code = body8 + org_code_check_digit(body8)
    head = reg + ent + area + org_code
    if len(head) != 17:  # pragma: no cover - 防御
        raise ValueError("内部错误：前缀必须是 17 个字符")
    return head + uscc_check_digit(head)


def mutate_check_digit(code: str) -> str:
    """把一个**合法**代码的第 18 位改成一个不同的字符集合内字符。

    用来构造"只有校验位错"的用例：改出来的代码必定校验位不匹配，
    因为校验位由前 17 位唯一确定（前 17 位不动 → 期望值不变 → 新值必错）。

    Args:
        code: 合法代码（18 位）；非法输入只做清洗后原样返回。

    Raises:
        ValueError: ``code`` 不是合法 18 位代码，或没有可换的第 18 位。
    """
    s = clean_uscc_input(code)
    ok, reason = uscc_format_check(s)
    if not ok:
        raise ValueError(f"需要合法的 18 位代码，实际问题：{reason}")
    expected = uscc_check_digit(s[:17])
    if s[17] != expected:
        raise ValueError("传入的代码校验位本身就是错的")
    for ch in USCC_CHARSET:
        if ch != s[17]:
            return s[:17] + ch
    raise ValueError("字符集为空")  # pragma: no cover


def iter_charset() -> Iterable[str]:
    """遍历字符集（测试用）。"""
    return iter(USCC_CHARSET)
