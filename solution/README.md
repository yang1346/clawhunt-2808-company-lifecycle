# CRM 企业规范化与生命周期（工单 S2-CRM-017）· 源码说明

本目录是**源码与技术说明**。买家从这里看实现、跑测试；面向交付的完整说明在
`../README.md`（规则表、流转表、运行方式与已知限制）。

```
solution/
├── crm/
│   ├── validation/
│   │   ├── normalize.py      # 名称规范化（4 条规则）+ match_key           ← 交付物
│   │   ├── normalize_kit.py  # 从 cleaning_rules 套件摘录的底层原语（文本/名称/USCC）
│   │   ├── uscc.py           # GB 32100-2015 校验（长/字符集/校验位）       ← 交付物
│   │   └── industry.py       # GB/T 4754-2017 行业代码校验
│   ├── data/industry_gbt4754.json   # 门类 A–T(20) + 大类 97             ← 交付物
│   ├── lifecycle.py          # 声明式流转表（8 条合法边）                  ← 交付物
│   ├── service.py            # 创建/更新/流转的事务边界与错误码
│   ├── models.py             # crm_company / crm_company_lifecycle_event
│   ├── routers/companies.py  # HTTP 路由（409/422 契约）
│   └── app.py                # FastAPI 应用工厂
├── app/                      # 套件内核：db / deps(IAM 桩) / errors(错误信封) / routers
├── fsm.py audit.py money.py  # 套件内核：声明式状态机 / 审计 / 整数分
├── machines.py fixtures/ scripts/ alembic/  # 套件自带示例（与本单无关，保留以备对照）
├── scripts/gen_industry_dict.py     # 行业字典生成器（--check 可做门禁）
└── KIT_PROVENANCE.md         # 套件来源与摘录说明
```

## 1. 本单的核心实现

### 1.1 名称规范化 `crm/validation/normalize.py`

四条规则按固定顺序实现，`CompanyNameResult.applied_rules` 记录本条数据**实际命中**的规则：

| # | 规则 | 实现 | 例 |
| ---: | --- | --- | --- |
| 1 | 去首尾空白 | `str.strip`（全角空格/制表/换行一并处理） | `"  示例科技  "` → `"示例科技"` |
| 2 | 全角字母数字与空格转半角 | Unicode FULLWIDTH 映射 | `"ＡＢＣ１２３"` → `"ABC123"` |
| 3 | 英文括号统一为中文括号（） | 映射表（含 `[]`/`【】`/`〔〕`） | `"示例(上海)"` → `"示例（上海）"` |
| 4 | 连续空格压成一个 | 空白 run → 单空格 | `"示例    科技"` → `"示例 科技"` |

规范化后长度须 2–200，否则 `CRM_COMPANY_NAME_INVALID`（HTTP 422）。

### 1.2 信用代码 `crm/validation/uscc.py`

前置：去空白/连字符/下划线/点号、全角转半角、转大写。然后依次：空 → `USCC_EMPTY`；
长度 ≠ 18 → `USCC_LENGTH`；含 `I/O/S/V/Z` → `USCC_CHARSET`；第 18 位 ≠ 计算值 → `USCC_CHECKSUM`。
四者统一对外为 422 `CRM_USCC_INVALID`，细分码在 `details` 里。

GB 32100-2015 校验位：字符集 31 位 `0-9A-HJ-NPQRTUWXY`（无 I/O/S/V/Z），
权重 `1 3 9 27 19 26 16 17 20 29 25 13 8 24 10 30 28`，
`c = 31 - (Σ index×weight) mod 31`，`c==31 → '0'`。

### 1.3 生命周期 `crm/lifecycle.py`

8 条合法边是 `LEGAL_TRANSITIONS` 里的 8 行**数据**；非法流转由"表里没有这一行"决定，
代码中没有任何 `if from == ... and to == ...` 分支。每条边带 `reason_policy`。
`allowed_targets(state)` 由表导出，同时用于 409 的 `details.allowed`、README 表格与前端菜单。

## 2. 运行

```bash
# 依赖（本机实测版本）
E:/ClawHunt_Workspace/Environments/venv-clawhunt/Scripts/python.exe -m pip install fastapi uvicorn "sqlalchemy>=2" "pydantic>=2" httpx pytest

# 起服务（默认内存 SQLite）
uvicorn crm.app:app --port 8000
# 带示例库
CRM_DATABASE_URL=sqlite:///./crm_demo.db uvicorn crm.app:app --port 8000
```

交互文档 `/docs`；流转表 `/api/crm/lifecycle/table`；行业字典 `/api/crm/industry/dict`。

## 3. 测试

项目根目录（`Projects/2808/`）或交付树根目录都能跑：

```bash
python -m pytest -q            # 全部（根目录 pytest.ini testpaths=tests）
python -m pytest -q tests/test_criteria_01.py   # USCC ≥15 条参数化
python -m pytest -q tests/test_criteria_02.py   # 名称 ≥10 条
python -m pytest -q tests/test_criteria_03.py   # 8 合法 + ≥6 非法
python -m pytest -q tests/test_criteria_04.py   # churned 缺 reason → 422
```

`tests/helpers.py` 里的虚构数据全部由 `make_uscc` 现算，**不含任何真实企业或个人数据**。

## 4. 与套件的关系

`fsm.py`（声明式 `Transition` 表 + 类型化结果）、`app/errors.py`（统一错误信封）、
`app/deps.py`（IAM 接口桩）、`app/db.py`（引擎/会话）均**原样**来自
`Reusable_Tools/task_kits/statemachine`；本单只在上层加了 `crm/` 业务包。
套件自带的示例资源（2825/3148/2563/3057）保留在 `app/`+`machines.py`，与本单互不影响。
详见 `KIT_PROVENANCE.md`。
