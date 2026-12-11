"""企业名称规范化 —— 可复用纯函数（工单 S2-CRM-017）。

本模块是工单「规范化写成可复用的纯函数 ``crm/validation/normalize.py``（线索、合同的企业
名称也会调用）」的直接实现：线索（lead）与合同（contract）的企业名称字段调用同一个
:func:`normalize_company_name` ，因此三处口径永远一致。

工单规定的四条规则（逐条对应，顺序即实现顺序）
------------------------------------------------
1. **去首尾空白** —— 含全角空格 ``\\u3000``、不换行空格 ``\\u00a0``、零宽字符，以及全角/
   半角制表符。
2. **全角字母数字与空格转半角** —— ``ＡＢＣ１２３`` → ``ABC123``，``\\u3000`` → 空格。
   实现走 Unicode ``FULLWIDTH`` 映射（与 :func:`unicode_halfwidth` 一致）。
3. **英文括号统一为中文括号（）** —— ``(`` → ``（``，``)`` → ``）``。同时把 ``【】〔〕［］``
   等中文方括号一并收敛到 ``（）``，避免同一家企业因括号写法不同产生两个 ``match_key``。
4. **连续空格压成一个** —— ``"示例   科技"`` → ``"示例 科技"``。

规范化后长度须为 2–200，否则 **422**（错误码 ``CRM_COMPANY_NAME_INVALID``）。
长度按 Unicode 码点计数（一个汉字 = 1），不计首尾空白之后的内部空格压缩结果以外的任何变换。

同义写法合并（``match_key``）
------------------------------
匹配键 ``match_key`` 在规范化名称之上再折叠"同一家企业的不同写法"，这样关键词检索与疑似
重复判定都不会因为写法差异漏掉：

* 括号内的内容只保留"地名"（行政区划）以外的部分 —— 去掉括号地名（``示例科技（上海）有限公司``
  与 ``示例科技有限公司`` 得到同一个键）；
* 去掉组织形式后缀（``有限公司`` / ``有限责任公司`` / ``股份公司`` …），最长匹配优先；
* 去掉行政区划前缀（``上海`` / ``北京`` …）；
* 去掉全部空白、标点与英文组织结构后缀（``CO LTD`` / ``INC`` / ``LLC`` …）；
* 繁简折叠（内置最小对照表，零网络依赖）。

**``match_key`` 只用于检索与查重，不覆盖 ``name``** —— ``name`` 永远是规范化后的展示名称，
买家可以逐条核对。

设计约束
--------
* **纯函数**：不读环境变量、不联网、不写文件、无全局可变状态。
* **不抛异常**：坏输入返回带 ``issues`` 的结果对象，由调用方决定 HTTP 状态码。
* **可解释**：``CompanyNameResult.applied_rules`` 记录本条数据实际命中了哪几条规则，
  README 的规则表与 ``tests/test_criteria_02.py`` 的用例都直接核对它。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from crm.validation.normalize_kit import (
    DEFAULT_ORG_SUFFIXES,
    DEFAULT_REGION_PREFIXES,
    normalize_text,
    strip_zero_width,
    to_halfwidth,
)

__all__ = [
    "MIN_NAME_LENGTH",
    "MAX_NAME_LENGTH",
    "COMPANY_NAME_INVALID",
    "NORMALIZE_RULES",
    "CompanyNameResult",
    "normalize_company_name",
    "normalize_company_name_or_raise",
    "is_valid_name_length",
    "match_key",
    "unicode_halfwidth",
    "unify_brackets_to_cjk",
    "collapse_spaces",
    "DEFAULT_ORG_SUFFIXES",
    "DEFAULT_REGION_PREFIXES",
]

#: 规范化后名称的最小长度（工单：「规范化后长度须为 2–200，否则 422」）。
MIN_NAME_LENGTH: int = 2

#: 规范化后名称的最大长度。
MAX_NAME_LENGTH: int = 200

#: 工单指定的错误码。
COMPANY_NAME_INVALID: str = "CRM_COMPANY_NAME_INVALID"

#: 四条规则的稳定标识，README 规则表与测试用例共用（改顺序要同步改文档）。
NORMALIZE_RULES: tuple[str, ...] = (
    "strip",  # 1 去首尾空白
    "halfwidth",  # 2 全角字母数字与空格转半角
    "brackets",  # 3 英文括号统一为中文括号（）
    "collapse_spaces",  # 4 连续空格压成一个
)

#: 英文括号及其它中文方括号的收敛映射（全部映射到中文圆括号）。
_OPEN_TO_CJK: dict[str, str] = {
    "(": "（",
    "[": "（",
    "{": "（",
    "【": "（",
    "〔": "（",
    "［": "（",
    "〖": "（",
    "「": "（",
    "『": "（",
}
_CLOSE_TO_CJK: dict[str, str] = {
    ")": "）",
    "]": "）",
    "}": "）",
    "】": "）",
    "〕": "）",
    "］": "）",
    "〗": "）",
    "」": "）",
    "』": "）",
}

#: 空格类字符：半角空格、全角空格、不换行空格、各种 Unicode 空白/制表符。
_SPACE_CHARS: str = " \u3000\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\t\r\n\v\f"

_SPACE_RUN_RE = re.compile(r"[ \u3000\u00a0\u1680\u2000-\u200a\u202f\u205f\t\r\n\v\f]+")


def _has_fullwidth_alnum(s: str) -> bool:
    """``True`` when ``s`` contains a full-width ASCII letter/digit/space form."""
    for ch in s:
        code = ord(ch)
        if code == 0x3000 or 0xFF01 <= code <= 0xFF5E:
            return True
    return False


def unicode_halfwidth(s: str) -> str:
    """Full-width ASCII forms (and the ideographic space) → their half-width equivalents.

    这是规则 2 的实现，直接复用套件的 ``to_halfwidth``，保证与线索、合同侧口径一致。
    没有半角对应形式的字符（汉字、``、``）原样保留。

    Examples:
        >>> unicode_halfwidth("ＡＢＣ１２３　示例")
        'ABC123 示例'
    """
    return to_halfwidth(s)


def unify_brackets_to_cjk(s: str) -> str:
    """规则 3：把英文/半角括号与各种中文方括号统一成中文圆括号 ``（）``。

    Examples:
        >>> unify_brackets_to_cjk("示例科技(上海)有限公司")
        '示例科技（上海）有限公司'
    """
    return "".join(_OPEN_TO_CJK.get(ch) or _CLOSE_TO_CJK.get(ch) or ch for ch in s)


def collapse_spaces(s: str) -> str:
    """规则 4：连续空白（含全角空格/制表符）压成一个半角空格。

    Examples:
        >>> collapse_spaces("示例    科技　发展")
        '示例 科技 发展'
    """
    return _SPACE_RUN_RE.sub(" ", s)


def is_valid_name_length(name: str) -> bool:
    """``True`` when ``name`` 的码点长度落在 ``[2, 200]``。"""
    return MIN_NAME_LENGTH <= len(name) <= MAX_NAME_LENGTH


@dataclass(frozen=True)
class CompanyNameResult:
    """企业名称规范化的结构化结果。

    Attributes:
        name: 规范化后的展示名称（写库值）。空串表示规范化后为空/过短。
        match_key: 检索与查重键（大写、去空格标点、去区划前缀与组织形式后缀）。
        raw: 原始输入（``None`` 归一为 ``""``）。
        applied_rules: 本条数据**实际命中**的规则名（见 :data:`NORMALIZE_RULES`），
            规则排序固定；没命中的不出现。买家可据此逐条核对。
        issues: ``[{"code", "severity", "message"}]``；目前只会有
            ``CRM_COMPANY_NAME_INVALID``。
        region_stripped: ``match_key`` 去掉的行政区划前缀。
        suffix_removed: ``match_key`` 去掉的组织形式后缀。
    """

    name: str
    match_key: str = ""
    raw: str = ""
    applied_rules: tuple[str, ...] = ()
    issues: tuple[dict[str, str], ...] = ()
    region_stripped: str = ""
    suffix_removed: str = ""

    @property
    def ok(self) -> bool:
        """``True`` 表示规范化成功且长度合规（``name`` 可直接落库）。"""
        return not any(i["severity"] == "error" for i in self.issues)

    def issue_codes(self) -> list[str]:
        """返回 issue 编码列表（按产生顺序）。"""
        return [i["code"] for i in self.issues]

    def as_dict(self) -> dict[str, object]:
        """可 JSON 序列化形式（CLI 与测试共用）。"""
        return {
            "name": self.name,
            "match_key": self.match_key,
            "raw": self.raw,
            "applied_rules": list(self.applied_rules),
            "issues": list(self.issues),
            "region_stripped": self.region_stripped,
            "suffix_removed": self.suffix_removed,
        }


def _issue(code: str, message: str, severity: str = "error") -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def normalize_company_name(
    raw: str | None,
    *,
    org_suffixes: Sequence[str] | None = None,
    region_prefixes: Sequence[str] | None = None,
) -> CompanyNameResult:
    """按工单四条规则规范化企业名称，并派生检索键 ``match_key``。

    规则与顺序（命中即记录进 ``applied_rules``）::

        1. strip            去首尾空白（含全角空格、零宽字符）
        2. halfwidth        全角字母数字与空格转半角
        3. brackets         英文括号统一为中文括号（）
        4. collapse_spaces  连续空格压成一个

    规范化后长度须为 2–200，否则产出 ``CRM_COMPANY_NAME_INVALID``（调用方回 422）。

    Args:
        raw: 原始名称，``None`` 视作空串。
        org_suffixes: 覆盖组织形式后缀表（默认取套件表）。
        region_prefixes: 覆盖行政区划前缀表（默认取套件表）。

    Returns:
        :class:`CompanyNameResult`。``ok`` 为 ``True`` 时 ``name`` 可直接落库。

    Examples:
        >>> normalize_company_name("  ＡＢＣ科技（上海）有限公司  ").name
        'ABC科技（上海）有限公司'
        >>> normalize_company_name("示例科技(上海)有限公司").name
        '示例科技（上海）有限公司'
        >>> normalize_company_name("示例    科技  有限公司").name
        '示例 科技 有限公司'
        >>> normalize_company_name(" ＡＢＣ科技(某市)有限公司 ").match_key
        'ABC科技'
        >>> normalize_company_name("x").ok
        False
    """
    text = "" if raw is None else str(raw)
    applied: list[str] = []

    # 零宽字符先去掉：它们既不是空白也不是可见字符，留着会让"看起来一样"的名称并不相等。
    cleaned = strip_zero_width(text)

    # --- 规则 1：去首尾空白 ---------------------------------------------------
    # ``strip`` 按 Unicode 空白判定，已覆盖全角空格 \u3000 与不换行空格 \u00a0。
    stripped = cleaned.strip(_SPACE_CHARS)
    if stripped != cleaned:
        applied.append("strip")

    # --- 规则 2：全角字母数字与空格转半角 -------------------------------------
    half = unicode_halfwidth(stripped)
    if half != stripped:
        applied.append("halfwidth")
    # 转换后再去一次首尾空白：全角空格转成半角后可能落在两端。
    half = half.strip(_SPACE_CHARS)

    # --- 规则 3：英文括号统一为中文括号（） -----------------------------------
    bracketed = unify_brackets_to_cjk(half)
    if bracketed != half:
        applied.append("brackets")

    # --- 规则 4：连续空格压成一个 ---------------------------------------------
    # 顺序很重要：规则 2 先把全角空格变成半角空格，这一条才能把它们一起压成一个。
    collapsed = collapse_spaces(bracketed).strip(_SPACE_CHARS)
    if collapsed != bracketed:
        applied.append("collapse_spaces")

    name = collapsed

    if not name:
        return CompanyNameResult(
            name="",
            raw=text,
            applied_rules=tuple(applied),
            issues=(_issue(COMPANY_NAME_INVALID, "企业名称为空（CRM_COMPANY_NAME_INVALID）"),),
        )
    if len(name) < MIN_NAME_LENGTH:
        return CompanyNameResult(
            name=name,
            raw=text,
            applied_rules=tuple(applied),
            issues=(
                _issue(
                    COMPANY_NAME_INVALID,
                    f"企业名称「{name}」规范化后只有 {len(name)} 个字符，"
                    f"长度须为 {MIN_NAME_LENGTH}–{MAX_NAME_LENGTH}（CRM_COMPANY_NAME_INVALID）",
                ),
            ),
        )
    if len(name) > MAX_NAME_LENGTH:
        return CompanyNameResult(
            name=name,
            raw=text,
            applied_rules=tuple(applied),
            issues=(
                _issue(
                    COMPANY_NAME_INVALID,
                    f"企业名称规范化后 {len(name)} 个字符，超过上限 {MAX_NAME_LENGTH}"
                    f"（CRM_COMPANY_NAME_INVALID）",
                ),
            ),
        )

    key, region, suffix = _derive_match_key(
        name, org_suffixes=org_suffixes, region_prefixes=region_prefixes
    )
    return CompanyNameResult(
        name=name,
        match_key=key,
        raw=text,
        applied_rules=tuple(applied),
        region_stripped=region,
        suffix_removed=suffix,
    )


def normalize_company_name_or_raise(raw: str | None, **kwargs: object) -> str:
    """便利函数：返回规范化名称，不合规时抛 :class:`ValueError`。

    服务层用它把 ``CRM_COMPANY_NAME_INVALID`` 转成 422；纯函数本身从不抛异常。

    Raises:
        ValueError: 规范化结果为空或长度不在 2–200。
    """
    result = normalize_company_name(raw, **kwargs)  # type: ignore[arg-type]
    if not result.ok:
        raise ValueError(result.issues[0]["message"])
    return result.name


# --------------------------------------------------------------------------------------
# match_key：在规范化名称之上折叠"同一家企业的不同写法"
# --------------------------------------------------------------------------------------
_EN_ORG_SUFFIXES: tuple[str, ...] = (
    "CO LTD",
    "CO., LTD",
    "COMPANY",
    "CORPORATION",
    "CORP",
    "INC",
    "LLC",
    "LTD",
    "LIMITED",
)

_ALL_PUNCT_WS_RE = re.compile(r"[\s\W_]+", re.UNICODE)

#: 内置繁简对照（最小集，零网络依赖）。扩展点：替换为离线 OpenCC 表。
_T2S_MAP: dict[str, str] = {
    "團": "团", "產": "产", "業": "业", "貿": "贸", "資": "资", "詢": "询",
    "際": "际", "網": "网", "絡": "络", "電": "电", "數": "数", "據": "据",
    "軟": "软", "開": "开", "發": "发", "設": "设", "計": "计", "報": "报",
    "關": "关", "會": "会", "議": "议", "務": "务", "華": "华", "東": "东",
    "國": "国", "區": "区", "處": "处", "與": "与", "總": "总", "責": "责",
    "監": "监", "營": "营", "銷": "销", "購": "购", "廣": "广", "蘇": "苏",
    "寧": "宁", "龍": "龙", "興": "兴", "實": "实", "樣": "样", "範": "范",
    "機": "机", "構": "构", "個": "个", "體": "体", "戶": "户", "創": "创",
    "專": "专", "從": "从", "來": "来", "備": "备", "價": "价", "億": "亿",
    "優": "优", "傳": "传", "債": "债", "儲": "储", "兩": "两", "冊": "册",
    "準": "准", "憑": "凭", "劃": "划", "剛": "刚", "勞": "劳", "動": "动",
    "勝": "胜", "勢": "势", "資": "资", "縣": "县", "雙": "双", "變": "变",
}


def _fold_t2s(s: str) -> str:
    return "".join(_T2S_MAP.get(ch, ch) for ch in s)


def _derive_match_key(
    name: str,
    *,
    org_suffixes: Sequence[str] | None,
    region_prefixes: Sequence[str] | None,
) -> tuple[str, str, str]:
    """由规范化名称派生 ``(match_key, region_stripped, suffix_removed)``。

    这是**检索键**的附加折叠，工单的四条规范化规则已在 :func:`normalize_company_name`
    里落定，这里不再改动 ``name`` 本身。
    """
    suffixes = tuple(sorted(org_suffixes or DEFAULT_ORG_SUFFIXES, key=len, reverse=True))
    regions = tuple(sorted(region_prefixes or DEFAULT_REGION_PREFIXES, key=len, reverse=True))

    src = _fold_t2s(name)

    # 括号：地名括号整体去掉，其余括号只去掉括号符号本身（保留内容）。
    def _drop_bracket(m: re.Match[str]) -> str:
        inner = _ALL_PUNCT_WS_RE.sub("", m.group(1))
        if inner and any(inner == r or inner.startswith(r) for r in regions):
            return ""
        return inner

    src = re.sub(r"（([^（）]*)）", _drop_bracket, src)

    region = ""
    for r in regions:
        if src.startswith(r):
            region = r
            src = src[len(r) :]
            break

    suffix = ""
    changed = True
    while changed:
        changed = False
        for s in suffixes:
            if src.endswith(s) and len(src) > len(s):
                src = src[: -len(s)]
                suffix = s + suffix
                changed = True
                break

    key = src.upper()
    key = _ALL_PUNCT_WS_RE.sub("", key)
    for en in _EN_ORG_SUFFIXES:
        compact = _ALL_PUNCT_WS_RE.sub("", en)
        if compact and key.endswith(compact) and len(key) > len(compact):
            key = key[: -len(compact)]
            break
    return key.strip(), region, suffix


def match_key(name: str) -> str:
    """只取匹配键的便利函数（线索/合同查重用）。

    Args:
        name: 已规范化或原始名称均可（内部会先规范化）。

    Returns:
        ``match_key``；名称不合规时返回 ``""``。

    Examples:
        >>> match_key("示例科技（上海）有限公司")
        '示例科技'
        >>> match_key("上海示例科技有限公司")
        '示例科技'
    """
    result = normalize_company_name(name)
    return result.match_key if result.ok else ""
