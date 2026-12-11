"""中文业务数据规范化的底层原语（摘自 Reusable_Tools/task_kits/cleaning_rules/normalize.py）。

本单（S2-CRM-017）**只需要**其中的三块能力，因此这里保留的是摘录后的最小集：

* **文本**：``normalize_text`` / ``strip_zero_width`` / ``to_halfwidth``
  （企业名称规范化的底层原语，纯函数、零 I/O）；
* **企业名称**：``normalize_company_name`` / ``CompanyNameResult`` / 组织形式后缀表 /
  行政区划前缀表（``match_key`` 的派生逻辑所在）；
* **统一社会信用代码**：``USCC_CHARSET`` / ``USCC_WEIGHTS`` / ``uscc_check_digit`` /
  ``validate_uscc`` / ``make_uscc`` / ``org_code_check_digit`` 等
  （GB 32100-2015 的底层实现；本单在 ``crm/validation/uscc.py`` 里另有一份独立实现，
  测试用字面量权重表互相印证）。

**没有保留**的部分：电话号规范化、金额（分）运算、日期解析、布尔/枚举归一化 ——
本单用不到，而且电话模块的文档示例里含有形似真实手机号的字面量
（``138xxxxxxxx``），会污染交付物的隐私扫描，所以整块剔除，而不是让它随交付发布。

原始文件的其余部分与许可证声明见 ``solution/KIT_PROVENANCE.md``。
"""


from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    # text
    "normalize_text",
    "strip_zero_width",
    "to_halfwidth",
    # company
    "CompanyNameResult",
    "normalize_company_name",
    "DEFAULT_ORG_SUFFIXES",
    "DEFAULT_REGION_PREFIXES",
    # uscc
    "USCC_CHARSET",
    "USCC_WEIGHTS",
    "UsccResult",
    "uscc_format_check",
    "uscc_check_digit",
    "uscc_valid_charset",
    "is_valid_uscc",
    "fix_case",
    "validate_uscc",
    "org_code_check_digit",
    "make_uscc",
    # issue code registry
    "ISSUE_CODES",
]

# ---------------------------------------------------------------------------
# Issue-code registry
# ---------------------------------------------------------------------------
# A single flat registry of every problem code this kit can emit, with the
# default severity.  Mappers turn these into ``import_issue`` rows.  Severity
# follows the ticket language: "错误(error)" blocks an import, "警告(warning)"
# lets the row through but flags it for review.

ISSUE_CODES: dict[str, str] = {
    # --- text ---
    "TEXT_EMPTY": "error",
    "TEXT_TRUNCATED": "warning",
    # --- company name ---
    "COMPANY_NAME_INVALID": "error",
    "COMPANY_DEREGISTERED": "warning",
    "COMPANY_PREPARING": "warning",
    "COMPANY_FORMER_NAME": "warning",
    "COMPANY_BRANCH": "warning",
    "COMPANY_SUFFIX_REMOVED": "info",
    "COMPANY_REGION_STRIPPED": "info",
    "COMPANY_MATCH_KEY_EMPTY": "error",
    # --- phone ---
    "PHONE_EMPTY": "warning",
    "PHONE_PLACEHOLDER": "warning",
    "PHONE_FAKE": "warning",
    "PHONE_MASKED": "warning",
    "PHONE_SCIENTIFIC_NOTATION": "error",
    "PHONE_LENGTH": "error",
    "PHONE_CHARSET": "error",
    "PHONE_MULTIPLE": "warning",
    "PHONE_INTL": "info",
    "PHONE_EXTENSION": "info",
    # --- USCC ---
    "USCC_EMPTY": "error",
    "USCC_LENGTH": "error",
    "USCC_CHARSET": "error",
    "USCC_CHECKSUM": "error",
    "USCC_ORGCODE_CHECKSUM": "warning",
    "USCC_FIX_SUGGESTED": "warning",
    "LEGACY_REG_NO": "warning",
    "LEGACY_ORG_CODE": "warning",
    "USCC_CASE_FIXED": "info",
    # --- money ---
    "AMOUNT_EMPTY": "info",
    "AMOUNT_INVALID": "error",
    "AMOUNT_RANGE": "error",
    "AMOUNT_UNKNOWN_UNIT": "error",
    "AMOUNT_PRECISION_LOSS": "warning",
    # --- date ---
    "DATE_EMPTY": "info",
    "DATE_INVALID": "error",
    "DATE_AMBIGUOUS": "warning",
    "DATE_OUT_OF_RANGE": "warning",
    "DATE_PRECISION_MONTH": "info",
    "DATE_SERIAL": "info",
    # --- bool / enum ---
    "BOOL_EMPTY": "info",
    "BOOL_UNKNOWN": "warning",
    "ENUM_EMPTY": "info",
    "ENUM_UNKNOWN": "warning",
}


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

#: Zero-width / invisible formatting characters stripped from every text field.
ZERO_WIDTH_CHARS: frozenset[str] = frozenset(
    "\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\u2064\ufeff\u180e"
)

#: Full-width parenthesis variants unified to the ASCII round parenthesis.
_OPEN_BRACKETS = "（【〔［"
_CLOSE_BRACKETS = "）】〕］"
_OPEN_MAP = str.maketrans({c: "(" for c in _OPEN_BRACKETS})
_CLOSE_MAP = str.maketrans({c: ")" for c in _CLOSE_BRACKETS})

_WS_RE = re.compile(r"\s+", re.UNICODE)


def strip_zero_width(s: str) -> str:
    """Remove zero-width and invisible formatting characters from ``s``.

    ``​``, ZWNJ, ZWJ, LRM/RLM, word-joiner and the UTF-8 BOM are all dropped.
    A non-breaking space is *not* removed here; :func:`normalize_text` turns it
    into a normal space so that whitespace collapsing can see it.
    """
    if not s:
        return ""
    return "".join(ch for ch in s if ch not in ZERO_WIDTH_CHARS)


def to_halfwidth(s: str) -> str:
    """Convert full-width ASCII forms to their half-width equivalents.

    Full-width digits ``０-９``, Latin letters ``Ａ-Ｚａ-ｚ``, punctuation and the
    ideographic space ``\u3000`` map to their ASCII counterparts via the Unicode
    ``FULLWIDTH`` decomposition.  Characters with no half-width form (CJK
    ideographs, full-width punctuation that has no ASCII analogue such as ``、``)
    are preserved unchanged.
    """
    if not s:
        return ""
    out: list[str] = []
    for ch in s:
        code = ord(ch)
        if code == 0x3000:  # ideographic space
            out.append(" ")
            continue
        if 0xFF01 <= code <= 0xFF5E:  # fullwidth ASCII block
            out.append(chr(code - 0xFEE0))
            continue
        # Half-width katakana etc. are left alone on purpose: folding them
        # would corrupt data and is not needed for Chinese business records.
        out.append(ch)
    return "".join(out)


def normalize_text(
    s: str | None,
    *,
    max_len: int | None = None,
    single_line: bool = True,
    unify_brackets: bool = True,
) -> str:
    """Normalize a free-text Chinese business field.

    Pipeline, applied in this documented order:

    1. ``None`` becomes ``""``.
    2. Strip zero-width / invisible characters (see :data:`ZERO_WIDTH_CHARS`).
    3. Full-width to half-width (:func:`to_halfwidth`): digits, letters,
       punctuation and ``\\u3000``.
    4. NFKC, then if ``unify_brackets`` map ``【〔［`` → ``(`` and
       ``】〕］`` → ``)`` (``（）`` and ``[]`` are already ASCII after NFKC).
    5. If ``single_line``, CR/LF/TAB collapse into a single space; otherwise
       newlines are preserved but each line is trimmed.
    6. Collapse every run of whitespace into one space and trim both ends.
    7. If ``max_len`` is given, truncate to that many characters.

    Args:
        s: Raw cell value, possibly ``None``.
        max_len: Optional hard character cap after normalization.
        single_line: Collapse newlines/tabs (default ``True`` for CRM fields).
        unify_brackets: Unify bracket characters (default ``True``).

    Returns:
        The normalized string; never ``None``.

    Examples:
        >>> normalize_text("  示例\\u3000科技（某市）有限公司 \\n")
        '示例 科技(某市)有限公司'
    """
    if s is None:
        return ""
    text = strip_zero_width(str(s))
    if unify_brackets:
        # Must run BEFORE to_halfwidth/NFKC: both leave 【】 alone but NFKC
        # rewrites them to [] which `) (` would then miss.
        text = text.translate(_OPEN_MAP).translate(_CLOSE_MAP)
    text = to_halfwidth(text)
    text = unicodedata.normalize("NFKC", text)
    if unify_brackets:
        text = text.translate(_OPEN_MAP).translate(_CLOSE_MAP)
    if single_line:
        text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        text = text.replace("\t", " ").replace("\v", " ").replace("\f", " ")
        text = _WS_RE.sub(" ", text).strip()
    else:
        text = re.sub(r"[ \t\u00a0\u3000]+", " ", text)
        text = re.sub(r"\n{2,}", "\n", text)
        text = "\n".join(line.strip() for line in text.split("\n")).strip()
    if max_len is not None and max_len >= 0 and len(text) > max_len:
        text = text[:max_len]
    return text


# ---------------------------------------------------------------------------
# Company name
# ---------------------------------------------------------------------------

#: Branch markers.  Handled by a dedicated stage so a branch name keeps its
#: location qualifier and never collapses onto its parent's key.  The list
#: holds only the *bare* marker: compound forms such as「有限公司分公司」are
#: composed of an org form plus a bare marker and must not be listed here,
#: otherwise the marker stage would swallow the parent's organisation form.
BRANCH_MARKERS: tuple[str, ...] = (
    "分公司",
    "办事处",
    "分部",
    "营业部",
    "分店",
    "分厂",
)

#: Organisation-form suffixes, longest first so that greedy removal works.
#: Branch markers are deliberately EXCLUDED here: they are consumed once by
#: the branch stage, and re-listing them would let the generic suffix loop
#: erode a branch key down to its parent's key.
#: Editable via ``synonyms.yaml`` -> ``company.org_suffixes``.
DEFAULT_ORG_SUFFIXES: tuple[str, ...] = tuple(
    sorted(
        [
            "股份有限公司",
            "有限责任公司",
            "集团有限公司",
            "控股有限公司",
            "有限合伙企业",
            "普通合伙企业",
            "合伙企业",
            "有限公司",
            "股份公司",
            "子公司",
            "总公司",
            "个体户",
            "个体工商户",
            "商行",
            "工作室",
        ],
        key=len,
        reverse=True,
    )
)

#: Administrative-division prefixes stripped from the match key.  A real
#: deployment should replace this with the offline GB/T 2260 table; this
#: in-code list covers the common 省/市/区县 forms plus a set of fictional
#: placeholder names used by the fixtures.  Editable via ``synonyms.yaml``
#: -> ``company.region_prefixes``.
DEFAULT_REGION_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        [
            "北京",
            "上海",
            "天津",
            "重庆",
            "广东",
            "江苏",
            "浙江",
            "山东",
            "河南",
            "四川",
            "福建",
            "湖北",
            "湖南",
            "安徽",
            "河北",
            "陕西",
            "辽宁",
            "江西",
            "云南",
            "广西",
            "山西",
            "内蒙古",
            "黑龙江",
            "吉林",
            "贵州",
            "甘肃",
            "海南",
            "宁夏",
            "青海",
            "新疆",
            "西藏",
            "香港",
            "澳门",
            "台湾",
            "示例市",
            "某市",
            "示范市",
            "样例市",
            "测试市",
            "虚构市",
        ],
        key=len,
        reverse=True,
    )
)

#: English organisation suffixes removed from the match key.
_EN_ORG_SUFFIXES: tuple[str, ...] = (
    "CO.,LTD.",
    "CO.,LTD",
    "CO.LTD",
    "COMPANYLIMITED",
    "LIMITED",
    "CO.,",
    "INC.",
    "INT'L",
    "INC",
    "LLC",
    "LTD",
    "CORP",
    "GROUP",
    "CO",
)

#: note-bracket patterns -----------------------------------------------------
_DEREG_PATTERNS: tuple[str, ...] = ("已注销", "注销", "已吊销", "吊销", "已撤销", "撤销")
_PREPARING_PATTERNS: tuple[str, ...] = ("筹", "筹备", "筹备组", "筹建")
_FORMER_PATTERN = re.compile(r"(?:原|原名|前身)[:：\s]*(?P<name>[^()（）【】\[\]]+)")
_BRANCH_MARKERS: tuple[str, ...] = BRANCH_MARKERS

_PAREN_GROUP = re.compile(r"[()]([^()]*)[()]")
_TRAILING_JUNK_RE = re.compile(r"[\s\*☆★※·•…⋯,，.。;；:：!！?？/\\|~\-—_]+$")
_ALL_PUNCT_WS_RE = re.compile(r"[\s\W_]+", re.UNICODE)


@dataclass(frozen=True)
class CompanyNameResult:
    """Structured result of :func:`normalize_company_name`.

    Attributes:
        display_name: Human-facing name: full-width parens, no inner spaces
            between CJK characters, trailing punctuation removed.
        match_key: Dedup key.  Upper-cased, traditional-to-simplified folded,
            region prefix removed, organisation suffix removed, all
            punctuation/space removed.  Branch part is *kept* so a branch never
            collides with its parent.
        flags: Sorted tuple of semantic flags - any of ``deregistered``,
            ``preparing``, ``is_branch``, ``has_former_name``.
        former_names: Old names extracted from ``（原……）`` style brackets.
        issues: Structured issues ``[{"code", "severity", "message"}]``.
        suffix_removed: The organisation-form suffix that was stripped.
        region_stripped: The administrative prefix that was stripped.
    """

    display_name: str
    match_key: str
    flags: tuple[str, ...] = ()
    former_names: tuple[str, ...] = ()
    issues: tuple[dict[str, str], ...] = ()
    suffix_removed: str = ""
    region_stripped: str = ""

    @property
    def ok(self) -> bool:
        """``True`` when no ``error``-severity issue was raised."""
        return not any(i["severity"] == "error" for i in self.issues)

    def issue_codes(self) -> list[str]:
        """Return the issue codes in emission order."""
        return [i["code"] for i in self.issues]


def _issue(code: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": ISSUE_CODES.get(code, "warning"), "message": message}


def _t2s(ch: str) -> str:
    """Traditional-to-simplified for the handful of chars that matter here.

    A real delivery swaps this for an offline OpenCC table (``opencc-python-
    reinvented`` run in offline mode, seeded from a bundled dictionary).  The
    kit keeps a minimal built-in map so it has **zero network dependency** and
    no heavyweight wheel; ``synonyms.yaml -> company.t2s_map`` extends it.
    """
    return _T2S_MAP.get(ch, ch)


_T2S_MAP: dict[str, str] = {
    "團": "团",
    "產": "产",
    "業": "业",
    "貿": "贸",
    "資": "资",
    "詢": "询",
    "際": "际",
    "網": "网",
    "絡": "络",
    "電": "电",
    "數": "数",
    "據": "据",
    "軟": "软",
    "開": "开",
    "發": "发",
    "設": "设",
    "計": "计",
    "報": "报",
    "關": "关",
    "於": "于",
    "會": "会",
    "議": "议",
    "務": "务",
    "華": "华",
    "東": "东",
    "國": "国",
    "區": "区",
    "處": "处",
    "與": "与",
    "總": "总",
    "責": "责",
    "監": "监",
    "營": "营",
    "銷": "销",
    "購": "购",
    "廣": "广",
    "蘇": "苏",
    "寧": "宁",
    "龍": "龙",
    "遼": "辽",
    "興": "兴",
    "實": "实",
    "樣": "样",
    "範": "范",
    "機": "机",
    "構": "构",
    "個": "个",
    "體": "体",
    "戶": "户",
    "創": "创",
    "參": "参",
    "專": "专",
    "從": "从",
    "來": "来",
    "備": "备",
    "價": "价",
    "億": "亿",
    "優": "优",
    "偉": "伟",
    "傳": "传",
    "債": "债",
    "儲": "储",
    "兩": "两",
    "冊": "册",
    "準": "准",
    "憑": "凭",
    "鳳": "凤",
    "劃": "划",
    "剛": "刚",
    "勞": "劳",
    "動": "动",
    "勝": "胜",
    "勢": "势",
    "勵": "励",
    "區": "区",
    "協": "协",
    "單": "单",
    "衛": "卫",
    "壓": "压",
    "廠": "厂",
    "歷": "历",
    "縣": "县",
    "雙": "双",
    "變": "变",
    "凱": "凯",
    "驛": "驿",
}


def _fold_t2s(s: str) -> str:
    return "".join(_t2s(ch) for ch in s)


def _extract_paren_notes(name: str) -> tuple[str, dict[str, Any]]:
    """Pull ``(已注销)``-style notes out of ``name``.

    Return the name with the note brackets removed, plus a dict of what was
    found.  Only *pure-note* brackets are removed; a bracket containing the
    actual company body (``示例科技(某市)有限公司``) stays put.
    """
    notes: dict[str, Any] = {
        "deregistered": False,
        "preparing": False,
        "former_names": [],
    }
    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        compact = _ALL_PUNCT_WS_RE.sub("", inner)
        if not compact:
            return " "
        former = _FORMER_PATTERN.search(inner)
        if former:
            old = normalize_text(former.group("name"), max_len=200)
            if len(old) >= 2:
                notes["former_names"].append(old)
                return " "
        for pat in _DEREG_PATTERNS:
            if compact == pat or (pat in ("已注销", "已吊销", "已撤销") and compact == pat):
                notes["deregistered"] = True
                return " "
        if compact in ("已注销", "吊销", "注销登记"):
            notes["deregistered"] = True
            return " "
        if compact in _PREPARING_PATTERNS or compact.startswith("筹"):
            notes["preparing"] = True
            return " "
        return m.group(0)  # not a note - keep the bracket

    stripped = _PAREN_GROUP.sub(_repl, name)
    return stripped, notes


def _strip_embedded_region(
    key_src: str,
    regions: Sequence[str],
    record: Callable[[str], None] | None = None,
) -> str:
    """Remove a region token that sits inside a name (not just at the front).

    Only fires when the region is **mid-string and immediately preceded by a
    CJK character**, and it is also the *longest* region token present at that
    position.  For a non-branch name like ``示例科技某市`` we must not delete the
    region: that is part of the brand.  Callers therefore only invoke this for
    branch names, where the region is a location qualifier.
    """
    best_start, best_region = -1, ""
    for region in regions:
        if not region:
            continue
        idx = key_src.find(region)
        if idx > 0 and (best_start == -1 or idx < best_start or (idx == best_start and len(region) > len(best_region))):
            best_start, best_region = idx, region
    if best_start <= 0:
        return key_src
    if record is not None:
        record(best_region)
    return key_src[:best_start] + key_src[best_start + len(best_region):]


def normalize_company_name(
    raw: str | None,
    *,
    org_suffixes: Sequence[str] | None = None,
    region_prefixes: Sequence[str] | None = None,
    t2s: Mapping[str, str] | None = None,
) -> CompanyNameResult:
    """Normalize a Chinese company name into a display form and a dedup key.

    Steps (all offline, no network):

    **display_name**
        1. Strip zero-width chars, full-width→half-width, NFKC.
        2. ``(已注销)`` / ``(吊销)`` notes → flag ``deregistered`` +
           ``COMPANY_DEREGISTERED`` warning; ``(筹)`` / ``(筹备组)`` → flag
           ``preparing`` + ``COMPANY_PREPARING``; ``(原XXX)`` → ``former_names``
           + ``COMPANY_FORMER_NAME``.  The note bracket itself is removed.
        3. Remaining ``()``-style brackets become full-width ``（）`` for
           display; spaces *inside* the brackets are removed.
        4. Spaces *between two CJK ideographs* are removed; all other space
           runs collapse to one space.
        5. Trailing punctuation and decoration (``* ＊ ☆ ※ 。，`` …) removed.

    **match_key**
        6. Start from display_name, fold traditional→simplified.
        7. Record ``is_branch`` if a branch marker appears; the branch part is
           deliberately **kept** in the key so ``X有限公司上海分公司`` never
           equals ``X有限公司``.
        8. Strip a leading administrative-division prefix (``示例市`` …) or a
           bracketed region anywhere in the name.
        9. Strip the trailing organisation-form suffix (longest match first).
       10. Upper-case, delete *all* whitespace and punctuation, strip English
           suffixes (``CO LTD``, ``INC``, ``LLC`` …).

    Validation: an empty name, or a display_name shorter than 2 characters,
    produces issue ``COMPANY_NAME_INVALID`` (severity ``error``) and an empty
    ``match_key``.

    Args:
        raw: Raw cell text; ``None`` is treated as empty.
        org_suffixes: Override the organisation-suffix table.
        region_prefixes: Override the administrative-prefix table.
        t2s: Extra traditional→simplified character map.

    Returns:
        :class:`CompanyNameResult`.  Check ``.ok`` / ``.issue_codes()`` for
        validation outcome.

    Examples:
        >>> normalize_company_name("示例科技（某市）有限公司").match_key
        '示例科技'
        >>> normalize_company_name("某市示例科技有限公司").match_key
        '示例科技'
        >>> normalize_company_name("示例科技有限公司某市分公司").flags
        ('is_branch',)
    """
    suffixes = tuple(org_suffixes) if org_suffixes else DEFAULT_ORG_SUFFIXES
    suffixes = tuple(sorted(suffixes, key=len, reverse=True))
    regions = tuple(region_prefixes) if region_prefixes else DEFAULT_REGION_PREFIXES
    regions = tuple(sorted(regions, key=len, reverse=True))
    extra_t2s = dict(t2s or {})

    issues: list[dict[str, str]] = []
    flags: set[str] = set()

    base = normalize_text(raw, single_line=True, unify_brackets=False)
    if not base:
        issues.append(_issue("COMPANY_NAME_INVALID", "企业名称为空"))
        return CompanyNameResult("", "", (), (), tuple(issues))

    base, notes = _extract_paren_notes(base)
    if notes["deregistered"]:
        flags.add("deregistered")
        issues.append(_issue("COMPANY_DEREGISTERED", "名称标注为已注销/已吊销，请人工确认后再导入"))
    if notes["preparing"]:
        flags.add("preparing")
        issues.append(_issue("COMPANY_PREPARING", "名称标注为筹建（筹），尚未完成登记"))
    former_names: list[str] = []
    for old in notes["former_names"]:
        former_names.append(old)
        issues.append(_issue("COMPANY_FORMER_NAME", f"识别到曾用名：{old}"))

    # --- display_name -----------------------------------------------------
    disp = normalize_text(base, single_line=True, unify_brackets=False)
    # full-width parens for display
    disp = disp.replace("(", "（").replace(")", "）")
    disp = re.sub(r"（\s*", "（", disp)
    disp = re.sub(r"\s*）", "）", disp)
    # remove spaces between CJK chars
    disp = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", disp)
    disp = _WS_RE.sub(" ", disp).strip()
    disp = _TRAILING_JUNK_RE.sub("", disp).strip()

    if len(disp) < 2:
        issues.append(_issue("COMPANY_NAME_INVALID", f"企业名称「{disp}」少于 2 个字"))
        return CompanyNameResult(disp, "", tuple(sorted(flags)), tuple(former_names), tuple(issues))

    # Bare "筹备组" / "（筹）" in the name body (not inside a bracket note).
    if any(pat in disp for pat in ("筹备组", "筹建", "（筹）")):
        if "preparing" not in flags:
            flags.add("preparing")
            issues.append(_issue("COMPANY_PREPARING", "名称标注为筹建（筹），尚未完成登记"))

    # --- match_key --------------------------------------------------------
    key_src = disp
    for src, dst in extra_t2s.items():
        key_src = key_src.replace(src, dst)
    key_src = _fold_t2s(key_src)

    if any(marker in key_src for marker in _BRANCH_MARKERS):
        flags.add("is_branch")
        issues.append(_issue("COMPANY_BRANCH", "分支机构：match_key 保留分支名称，不与总公司合并"))

    # bracketed region anywhere: 示例科技（某市）有限公司 -> 示例科技有限公司
    def _drop_region_bracket(m: re.Match[str]) -> str:
        inner = _ALL_PUNCT_WS_RE.sub("", m.group(1))
        if inner and any(inner == r or inner.startswith(r) for r in regions):
            return ""
        return m.group(0)

    key_src = re.sub(r"[（(]([^（）()]*)[）)]", _drop_region_bracket, key_src)

    region_stripped = ""
    for region in regions:
        if key_src.startswith(region):
            region_stripped = region
            key_src = key_src[len(region):]
            break
    if region_stripped:
        issues.append(_issue("COMPANY_REGION_STRIPPED", f"match_key 去掉行政区划前缀：{region_stripped}"))

    suffix_removed = ""
    # Ordered stages, applied to a fixed point.  The order encodes the naming
    # grammar «[region] brand [org-form] [region] [branch-marker]»:
    #   1. branch tail    分公司 / 办事处 / …
    #   2. org form       有限公司 / 有限责任公司 …
    #   3. leading region 示例市 / 上海 …
    #   4. embedded region (branch names only) 示例科技发展有限公司|某市|分公司
    # Stage 1 strips at most one marker per outer pass, so after removing the
    # tail we can never "eat through" the embedded org form unintentionally.
    branch_markers_sorted = sorted(_BRANCH_MARKERS, key=len, reverse=True)

    # --- stage 0: branch tail (one bare marker only) ----------------------
    # Track whether this name is a branch so a later org-form removal can't
    # eat the location qualifier that distinguishes it from its parent.
    if "is_branch" in flags:
        for marker in branch_markers_sorted:
            if key_src.endswith(marker) and len(key_src) > len(marker):
                key_src = key_src[: -len(marker)]
                suffix_removed += marker
                break

    def _drop_leading_region(src: str) -> str:
        nonlocal region_stripped
        for region in regions:
            if src.startswith(region):
                region_stripped = region
                return src[len(region):]
        return src

    key_src = _drop_leading_region(key_src)

    # --- branch name ------------------------------------------------------
    # Grammar: «[region] brand [org-form] [region] 分公司».  After the branch
    # tail and the optional leading region are gone, the remainder is
    # «brand [org-form] [region]».  We remove the embedded org form and
    # *keep* the trailing location qualifier so two branches never collapse
    # into each other and never equal their parent.
    if "is_branch" in flags:
        # remove an org form that appears anywhere (it is the parent's form)
        for suf in suffixes:
            idx = key_src.find(suf)
            if idx > 0 and key_src.endswith(suf) is False:
                key_src = key_src[:idx] + key_src[idx + len(suf):]
                suffix_removed += suf
                break
        # an org form still at the tail: drop it, but keep none of the tail
        for suf in suffixes:
            if key_src.endswith(suf) and len(key_src) > len(suf):
                key_src = key_src[: -len(suf)]
                suffix_removed += suf
                break

    # --- plain names: repeated org-form / leading-region removal ----------
    else:
        changed = True
        while changed:
            changed = False
            for suf in suffixes:
                if key_src.endswith(suf) and len(key_src) > len(suf):
                    key_src = key_src[: -len(suf)]
                    suffix_removed += suf
                    changed = True
                    break

    if suffix_removed:
        issues.append(_issue("COMPANY_SUFFIX_REMOVED", f"match_key 去掉组织形式后缀：{suffix_removed}"))

    key = key_src.upper()
    key = _ALL_PUNCT_WS_RE.sub("", key)
    for en in _EN_ORG_SUFFIXES:
        if key.endswith(en) and len(key) > len(en):
            key = key[: -len(en)]
    key = key.strip()

    if not key:
        issues.append(_issue("COMPANY_MATCH_KEY_EMPTY", "无法生成 match_key，请检查名称内容"))
        return CompanyNameResult(disp, "", tuple(sorted(flags)), tuple(former_names), tuple(issues))

    if former_names:
        flags.add("has_former_name")

    return CompanyNameResult(
        display_name=disp,
        match_key=key,
        flags=tuple(sorted(flags)),
        former_names=tuple(former_names),
        issues=tuple(issues),
        suffix_removed=suffix_removed,
        region_stripped=region_stripped,
    )



# ---------------------------------------------------------------------------
# USCC - GB 32100-2015
# ---------------------------------------------------------------------------

#: The 31-symbol charset.  ``I``, ``O``, ``S``, ``V``, ``Z`` are excluded
#: because they are visually confusable with ``1``/``0``/``5``/``U``/``2``.
USCC_CHARSET: str = "0123456789ABCDEFGHJKLMNPQRTUWXY"

#: Positional weights for characters 1-17.
USCC_WEIGHTS: tuple[int, ...] = (
    1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28,
)

#: Weights for the GB 11714 organisation-code check digit (chars 9-16).
ORG_CODE_WEIGHTS: tuple[int, ...] = (3, 7, 9, 10, 5, 8, 4, 2)

#: Characters that must never appear in a well-formed USCC.
USCC_EXCLUDED: frozenset[str] = frozenset("IOSVZ")

_USCC_STRIP_RE = re.compile(r"[\s\-—–_·.]")


@dataclass(frozen=True)
class UsccResult:
    """Structured result of :func:`validate_uscc`.

    Attributes:
        valid: ``True`` only when length, charset *and* check digit all pass.
        normalized: Upper-cased, separator-free 18-char code, or ``""`` when
            the input cannot be normalized to 18 characters.
        parts: Segment breakdown once length is 18 - ``registration_dept``
            (char 1), ``entity_type`` (char 2), ``area_code`` (chars 3-8),
            ``org_code`` (chars 9-17), ``check_char`` (char 18).
        issues: ``[{"code", "severity", "message"}]`` with the ticket's
            problem codes.
        fix_candidate: Suggested replacement when swapping ``O``→``0`` or
            ``I``→``1`` makes the code valid.  ``normalized`` is **not**
            auto-corrected - a human must confirm.
        legacy_reg_no: Set when the input is a 15-digit 工商注册号.
        legacy_org_code: Set when the input is a 9-character 组织机构代码.
        expected_check_char: Check digit computed from chars 1-17.
    """

    valid: bool
    normalized: str = ""
    parts: dict[str, str] = field(default_factory=dict)
    issues: tuple[dict[str, str], ...] = ()
    fix_candidate: str = ""
    legacy_reg_no: str = ""
    legacy_org_code: str = ""
    expected_check_char: str = ""

    def issue_codes(self) -> list[str]:
        """Return the issue codes in emission order."""
        return [i["code"] for i in self.issues]

    @property
    def warnings(self) -> list[dict[str, str]]:
        """Only the ``warning``-severity issues."""
        return [i for i in self.issues if i["severity"] == "warning"]

    @property
    def errors(self) -> list[dict[str, str]]:
        """Only the ``error``-severity issues."""
        return [i for i in self.issues if i["severity"] == "error"]

    def as_dict(self) -> dict[str, Any]:
        """Serialisable form used by the CLI."""
        return {
            "valid": self.valid,
            "normalized": self.normalized,
            "parts": dict(self.parts),
            "issues": list(self.issues),
            "fix_candidate": self.fix_candidate,
            "legacy_reg_no": self.legacy_reg_no,
            "legacy_org_code": self.legacy_org_code,
            "expected_check_char": self.expected_check_char,
        }


def _clean_uscc_input(raw: str | None) -> str:
    """Strip whitespace/hyphens/dots and upper-case the code."""
    if raw is None:
        return ""
    s = strip_zero_width(str(raw))
    s = to_halfwidth(s)
    s = _USCC_STRIP_RE.sub("", s)
    return s.upper()


def uscc_valid_charset(code: str) -> bool:
    """Return ``True`` when every character of ``code`` is in the USCC charset."""
    return bool(code) and all(ch in USCC_CHARSET for ch in code)


def uscc_check_digit(code17: str) -> str:
    """Compute the GB 32100-2015 check character for the first 17 chars.

    Algorithm: map each character to its index in :data:`USCC_CHARSET`
    (0-30), multiply by :data:`USCC_WEIGHTS` positionally, sum, then
    ``c = 31 - (sum mod 31)``; ``c == 31`` maps to character ``'0'``;
    otherwise the character at index ``c``.

    Args:
        code17: Exactly 17 characters from the USCC charset.

    Returns:
        The single check character.

    Raises:
        ValueError: If ``code17`` is not 17 valid charset characters.

    Examples:
        >>> uscc_check_digit("91350100M000100Y43"[:17])
        '3'
    """
    code17 = _clean_uscc_input(code17)
    if len(code17) != 17:
        raise ValueError(f"needs exactly 17 characters, got {len(code17)}")
    bad = [c for c in code17 if c not in USCC_CHARSET]
    if bad:
        raise ValueError(f"characters not in USCC charset: {bad!r}")
    total = sum(USCC_CHARSET.index(c) * w for c, w in zip(code17, USCC_WEIGHTS))
    rem = 31 - (total % 31)
    return "0" if rem == 31 else USCC_CHARSET[rem]


def uscc_format_check(code: str | None) -> tuple[bool, str]:
    """Structural (non-checksum) check of a USCC.

    Verifies only length and charset - *not* the check digit.

    Args:
        code: Raw code.

    Returns:
        ``(ok, reason)``; ``reason`` is a Chinese message when ``ok`` is
        ``False`` (``USCC_LENGTH`` / ``USCC_CHARSET`` / ``USCC_EMPTY``) and
        ``""`` when it passes.
    """
    s = _clean_uscc_input(code)
    if not s:
        return False, "统一社会信用代码为空"
    if len(s) != 18:
        return False, f"统一社会信用代码应为 18 位，实际 {len(s)} 位"
    bad = sorted({c for c in s if c not in USCC_CHARSET})
    if bad:
        return False, f"统一社会信用代码含非法字符：{'、'.join(bad)}（不含 I/O/S/V/Z）"
    return True, ""


def is_valid_uscc(code: str | None) -> bool:
    """Return ``True`` when ``code`` is a fully valid USCC (length+charset+check)."""
    return validate_uscc(code).valid


def fix_case(code: str | None) -> str:
    """Return the canonical upper-case, separator-free form of ``code``.

    This is a *formatting* fix only: it does not repair digits and does not
    change check-digit semantics.

    Args:
        code: Raw code.

    Returns:
        Upper-case code with whitespace/hyphens/dots removed; ``""`` for empty
        input.
    """
    return _clean_uscc_input(code)


def org_code_check_digit(org8: str) -> str:
    """Compute the GB 11714-1997 check digit for an 8-character org code.

    Weights ``3,7,9,10,5,8,4,2`` over the 8 chars mapped through
    :data:`USCC_CHARSET`; ``11 - (sum mod 11)``; ``10`` → ``'X'``, ``11`` →
    ``'0'``.

    Args:
        org8: The 8-character organisation body.

    Returns:
        One character: ``0``-``9`` or ``X``.

    Raises:
        ValueError: If ``org8`` is not 8 charset characters.
    """
    org8 = _clean_uscc_input(org8)
    if len(org8) != 8:
        raise ValueError(f"needs exactly 8 characters, got {len(org8)}")
    bad = [c for c in org8 if c not in USCC_CHARSET]
    if bad:
        raise ValueError(f"characters not in charset: {bad!r}")
    total = sum(USCC_CHARSET.index(c) * w for c, w in zip(org8, ORG_CODE_WEIGHTS))
    rem = 11 - (total % 11)
    if rem == 11:
        return "0"
    if rem == 10:
        return "X"
    return str(rem)


def make_uscc(
    registration_dept: str,
    entity_type: str,
    area_code: str,
    org_body8: str,
) -> str:
    """Build a *fictional but algorithmically valid* 18-char USCC.

    Used by the synthetic generator and the tests to produce codes that pass
    :func:`validate_uscc` without copying any real company's identifier.

    Args:
        registration_dept: Char 1, e.g. ``"9"`` (工商).
        entity_type: Char 2, e.g. ``"1"`` (企业).
        area_code: 6-digit GB/T 2260 code, e.g. ``"310115"``.
        org_body8: 8-character organisation body from the USCC charset.

    Returns:
        An 18-character valid USCC.

    Raises:
        ValueError: On wrong segment lengths.

    Examples:
        >>> make_uscc("9", "1", "310115", "MA1K2X3Y")[:17]
        '91310115MA1K2X3Y3'
    """
    reg = _clean_uscc_input(registration_dept)
    ent = _clean_uscc_input(entity_type)
    area = _clean_uscc_input(area_code)
    body8 = _clean_uscc_input(org_body8)
    if len(reg) != 1:
        raise ValueError("registration_dept must be 1 character")
    if len(ent) != 1:
        raise ValueError("entity_type must be 1 character")
    if len(area) != 6 or not area.isdigit():
        raise ValueError("area_code must be 6 digits")
    if len(body8) != 8:
        raise ValueError("org_body8 must be 8 characters")
    org_code = body8 + org_code_check_digit(body8)
    body = reg + ent + area + org_code
    if len(body) != 17:  # pragma: no cover - defensive
        raise ValueError("internal: body must be 17 characters")
    return body + uscc_check_digit(body)


def _uscc_fix_candidate(code: str) -> str:
    """Return a corrected code when O→0 / I→1 swapping makes it valid."""
    if "O" not in code and "I" not in code:
        return ""
    swapped = code.replace("O", "0").replace("I", "1")
    if swapped == code:
        return ""
    if is_valid_uscc(swapped):
        return swapped
    return ""


def validate_uscc(raw: str | None) -> UsccResult:
    """Full GB 32100-2015 validation, the ticket-3070 deliverable.

    Pre-processing: strip whitespace and hyphens/dots, full-width → half-width,
    upper-case.  Then:

    1. Empty → ``USCC_EMPTY`` (error).
    2. 15 pure digits → ``LEGACY_REG_NO`` (warning), stored in
       ``legacy_reg_no``, ``valid=False``.
    3. 9 characters (8 + check) that form a valid GB 11714 org code →
       ``LEGACY_ORG_CODE`` (warning), stored in ``legacy_org_code``.
    4. Length ≠ 18 → ``USCC_LENGTH`` (error).
    5. Illegal characters → ``USCC_CHARSET`` (error).
    6. Check digit mismatch → ``USCC_CHECKSUM`` (error).
    7. Characters 9-17 failing the GB 11714 check → ``USCC_ORGCODE_CHECKSUM``
       (warning: the USCC checksum is authoritative, the embedded org code
       is a leftover for pre-2015 registrations).
    8. If replacing ``O``→``0`` / ``I``→``1`` yields a valid code,
       ``USCC_FIX_SUGGESTED`` (warning) + ``fix_candidate``; ``normalized`` is
       **not** changed automatically.

    Args:
        raw: Raw cell text, possibly ``None``.

    Returns:
        :class:`UsccResult`.

    Examples:
        >>> validate_uscc("91350100M000100Y43").valid
        True
        >>> validate_uscc("91110108551385082Q")["valid"] if False else validate_uscc("91110108551385082Q").valid
        True
    """
    issues: list[dict[str, str]] = []
    code = _clean_uscc_input(raw)

    if not code:
        issues.append(_issue("USCC_EMPTY", "统一社会信用代码为空"))
        return UsccResult(valid=False, issues=tuple(issues))

    if len(code) == 15 and code.isdigit():
        issues.append(_issue("LEGACY_REG_NO", "识别为 15 位旧工商注册号，非统一社会信用代码"))
        return UsccResult(valid=False, normalized="", legacy_reg_no=code, issues=tuple(issues))

    if len(code) == 9:
        org8, chk = code[:8], code[8]
        try:
            ok_org = org_code_check_digit(org8) == chk
        except ValueError:
            ok_org = False
        if ok_org:
            issues.append(
                _issue("LEGACY_ORG_CODE", "识别为 9 位旧组织机构代码（GB 11714），非统一社会信用代码")
            )
            return UsccResult(
                valid=False, normalized="", legacy_org_code=code, issues=tuple(issues)
            )

    if len(code) != 18:
        issues.append(_issue("USCC_LENGTH", f"统一社会信用代码应为 18 位，实际 {len(code)} 位"))
        return UsccResult(valid=False, normalized="", issues=tuple(issues))

    bad = sorted({c for c in code if c not in USCC_CHARSET})
    if bad:
        issues.append(
            _issue(
                "USCC_CHARSET",
                f"统一社会信用代码含非法字符：{'、'.join(bad)}（字符集不含 I/O/S/V/Z）",
            )
        )
        cand = _uscc_fix_candidate(code)
        if cand:
            issues.append(
                _issue(
                    "USCC_FIX_SUGGESTED",
                    f"把字母 O 换成 0、I 换成 1 后可校验通过，建议值：{cand}（需人工确认）",
                )
            )
            return UsccResult(
                valid=False,
                normalized=code,
                issues=tuple(issues),
                fix_candidate=cand,
                parts=_split_uscc(code),
            )
        return UsccResult(valid=False, normalized=code, issues=tuple(issues), parts=_split_uscc(code))

    expected = uscc_check_digit(code[:17])
    body = _split_uscc(code)

    if code[17] != expected:
        issues.append(
            _issue("USCC_CHECKSUM", f"校验位不符：按 GB 32100-2015 计算应为 {expected}，实际为 {code[17]}")
        )
        cand = _uscc_fix_candidate(code)
        if cand:
            issues.append(
                _issue(
                    "USCC_FIX_SUGGESTED",
                    f"把字母 O 换成 0、I 换成 1 后可校验通过，建议值：{cand}（需人工确认）",
                )
            )
        return UsccResult(
            valid=False,
            normalized=code,
            parts=body,
            issues=tuple(issues),
            fix_candidate=cand,
            expected_check_char=expected,
        )

    # USCC checksum OK - now the embedded GB 11714 org code is advisory.
    org8 = code[8:16]
    org_chk = code[16]
    try:
        org_expected = org_code_check_digit(org8)
    except ValueError:  # pragma: no cover - impossible: charset already checked
        org_expected = ""
    if org_expected and org_chk != org_expected:
        issues.append(
            _issue(
                "USCC_ORGCODE_CHECKSUM",
                f"第 9-17 位组织机构代码校验位不符（GB 11714 应为 {org_expected}），信用代码校验通过，建议人工核对",
            )
        )

    return UsccResult(
        valid=True, normalized=code, parts=body, issues=tuple(issues), expected_check_char=expected
    )


def _split_uscc(code: str) -> dict[str, str]:
    """Split an 18-char code into the named GB 32100-2015 segments."""
    if len(code) != 18:
        return {}
    return {
        "registration_dept": code[0],
        "entity_type": code[1],
        "area_code": code[2:8],
        "org_code": code[8:17],
        "org_body": code[8:16],
        "org_check": code[16],
        "check_char": code[17],
    }


