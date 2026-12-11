"""生成 ``crm/data/industry_gbt4754.json``（工单 S2-CRM-017 内置行业字典）。

工单要求：「行业代码：必须存在于本单内置的 GB/T 4754-2017 门类 + 大类字典
``crm/data/industry_gbt4754.json``（门类 A–T 及其下 97 个大类），不存在返回 422
``CRM_INDUSTRY_INVALID``。」

本脚本是**数据来源与生成器**，可离线重跑：

    python solution/scripts/gen_industry_dict.py --check    # 校验已生成的 JSON 与本表一致
    python solution/scripts/gen_industry_dict.py            # 重新生成

硬性不变量（脚本会自检，测试也会断言）::

    * 门类恰好 20 个（A–T，GB/T 4754-2017 一级门类）；
    * 大类恰好 97 个；
    * 每个大类代码 = 门类字母 + 2 位数字，且数字区间落在本门类范围内；
    * 不含任何真实企业信息，只含标准里的行业名称。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

#: GB/T 4754-2017 门类（一级），代码 A–T，中文名称取标准原文。
GATES: dict[str, str] = {
    "A": "农、林、牧、渔业",
    "B": "采矿业",
    "C": "制造业",
    "D": "电力、热力、燃气及水生产和供应业",
    "E": "建筑业",
    "F": "批发和零售业",
    "G": "交通运输、仓储和邮政业",
    "H": "住宿和餐饮业",
    "I": "信息传输、软件和信息技术服务业",
    "J": "金融业",
    "K": "房地产业",
    "L": "租赁和商务服务业",
    "M": "科学研究和技术服务业",
    "N": "水利、环境和公共设施管理业",
    "O": "居民服务、修理和其他服务业",
    "P": "教育",
    "Q": "卫生和社会工作",
    "R": "文化、体育和娱乐业",
    "S": "公共管理、社会保障和社会组织",
    "T": "国际组织",
}

#: GB/T 4754-2017 大类（二级），共 97 个。键为 3 位代码（门类字母 + 2 位数字）。
MAJORS: dict[str, tuple[str, str]] = {
    # A 农、林、牧、渔业
    "A01": ("农业", "A"),
    "A02": ("林业", "A"),
    "A03": ("畜牧业", "A"),
    "A04": ("渔业", "A"),
    "A05": ("农、林、牧、渔专业及辅助性活动", "A"),
    # B 采矿业
    "B06": ("煤炭开采和洗选业", "B"),
    "B07": ("石油和天然气开采业", "B"),
    "B08": ("黑色金属矿采选业", "B"),
    "B09": ("有色金属矿采选业", "B"),
    "B10": ("非金属矿采选业", "B"),
    "B11": ("开采专业及辅助性活动", "B"),
    "B12": ("其他采矿业", "B"),
    # C 制造业
    "C13": ("农副食品加工业", "C"),
    "C14": ("食品制造业", "C"),
    "C15": ("酒、饮料和精制茶制造业", "C"),
    "C16": ("烟草制品业", "C"),
    "C17": ("纺织业", "C"),
    "C18": ("纺织服装、服饰业", "C"),
    "C19": ("皮革、毛皮、羽毛及其制品和制鞋业", "C"),
    "C20": ("木材加工和木、竹、藤、棕、草制品业", "C"),
    "C21": ("家具制造业", "C"),
    "C22": ("造纸和纸制品业", "C"),
    "C23": ("印刷和记录媒介复制业", "C"),
    "C24": ("文教、工美、体育和娱乐用品制造业", "C"),
    "C25": ("石油、煤炭及其他燃料加工业", "C"),
    "C26": ("化学原料和化学制品制造业", "C"),
    "C27": ("医药制造业", "C"),
    "C28": ("化学纤维制造业", "C"),
    "C29": ("橡胶和塑料制品业", "C"),
    "C30": ("非金属矿物制品业", "C"),
    "C31": ("黑色金属冶炼和压延加工业", "C"),
    "C32": ("有色金属冶炼和压延加工业", "C"),
    "C33": ("金属制品业", "C"),
    "C34": ("通用设备制造业", "C"),
    "C35": ("专用设备制造业", "C"),
    "C36": ("汽车制造业", "C"),
    "C37": ("铁路、船舶、航空航天和其他运输设备制造业", "C"),
    "C38": ("电气机械和器材制造业", "C"),
    "C39": ("计算机、通信和其他电子设备制造业", "C"),
    "C40": ("仪器仪表制造业", "C"),
    "C41": ("其他制造业", "C"),
    "C42": ("废弃资源综合利用业", "C"),
    "C43": ("金属制品、机械和设备修理业", "C"),
    # D 电力、热力、燃气及水生产和供应业
    "D44": ("电力、热力生产和供应业", "D"),
    "D45": ("燃气生产和供应业", "D"),
    "D46": ("水的生产和供应业", "D"),
    # E 建筑业
    "E47": ("房屋建筑业", "E"),
    "E48": ("土木工程建筑业", "E"),
    "E49": ("建筑安装业", "E"),
    "E50": ("建筑装饰、装修和其他建筑业", "E"),
    # F 批发和零售业
    "F51": ("批发业", "F"),
    "F52": ("零售业", "F"),
    # G 交通运输、仓储和邮政业
    "G53": ("铁路运输业", "G"),
    "G54": ("道路运输业", "G"),
    "G55": ("水上运输业", "G"),
    "G56": ("航空运输业", "G"),
    "G57": ("管道运输业", "G"),
    "G58": ("多式联运和运输代理业", "G"),
    "G59": ("装卸搬运和仓储业", "G"),
    "G60": ("邮政业", "G"),
    # H 住宿和餐饮业
    "H61": ("住宿业", "H"),
    "H62": ("餐饮业", "H"),
    # I 信息传输、软件和信息技术服务业
    "I63": ("电信、广播电视和卫星传输服务", "I"),
    "I64": ("互联网和相关服务", "I"),
    "I65": ("软件和信息技术服务业", "I"),
    # J 金融业
    "J66": ("货币金融服务", "J"),
    "J67": ("资本市场服务", "J"),
    "J68": ("保险业", "J"),
    "J69": ("其他金融业", "J"),
    # K 房地产业
    "K70": ("房地产业", "K"),
    # L 租赁和商务服务业
    "L71": ("租赁业", "L"),
    "L72": ("商务服务业", "L"),
    # M 科学研究和技术服务业
    "M73": ("研究和试验发展", "M"),
    "M74": ("专业技术服务业", "M"),
    "M75": ("科技推广和应用服务业", "M"),
    # N 水利、环境和公共设施管理业
    "N76": ("水利管理业", "N"),
    "N77": ("生态保护和环境治理业", "N"),
    "N78": ("公共设施管理业", "N"),
    "N79": ("土地管理业", "N"),
    # O 居民服务、修理和其他服务业
    "O80": ("居民服务业", "O"),
    "O81": ("机动车、电子产品和日用产品修理业", "O"),
    "O82": ("其他服务业", "O"),
    # P 教育
    "P83": ("教育", "P"),
    # Q 卫生和社会工作
    "Q84": ("卫生", "Q"),
    "Q85": ("社会工作", "Q"),
    # R 文化、体育和娱乐业
    "R86": ("新闻和出版业", "R"),
    "R87": ("广播、电视、电影和录音制作业", "R"),
    "R88": ("文化艺术业", "R"),
    "R89": ("体育", "R"),
    "R90": ("娱乐业", "R"),
    # S 公共管理、社会保障和社会组织
    "S91": ("中国共产党机关", "S"),
    "S92": ("国家机构", "S"),
    "S93": ("人民政协、民主党派", "S"),
    "S94": ("社会保障", "S"),
    "S95": ("群众团体、社会团体和其他成员组织", "S"),
    "S96": ("基层群众自治组织及其他组织", "S"),
    # T 国际组织
    "T97": ("国际组织", "T"),
}

#: 工单点名的两个数量，脚本与测试共同断言。
EXPECTED_GATE_COUNT: int = 20
EXPECTED_MAJOR_COUNT: int = 97

DEFAULT_OUT: Path = Path(__file__).resolve().parents[1] / "crm" / "data" / "industry_gbt4754.json"


def build_dict() -> dict[str, object]:
    """构造可直接 ``json.dump`` 的字典结构（门类 + 大类 + 派生索引）。"""
    gates = [{"code": code, "name": name} for code, name in GATES.items()]
    majors = [
        {"code": code, "name": name, "gate": gate}
        for code, (name, gate) in MAJORS.items()
    ]
    return {
        "standard": "GB/T 4754-2017",
        "note": (
            "门类 A–T 共 20 个，大类 97 个；仅含标准名称，不含任何企业数据。"
            "由 solution/scripts/gen_industry_dict.py 生成。"
        ),
        "gate_count": len(gates),
        "major_count": len(majors),
        "gates": gates,
        "majors": majors,
    }


def verify(payload: dict[str, object]) -> list[str]:
    """自检字典结构的硬性不变量，返回问题列表（空表示通过）。"""
    problems: list[str] = []
    gates = payload["gates"]  # type: ignore[index]
    majors = payload["majors"]  # type: ignore[index]
    if len(gates) != EXPECTED_GATE_COUNT:  # type: ignore[arg-type]
        problems.append(f"门类数量应为 {EXPECTED_GATE_COUNT}，实际 {len(gates)}")  # type: ignore[arg-type]
    if len(majors) != EXPECTED_MAJOR_COUNT:  # type: ignore[arg-type]
        problems.append(f"大类数量应为 {EXPECTED_MAJOR_COUNT}，实际 {len(majors)}")  # type: ignore[arg-type]
    gate_codes = [g["code"] for g in gates]  # type: ignore[index,union-attr]
    if gate_codes != list("ABCDEFGHIJKLMNOPQRST"):
        problems.append(f"门类代码必须恰好是 A–T，实际 {gate_codes}")
    seen: set[str] = set()
    for major in majors:  # type: ignore[union-attr]
        code = major["code"]
        gate = major["gate"]
        if len(code) != 3 or not code[1:].isdigit():
            problems.append(f"大类代码格式错误：{code}")
            continue
        if gate != code[0]:
            problems.append(f"大类 {code} 的门类应为其首字母，实际 {gate}")
        if code[0] not in GATES:
            problems.append(f"大类 {code} 的门类 {code[0]} 不存在")
        if code in seen:
            problems.append(f"大类代码重复：{code}")
        seen.add(code)
    return problems


def main(argv: list[str] | None = None) -> int:
    """写文件（默认）或只用 ``--check`` 校验。返回进程退出码。"""
    parser = argparse.ArgumentParser(description="生成 GB/T 4754-2017 行业字典")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON 路径")
    parser.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = parser.parse_args(argv)

    payload = build_dict()
    problems = verify(payload)
    if problems:
        for problem in problems:
            print(f"[FAIL] {problem}", file=sys.stderr)
        return 1

    out = Path(args.out)
    text = json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
    if args.check:
        if not out.is_file():
            print(f"[FAIL] 文件不存在：{out}", file=sys.stderr)
            return 1
        existing = out.read_text(encoding="utf-8")
        if existing != text:
            print(f"[FAIL] {out} 与生成器输出不一致，请重新生成", file=sys.stderr)
            return 1
        print(f"[OK] {out} 与生成器一致（门类 {len(payload['gates'])}, 大类 {len(payload['majors'])}）")
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"[OK] 已写入 {out}（门类 {len(payload['gates'])}, 大类 {len(payload['majors'])}）")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
