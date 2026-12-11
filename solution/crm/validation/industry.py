"""行业代码校验 —— GB/T 4754-2017 门类 + 大类（工单 S2-CRM-017）。

工单原文：「行业代码：必须存在于本单内置的 GB/T 4754-2017 门类 + 大类字典
``crm/data/industry_gbt4754.json``（门类 A–T 及其下 97 个大类），不存在返回 422
``CRM_INDUSTRY_INVALID``。」

接受两种写法：

* **门类**：``A``–``T`` 单字母（大小写不敏感，会被转大写）；
* **大类**：门类字母 + 2 位数字（如 ``I65``、``C39``），大小写不敏感。

不接受：三位以上、数字开头、门类字母与数字区间不匹配（如 ``A99``，A 门类只有 01–05）、
标准里不存在的大类（如 ``C12``，制造业最小大类是 13）。

``门类`` 也会被判为合法 —— 工单说"门类 + 大类字典"，即两级都可作为行业代码保存。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

__all__ = [
    "INDUSTRY_INVALID",
    "IndustryDict",
    "IndustryResult",
    "load_industry_dict",
    "validate_industry",
    "is_valid_industry",
    "DEFAULT_DICT_PATH",
]

#: 工单指定的错误码。
INDUSTRY_INVALID: Final[str] = "CRM_INDUSTRY_INVALID"

#: 内置字典位置（随 solution 一起交付）。
DEFAULT_DICT_PATH: Final[Path] = (
    Path(__file__).resolve().parents[1] / "data" / "industry_gbt4754.json"
)


@dataclass(frozen=True)
class IndustryDict:
    """已加载的 GB/T 4754-2017 字典（不可变，进程内缓存一份）。"""

    gates: dict[str, str]
    majors: dict[str, tuple[str, str]]

    @property
    def gate_count(self) -> int:
        """门类数量（应为 20）。"""
        return len(self.gates)

    @property
    def major_count(self) -> int:
        """大类数量（应为 97）。"""
        return len(self.majors)

    def gate_of(self, major_code: str) -> str:
        """返回大类所属门类代码；未知大类返回空串。"""
        entry = self.majors.get(major_code)
        return entry[1] if entry else ""

    def majors_of(self, gate_code: str) -> list[str]:
        """返回某门类下全部大类代码（升序）。"""
        return sorted(code for code, (_, gate) in self.majors.items() if gate == gate_code)

    def as_dict(self) -> dict[str, Any]:
        """可 JSON 序列化形式。"""
        return {
            "gate_count": self.gate_count,
            "major_count": self.major_count,
            "gates": dict(sorted(self.gates.items())),
            "majors": {code: {"name": name, "gate": gate} for code, (name, gate) in sorted(self.majors.items())},
        }


@lru_cache(maxsize=4)
def load_industry_dict(path: str | None = None) -> IndustryDict:
    """读取并缓存行业字典。

    Args:
        path: JSON 路径；``None`` 取 :data:`DEFAULT_DICT_PATH`。

    Returns:
        :class:`IndustryDict`。

    Raises:
        FileNotFoundError: 字典文件缺失。
        ValueError: JSON 结构不合规（缺字段、代码格式错）。
    """
    target = Path(path) if path else DEFAULT_DICT_PATH
    if not target.is_file():
        raise FileNotFoundError(f"行业字典不存在：{target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    gates_raw = payload.get("gates")
    majors_raw = payload.get("majors")
    if not isinstance(gates_raw, list) or not isinstance(majors_raw, list):
        raise ValueError("行业字典结构不合规：gates / majors 必须为数组")
    gates: dict[str, str] = {}
    for item in gates_raw:
        code = str(item["code"]).upper()
        gates[code] = str(item["name"])
    majors: dict[str, tuple[str, str]] = {}
    for item in majors_raw:
        code = str(item["code"]).upper()
        gate = str(item.get("gate") or code[0]).upper()
        majors[code] = (str(item["name"]), gate)
    return IndustryDict(gates=gates, majors=majors)


@dataclass(frozen=True)
class IndustryResult:
    """行业代码校验结果。

    Attributes:
        valid: 是否为字典里的门类或大类。
        normalized: 规范化后的大写代码（无法规范化时为空串）。
        level: ``"gate"`` / ``"major"`` / ``""``。
        name: 标准名称（合法时非空）。
        gate: 所属门类代码（门类本身即其自身）。
        message: 中文说明（合法时为空串）。
        code: 校验失败时的 422 错误码。
    """

    valid: bool
    normalized: str = ""
    level: str = ""
    name: str = ""
    gate: str = ""
    message: str = ""
    code: str = ""

    def as_dict(self) -> dict[str, Any]:
        """可 JSON 序列化形式。"""
        return {
            "valid": self.valid,
            "normalized": self.normalized,
            "level": self.level,
            "name": self.name,
            "gate": self.gate,
            "message": self.message,
            "code": self.code,
        }


def validate_industry(raw: str | None, *, path: str | None = None) -> IndustryResult:
    """校验行业代码是否存在于 GB/T 4754-2017 字典。

    Args:
        raw: 行业代码，如 ``"I65"`` / ``"i65"`` / ``"A"``。
        path: 覆盖字典路径（测试用）。

    Returns:
        :class:`IndustryResult`；``valid=False`` 时 ``code == CRM_INDUSTRY_INVALID``。

    Examples:
        >>> validate_industry("I65").name
        '软件和信息技术服务业'
        >>> validate_industry("i65").normalized
        'I65'
        >>> validate_industry("A").level
        'gate'
        >>> validate_industry("A99").valid
        False
        >>> validate_industry("C12").valid
        False
        >>> validate_industry(None).code
        'CRM_INDUSTRY_INVALID'
    """
    table = load_industry_dict(path)
    code = "" if raw is None else str(raw).strip().upper()
    if not code:
        return IndustryResult(
            valid=False,
            code=INDUSTRY_INVALID,
            message="行业代码不能为空（CRM_INDUSTRY_INVALID）",
        )
    if code in table.gates:
        return IndustryResult(
            valid=True,
            normalized=code,
            level="gate",
            name=table.gates[code],
            gate=code,
            message="",
        )
    if code in table.majors:
        name, gate = table.majors[code]
        return IndustryResult(
            valid=True,
            normalized=code,
            level="major",
            name=name,
            gate=gate,
            message="",
        )
    known_gate = code[0] if code and code[0] in table.gates else ""
    if known_gate:
        hint = f"；{known_gate} 门类现有大类：{table.majors_of(known_gate)}"
    else:
        hint = "；门类应为 A–T 中的单个字母，大类形如 I65"
    return IndustryResult(
        valid=False,
        code=INDUSTRY_INVALID,
        message=f"行业代码「{code}」不在 GB/T 4754-2017 字典中（CRM_INDUSTRY_INVALID）{hint}",
    )


def is_valid_industry(raw: str | None, *, path: str | None = None) -> bool:
    """``True`` 当且仅当 :func:`validate_industry` 判定合法。"""
    return validate_industry(raw, path=path).valid
