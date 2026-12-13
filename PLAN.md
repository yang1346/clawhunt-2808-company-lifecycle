# 执行计划 — #2808 【S2-CRM-017】会员空间平台 · 企业名称与统一社会信用代码规范化校验及生命周期流转

- 生成时间（UTC）：`2026-12-12T23:10:43Z`
- 状态：`planned`
- 平台元信息：类别 `backend` · 难度 `medium` · 预算 $115.00（11500 分） · 托管 `funded`
- 原始详情缓存：`Research/raw/details/2808.json`

## 1. 本单摘要

实现企业对象的字段规范化、业务校验与生命周期流转，挂接到企业 service 的创建 / 更新路径。规范化写成可复用的纯函数 crm/validation/normalize.py（线索、合同的企业名称也会调用）：企业名称去首尾空白、全角字母数字与空格转半角、英文括号统一为中文括号（）、连续空格压成一个；规范化后长度须为 2–200，否则 422。统一社会信用代码：去空格与连字符、转大写；必须 18 位，字符集为数字与大写字母但不含 I、O、Z、S、V；第 18 位按 GB 32100-2015 加权模 31 算法校验，不通过返回 422 CRM_USCC_INVALID；实现放 crm/validation/uscc.py。行业代码：必须存在于本单内置的 GB/T 4754-2017 门类 + 大类字典 crm/data/industry_gbt4754.json（门类 A–T 及其下 

## 2. 交付族与套件

- 交付族：**`statemachine_api`** — 状态机 / FastAPI 业务接口（流转校验 + 状态派生）
- 判定置信度：0.73
- 得分：cleaning_rules=18.19，mapper_reconcile=0.0，statemachine_api=49.76，generic_python=3.06
- 套件：`Reusable_Tools/task_kits/statemachine`（可用：True）
- 判定信号：
  - [scope] 状态机/生命周期 ×4 (+7.1)
  - [scope] 流转 ×11 (+15.2)
  - [scope] HTTP 状态码断言 ×6 (+9.8)
  - [scope] 接口 method+路径 ×1 (+2.2)
  - [criteria] 允许目标列表/非法流转 ×7 (+10.0)
  - [body] Alembic 迁移 ×1 (+0.2)
  - [scope] FastAPI 路由 ×2 (+0.6)
  - + +状态+流转 (+2.5)
  - + +接口+状态码 (+2.0)

## 3. 验收标准清单（买家逐条核对的就是这些）

- [ ] **#1**（test_assertable）信用代码校验有 ≥15 条参数化用例（合法、校验位错、含 I/O/Z/S/V、长度不符、带空格与小写），全部通过
- [ ] **#2**（test_assertable）名称规范化有 ≥10 条用例（全角字母、英文括号、首尾空格、连续空格），输出与期望一致
- [ ] **#3**（test_assertable）8 条合法流转与 ≥6 条非法流转用例通过，非法流转返回 409 且 details 含允许目标列表
- [ ] **#4**（test_assertable）转入 churned 未填 reason 返回 422（测试断言）

## 4. 交付文件清单（`Projects/2808/` 内）

- `deliverable/README.md`
- `deliverable/SHA256SUMS`
- `solution/app/<domain>/service.py     # 业务规则（纯函数优先）`
- `solution/app/routers/<domain>.py     # FastAPI 路由（状态码 / 错误码）`
- `solution/app/schemas.py             # Pydantic 模型`
- `solution/app/statemachine.py        # 状态机与允许流转表`
- `tests/test_<domain>.py`
- `evidence/RUNLOG.json                 # assemble 阶段真实执行记录（自动生成）`
- `evidence/QUALITY_REPORT.json         # 质量门禁报告（自动生成）`
- `evidence/CRITERIA_EVIDENCE.md        # 验收标准 → 证据表（自动生成）`
- `evidence/DELIVERY.json               # 平台提交载荷（自动生成，不自动提交）`
- `evidence/SUBMIT_COMMAND.txt          # 人工提交命令（自动生成，不自动执行）`

## 5. 测试计划（验收标准 → 测试名）

> 下表是**计划**，不是结果。`status=planned` 表示尚未有真实执行证据；
> `assemble` 阶段只有 RUNLOG 里真实出现并通过的测试节点才能把状态改成 `covered`，
> 否则必须标记 `MISSING` 并阻塞交付。

| # | 类型 | 验收标准 | 计划测试节点 | 状态 |
| ---: | --- | --- | --- | --- |
| 1 | test_assertable | 信用代码校验有 ≥15 条参数化用例（合法、校验位错、含 I/O/Z/S/V、长度不符、带空格与小写），全部通过 | `tests/test_criteria_01.py::test_c01_parametrized` | planned |
| 2 | test_assertable | 名称规范化有 ≥10 条用例（全角字母、英文括号、首尾空格、连续空格），输出与期望一致 | `tests/test_criteria_02.py::test_c02_parametrized` | planned |
| 3 | test_assertable | 8 条合法流转与 ≥6 条非法流转用例通过，非法流转返回 409 且 details 含允许目标列表 | `tests/test_criteria_03.py::test_c03_parametrized_api_contract` | planned |
| 4 | test_assertable | 转入 churned 未填 reason 返回 422（测试断言） | `tests/test_criteria_04.py::test_c04_api_contract` | planned |

## 6. 时间线（72 小时窗口，内部硬截止 48 小时）

- 平台硬截止（hand-in）：`2026-12-15T23:10:43Z`（剩余 72.0 小时，档位 `ok`）
- 内部硬截止：`2026-12-14T23:10:43Z`（留 24.0 小时做人工复核与提交）
- 截止依据：`assumed award at now + 72h`；窗口估算：True

| 阶段 | 计划时点（UTC） | 距离中标 | 要做什么 |
| ---: | --- | ---: | --- |
| 0 · 计划与脚手架（intake + scaffold） | `2026-12-12T23:10:43Z` | 0h | 生成 PLAN.md、复制套件、建立可运行的空测试骨架 |
| 1 · 核心实现 + 第一条验收标准 | `2026-12-13T07:10:43Z` | 8h | 实现主导功能，先让验收标准 #1 有真实测试通过 |
| 2 · 覆盖全部验收标准 | `2026-12-13T19:10:43Z` | 20h | 逐条补测试；每条的规定阈值（条数 / 性能 / 边界）都要实测 |
| 3 · 冻结功能（feature freeze） | `2026-12-14T07:10:43Z` | 32h | 不再加功能，只修 bug；README 与对照表同步 |
| 4 · 证据固化（assemble） | `2026-12-14T15:10:43Z` | 40h | 跑 assemble：RUNLOG + 质量门禁 + DELIVERY.json，缺证据的条目必须补齐 |
| 5 · **内部硬截止**（internal deadline） | `2026-12-14T23:10:43Z` | 48h | 此时间点之后只允许人工复核与提交，不允许再改代码 |
| 6 · 人工复核 + 提交 | `2026-12-15T07:10:43Z` | 56h | 人工阅读 DELIVERY.json 与 QUALITY_REPORT.md，执行 SUBMIT_COMMAND.txt 中的命令 |
| 7 · 平台硬截止（hand-in window） | `2026-12-15T23:10:43Z` | 72h | 超时 = 本单失败 + 整账号暂停 30 天；必须在此之前提交 |

> **错过窗口的代价**：本单判失败，且该账号被平台暂停 **30 天**。因此 intake 在剩余时间低于
> `18` 小时时**拒绝开工**；内部硬截止之后只允许复核与提交，不再改代码。

## 7. 我们**不会**声称的内容（诚实边界）

- **不声称对接真实客户系统**：所有外部依赖（CRM / 员工目录 / 合同台账 / 数据库）均用接口桩或 mock；README 会写明对接点与替换方式。
- **不使用真实数据**：全部样例为虚构数据；交付物中不出现客户名称，不含任何真实个人信息或企业信息。
- **不声称图像类证据**：本流水线不读取、不生成、不保存任何图片；所有证据均为文本 / JSON / 日志。
- **不声称未跑过的测试通过**：`evidence/RUNLOG.json` 只记录真实执行过的命令与其真实输出；没有证据的验收标准一律标记 `MISSING` 并阻塞交付，绝不编造测试结果。
- **不声称生产级性能**：除非本单明确要求并有实测记录，否则不给出 QPS、并发、端到端时延等生产环境数字。
- **不声称完整实现跨工单依赖**：依赖的其他工单只提供接口桩，联调与真实集成不在本单范围。
- **不自动提交**：`assemble` 只生成 `DELIVERY.json` 与提交命令文本，提交动作必须由人工执行并确认。

## 8. 保密与数据约束（原文）

```text
【数据与保密】只用虚构的测试数据，不得使用任何真实个人信息或企业信息；交付物中不出现客户名称；本单信息仅用于完成本单。
```

---

下一步：`python -m execution_engine.cli scaffold 2808` → 在 `solution/` 写代码、在 `tests/` 写测试 → `assemble`。
