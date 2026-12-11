# #2808 【S2-CRM-017】会员空间平台 · 企业名称与统一社会信用代码规范化校验及生命周期流转

> ### 数据声明（请先读）
> **本交付中的全部企业名称、统一社会信用代码、行业数据与操作人标识均为虚构数据。**
> 企业名称由「示例 / 样例 / 虚构 / 沙盘」等封闭词表拼接；统一社会信用代码由本包内置的
> GB 32100-2015 算法**现算**生成 —— 校验位正确，但对应的是并不存在的登记记录；
> 行业代码取自公开国标 GB/T 4754-2017，不含任何企业数据。交付中不出现客户名称，
> 不含任何真实个人信息或企业信息。全部计算离线完成，不引入任何向境外发送数据的第三方 SDK。

---

## 1. 本次交付建了什么

| 工单【交付物】 | 本交付中的位置 |
| --- | --- |
| `crm/validation/normalize.py` | `solution/crm/validation/normalize.py` —— 名称规范化 4 条规则 + `match_key` |
| `crm/validation/uscc.py` | `solution/crm/validation/uscc.py` —— GB 32100-2015 校验（长度 / 字符集 / 校验位） |
| 行业字典 JSON | `solution/crm/data/industry_gbt4754.json` —— 门类 A–T（20）+ 大类（97） |
| 生命周期接口代码 | `solution/crm/lifecycle.py`（声明式流转表）<br>`solution/crm/service.py`（事务边界与错误码）<br>`solution/crm/routers/companies.py`（`POST /api/crm/companies/{id}/lifecycle`） |
| 参数化单元测试 | 项目根目录 `tests/` —— 121 个用例，逐条对应 4 条验收标准并额外覆盖行业字典与租户隔离 |
| README（规则表与流转图） | 本文件 |

**创建 / 更新路径接线**：`POST /api/crm/companies` 与 `PATCH /api/crm/companies/{id}`
都会先走同一套规范化 + 校验再落库，线索与合同可直接 import
`normalize_company_name` 复用同一口径。

最小可用示例（纯函数，无数据库）：

```python
from crm.validation.normalize import normalize_company_name
from crm.validation.uscc import validate_uscc, make_uscc

normalize_company_name("  ＡＢＣ科技(上海)有限公司  ").name
# → 'ABC科技（上海）有限公司'
make_uscc("9", "1", "310115", "MA1K2X3Y")
# → '91310115MA1K2X3Y3D'（算法合法，登记记录不存在）
validate_uscc("91310115MA1K2X3Y3D").valid
# → True
```

---

## 2. 生命周期流转表（8 条合法边）

状态词表：`prospect` 潜客 → `signing` 签约中 → `active` 在驻 / `at_risk` 流失预警 / `churned` 已流失。

| # | 从 | 到 | reason | 说明 |
| ---: | --- | --- | --- | --- |
| 1 | `prospect` 潜客 | `signing` 签约中 | 可选 | 进入签约流程 |
| 2 | `signing` 签约中 | `prospect` 潜客 | 可选 | 签约失败 / 暂时搁置，退回潜客池 |
| 3 | `signing` 签约中 | `active` 在驻 | 可选 | 合同生效、正式入驻 |
| 4 | `active` 在驻 | `at_risk` 流失预警 | **必填 2–200 字** | 经营或续约出现风险 |
| 5 | `at_risk` 流失预警 | `active` 在驻 | 可选 | 风险解除 |
| 6 | `active` 在驻 | `churned` 已流失 | **必填 2–200 字** | 会员流失 / 退租 |
| 7 | `at_risk` 流失预警 | `churned` 已流失 | **必填 2–200 字** | 预警未能挽回 |
| 8 | `churned` 已流失 | `signing` 签约中 | 可选 | 老会员回流，重新签约 |

```text
                 ┌──────────────┐  3   ┌──────────┐
                 │1  signing   │─────▶│  active  │──┐
  ┌──────────┐   │   签约中      │      │  在驻     │  │4 必填 reason
  │ prospect │──▶│              │◀──-──┘          │  ▼
  │  潜客     │◀──│  2 退回      │                 │ ┌──────────┐
  └──────────┘   └──────────────┘                 └▶│ at_risk  │
        ▲              ▲  8 回流                     │ 流失预警  │
        │              │                             └────┬─────┘
        │         ┌────┴──────┐    6 必填 reason           │ 5 恢复 / 7 必填 reason
        │         │  churned  │◀───────────────────────────┘
        │         │  已流失    │◀───────────── active ──────
```

**关键点**

- **流转表是数据，不是 if 分支**：8 条边声明在 `solution/crm/lifecycle.py::LEGAL_TRANSITIONS`，
  非法流转的判定完全由"表里没有这一行"决定；调整流转只改这张表。
- **409 的 `details.allowed` 由表实时导出**，与 README 表格、前端菜单同源。
  `active` 的允许目标是 `["at_risk","churned"]`，`prospect` 是 `["signing"]`，等等。
- **每条被接受的流转写且只写一条审计事件**（`from_status` / `to_status` / `action` /
  `actor_id`），并与状态更新在同一事务提交；`lifecycle_changed_at` 同步刷新。
- **乐观锁**：落库条件是 `UPDATE ... WHERE status = 当前读到状态`，并发冲突回 409，不会写出
  断裂的事件链。

### 2.1 接口契约

`POST /api/crm/companies/{id}/lifecycle`

```json
// 请求
{"to_status": "churned", "reason": "合同到期未续约"}
```

| 情形 | HTTP | `error.code` | 响应要点 |
| --- | ---: | --- | --- |
| 成功 | 200 | — | `from_status` / `to_status` / `lifecycle_changed_at` / `event_seq` |
| 非法流转 | **409** | `CRM_LIFECYCLE_INVALID_TRANSITION` | `error.details.allowed` 列出当前状态允许的目标 |
| 转入 at_risk / churned 缺 reason | **422** | `CRM_LIFECYCLE_REASON_REQUIRED` | `error.details.errors` |
| 企业不存在 / 跨租户 | 404 | `RESOURCE_NOT_FOUND` | 故意不区分，避免泄露 id 存在性 |
| 缺少身份头 | 401 | `IAM_UNAUTHENTICATED` | S2-IAM 接口桩 |

409 实际响应（`active` 想吃 `signing`）：

```json
{"error": {"code": "CRM_LIFECYCLE_INVALID_TRANSITION",
           "message": "当前状态 'active' 不允许执行动作 'active__to__signing'；可用动作：['active__to__at_risk', 'active__to__churned']",
           "details": {"current_status": "active", "to_status": "signing",
                       "allowed": ["at_risk", "churned"],
                       "allowed_targets": ["at_risk", "churned"],
                       "allowed_actions": ["active__to__at_risk", "active__to__churned"]}}}
```

---

## 3. 统一社会信用代码校验规则（GB 32100-2015）

**前置处理**：去全部空白与连字符（另含下划线 / 点号 / 间隔号）、全角转半角、转大写。

**校验顺序**（任一失败即 422 `CRM_USCC_INVALID`）：

| # | 规则 | 细分码（在 `details` 里） |
| ---: | --- | --- |
| 1 | 不能为空 | `USCC_EMPTY` |
| 2 | 必须 18 位 | `USCC_LENGTH` |
| 3 | 字符集为数字与大写字母，**不含 I、O、Z、S、V** | `USCC_CHARSET` |
| 4 | 第 18 位等于加权模 31 计算值 | `USCC_CHECKSUM` |

**校验位算法**

```text
字符集（31 位，按序编号 0–30）：
  0 1 2 3 4 5 6 7 8 9 A B C D E F G H J K L M N P Q R T U W X Y

权重（前 17 位）：
  1 3 9 27 19 26 16 17 20 29 25 13 8 24 10 30 28

total = Σ index(ch_i) × weight_i          (i = 1..17)
c = 31 − (total mod 31)
校验位 = '0'（当 c == 31，即 total 能被 31 整除）  否则 字符集[c]
```

自查方式：本包 `make_uscc()` 按此算法现算，`tests/test_criteria_01.py` 里的
`test_c01_check_digit_formula_matches_independent_recompute` 用**字面量权重表**再算一遍互证
（不是两边共用一个可能写错的常量）。**校验位错误不自动纠错**：`O`→`0` / `I`→`1` 的建议值
只出现在 `fix_candidate` 里，需人工确认。

---

## 4. 名称规范化规则表

`normalize_company_name()` 是纯函数，不抛异常；`applied_rules` 记录本条数据**实际命中**的规则。

| # | 规则 | 说明 | 输入 → 输出 |
| ---: | --- | --- | --- |
| 1 | 去首尾空白 | 含全角空格 `\u3000`、制表、换行、零宽字符 | `"  示例科技  "` → `"示例科技"` |
| 2 | 全角字母数字与空格转半角 | Unicode FULLWIDTH 映射 | `"ＡＢＣ１２３"` → `"ABC123"`；`"示例\u3000科技"` → `"示例 科技"` |
| 3 | 英文括号统一为中文括号（） | 另把 `[]`、`【】`、`〔〕` 一并收敛 | `"示例(上海)"` → `"示例（上海）"` |
| 4 | 连续空格压成一个 | 空白 run → 单空格 | `"示例    科技"` → `"示例 科技"` |

**长度**：规范化后须为 **2–200**（按 Unicode 码点计），否则 422 `CRM_COMPANY_NAME_INVALID`。

**`match_key`（检索 / 查重用，不覆盖 `name`）**：在规范化名称之上再去掉括号内地名、
行政区划前缀、组织形式后缀、全部空白与标点、英文组织结构后缀，并做繁简折叠。
因此 `示例科技（上海）有限公司` 与 `上海示例科技有限公司` 得到同一个键 `示例科技`；
但 `示例科技有限公司上海分公司` 保留分支部分，**不会**与总公司合并。

---

## 5. 如何运行

需要 Python 3.11+。本节命令都在**交付树根目录**（本文件所在目录）执行。
`$PY` 是 Python 解释器路径，按您的环境替换即可（Windows 可直接用 `python`）。

1. **安装依赖**（本机实测版本：fastapi 0.167.0 / SQLAlchemy 2.1.10 / pydantic 2.14.4 /
   httpx 0.29.0 / pytest 9.2.0）：

```bash
$PY -m pip install -r requirements.txt
```

2. **跑测试**（121 个用例；`pytest.ini` 已把 `testpaths` 限定为 `tests`）：

```bash
$PY -m pytest -q
```

3. **起 API 服务**（默认内存 SQLite，重启即清空）：

```bash
CRM_DATABASE_URL=sqlite:///./crm_demo.db $PY -m uvicorn crm.app:app --app-dir solution --port 8000
```

> Windows PowerShell 写法：`$env:CRM_DATABASE_URL="sqlite:///./crm_demo.db"; $PY -m uvicorn ...`
> `--app-dir solution` 让 `import fsm` / `import crm` 找得到（也可以先 `cd solution`）。

4. **手工走一遍流转**（另开一个终端；身份头来自 S2-IAM 接口桩）。

   > **关于中文请求体**：下面的写法把请求体写进文件再用 `curl --data-binary @文件` 发送。
   > 直接写在命令行 `-d '{"name":"示例科技…"}'` 里，在 Windows 的 Git Bash / cmd 下会被终端
   > 代码页改写，服务端收到非法 JSON 而回 `400 BAD_REQUEST` —— 这是终端编码问题，不是接口问题。
   > 纯英文请求体直接 `-d` 没有问题。

   先写请求体（这一步用 Python 写文件，保证是 UTF-8）：

```bash
$PY -c "import json,pathlib; pathlib.Path('body.json').write_bytes(json.dumps({'name':'示例科技（上海）有限公司','uscc':'91310115MA1K2X3Y3D','industry_code':'I65'}, ensure_ascii=False).encode('utf-8'))"
curl -s -X POST http://127.0.0.1:8000/api/crm/companies \
  -H "Content-Type: application/json" \
  -H "X-Actor-Id: demo-actor" -H "X-Org-Id: demo-org" -H "X-Roles: crm_admin" \
  --data-binary @body.json
```

把返回的 `id` 填进下面的 `{id}`（请求体是纯 ASCII，可以直接 `-d`）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/crm/companies/{id}/lifecycle \
  -H "Content-Type: application/json" \
  -H "X-Actor-Id: demo-actor" -H "X-Org-Id: demo-org" -H "X-Roles: crm_admin" \
  -d '{"to_status":"signing"}'
```

判定成功（本节 4 条均已在真实 uvicorn 服务上实测）：

- 创建返回 `201`，且响应里 `name` 是 `示例科技（上海）有限公司`、`name_match_key` 是 `示例科技`；
- `{"to_status":"signing"}` 返回 `200`，再 `{"to_status":"active"}` 返回 `200`；
- 此时 `{"to_status":"churned"}`（不带 reason）返回 `422 CRM_LIFECYCLE_REASON_REQUIRED`；
- 此时 `{"to_status":"signing"}` 返回 `409 CRM_LIFECYCLE_INVALID_TRANSITION`，
  且 `error.details.allowed == ["at_risk","churned"]`。

5. **两条只读检查端点**：`GET /api/crm/lifecycle/table`（流转表 + 允许目标映射）、
   `GET /api/crm/industry/dict`（行业字典摘要）；交互文档在 `/docs`。

---

## 6. 如何跑测试

在交付树根目录直接执行：

```bash
$PY -m pytest -q
```

只跑某一条验收标准对应的文件（四个文件分别对应下面第 6 节表格里的 #1–#4）：

```bash
$PY -m pytest -q tests/test_criteria_01.py
$PY -m pytest -q tests/test_criteria_02.py
$PY -m pytest -q tests/test_criteria_03.py
$PY -m pytest -q tests/test_criteria_04.py
```

逐条验收标准对应的测试节点：

| # | 验收标准 | 测试节点 |
| ---: | --- | --- |
| 1 | 信用代码校验有 ≥15 条参数化用例（合法、校验位错、含 I/O/Z/S/V、长度不符、带空格与小写），全部通过 | `tests/test_criteria_01.py::test_c01_parametrized`（27 条参数化）+ `::test_c01_at_least_15_cases` + `::test_c01_check_digit_formula_matches_independent_recompute` |
| 2 | 名称规范化有 ≥10 条用例（全角字母、英文括号、首尾空格、连续空格），输出与期望一致 | `tests/test_criteria_02.py::test_c02_parametrized`（19 条参数化）+ `::test_c02_at_least_10_cases` |
| 3 | 8 条合法流转与 ≥6 条非法流转用例通过，非法流转返回 409 且 details 含允许目标列表 | `tests/test_criteria_03.py::test_c03_parametrized_api_contract`（+ `_legal` / `_illegal` 分支参数化） |
| 4 | 转入 churned 未填 reason 返回 422（测试断言） | `tests/test_criteria_04.py::test_c04_api_contract` |

测试数据全部由 `tests/helpers.py` 的 `make_uscc` 现算，**不含任何真实企业或个人数据**。

---

## 7. 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CRM_DATABASE_URL` | 未设置（回落到内存 SQLite） | 本单专用数据库 URL；生产用 `postgresql+psycopg://user:pass@host:5432/db` |
| `STATEMACHINE_DATABASE_URL` | 未设置 | 套件示例资源用（与本单无关） |
| `DATABASE_URL` | 未设置 | 通用回落 |
| `SQL_ECHO` | 未设置 | 设 `1` 打印 SQL，便于排查 |

仓库内**没有任何密钥**；密钥只从环境变量读取，连接串在日志里隐藏密码。
身份通过请求头 `X-Actor-Id` / `X-Org-Id` / `X-Roles` / `X-Site-Id` 传入 —— 这是
**S2-IAM 的接口桩**，生产需替换为平台 JWT 校验。

---

## 8. 已知限制（如实说明）

1. **接口桩依赖**：身份与数据范围来自 `app/deps.py` 的 IAM 接口桩（信任请求头）；数据库默认
   SQLite。本单**不声称**已对接真实客户系统或已在 PostgreSQL 16 上实测。
2. **行业字典范围**：内置 GB/T 4754-2017 门类 20 个 + 大类 97 个，**不含**三位小类/四位细分。
   若客户的行业字段使用小类代码，需要扩充 `scripts/gen_industry_dict.py` 的表。
3. **繁简折叠是最小表**：`match_key` 只内置了约 70 个高频繁体字对照，不是完整 OpenCC 表；
   生僻繁体字可能折叠不到，导致同一家企业出现两个 `match_key`。生产建议换离线 OpenCC。
4. **并发**：用乐观锁（`UPDATE ... WHERE status = 当前状态`）保证不写出断裂事件链，
   但未做多进程压力测试；生产建议再加 `SELECT ... FOR UPDATE`。
5. **数据库迁移**：`solution/alembic/` 里只有套件示例的迁移；本单 `crm_company` /
   `crm_company_lifecycle_event` 两张表目前靠 `Base.metadata.create_all()` 建表，
   上线前需按 `crm/models.py` 补一条 Alembic 迁移。
6. **不声称图像类证据**：全部证据为文本 / JSON / 日志，交付中不含任何图片。

---

## 9. 测试与证据

- 测试源码随交付提供在 `tests/`，已真实执行；每条验收标准对应的测试节点见第 6 节。
- 项目 `evidence/RUNLOG.json` 是真实执行记录；`evidence/CRITERIA_EVIDENCE.md` 是逐条证据表；
  `evidence/QUALITY_REPORT.md` 是质量门禁报告。
- 交付树自校验：`SHA256SUMS` 列出交付树内每个文件的 SHA-256。

## 测试与证据

- 测试源码随交付提供在 `tests/`（同一份也留在项目源目录 `Projects/2808/tests/`），已真实执行；每条验收标准对应的测试节点见第 4 节与 `PLAN.md` 第 5 节。
- 真实执行记录：项目 `evidence/RUNLOG.json`；逐条证据表：`evidence/CRITERIA_EVIDENCE.md`；质量门禁：`evidence/QUALITY_REPORT.md`。
- 交付树自校验：`SHA256SUMS` 列出交付树内每个文件的 SHA-256（`evidence/MANIFEST.md` 同源）。
