# 交付说明 · 套件内核与本单的关系

本文件说明 `solution/` 里**哪些是套件内核、哪些是本单实现**，以及对接点在哪。
面向买家的完整说明见 `../README.md`。

## 1. 文件归属

| 归属 | 路径 | 说明 |
| --- | --- | --- |
| 套件内核（原样） | `fsm.py`、`audit.py`、`money.py`、`app/db.py`、`app/deps.py`、`app/errors.py`、`app/routers/resources.py` | 声明式状态机 / 审计 / 错误信封 / IAM 桩 / 会话边界 |
| 套件示例（原样，与本单无关） | `app/main.py`、`app/models.py`、`app/resources.py`、`app/schemas.py`、`app/services.py`、`app/types.py`、`machines.py`、`fixtures/`、`scripts/export_fixtures.py`、`scripts/gen_readme.py`、`alembic/` | 2825/3148/2563/3057 的示例资源，保留以便对照内核行为 |
| 套件摘录（裁剪） | `crm/validation/normalize_kit.py` | 见 `KIT_PROVENANCE.md` 第 2 节 |
| **本单实现** | `crm/validation/normalize.py`、`crm/validation/uscc.py`、`crm/validation/industry.py`、`crm/data/industry_gbt4754.json`、`crm/lifecycle.py`、`crm/models.py`、`crm/service.py`、`crm/routers/companies.py`、`crm/app.py`、`scripts/gen_industry_dict.py` | 工单【交付物】逐项对应 |

## 2. 对接点（集成时替换这里）

| 对接点 | 位置 | 现状 | 替换方式 |
| --- | --- | --- | --- |
| 身份与数据范围（S2-IAM） | `app/deps.py::get_principal` | **接口桩**：信任 `X-Actor-Id` / `X-Org-Id` / `X-Roles` / `X-Site-Id` 头 | 换成解析平台 JWT 的依赖，保持 `Principal(actor_id, org_id, roles, site_id)` 形状 |
| 数据库 | `crm/app.py::create_crm_app` | 默认 SQLite（测试/演示）；生产目标 PostgreSQL 16 | 设 `CRM_DATABASE_URL=postgresql+psycopg://...`，用 Alembic 迁移建表（`alembic/` 目前只有套件示例的迁移，本单两张表的迁移需按 `crm/models.py` 补一条） |
| 线索 / 合同的企业名称 | `crm/validation/normalize.py::normalize_company_name` | 已可被任意模块调用 | 线索、合同的 service 直接 import 调用，口径天然一致 |
| 行业字典 | `crm/data/industry_gbt4754.json` | 内置 GB/T 4754-2017 门类 20 + 大类 97 | 改标准版本时改 `scripts/gen_industry_dict.py` 的表并重跑生成器 |

## 3. 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CRM_DATABASE_URL` | 未设置 | 本单专用库；优先于下面两个 |
| `STATEMACHINE_DATABASE_URL` | 未设置 | 套件专用库（示例资源用） |
| `DATABASE_URL` | 未设置 | 通用库 |
| `SQL_ECHO` | 未设置 | 设 `1` 打印 SQL |

仓库内**没有任何密钥**；密钥只从环境变量读取，连接串在日志里会隐藏密码。

## 4. 已知限制（不声称的内容）

* **不声称对接真实客户系统**：身份、数据库均为桩/本地 SQLite，联调不在本单范围。
* **不声称 PostgreSQL 上跑过**：本次全部测试在 SQLite 上执行；SQL 层面的时区处理已按
  `app/models.py` 的既有约定（naive→UTC 重新贴时区），但没有在真实 PG16 上实测。
* **不声称在生产规模下压测过**：`change_lifecycle` 用 `UPDATE ... WHERE status = :current`
  做乐观锁（并发冲突回 409），但并发表现只在单机 SQLite 上验证过串行正确性，没有做过
  多进程压力测试。生产上建议再加 `SELECT ... FOR UPDATE` 行锁。
* **不声称完整实现跨工单依赖**：仓/合同等只提供复用函数，没有对应的业务接口。
* **不声称图像类证据**：全部证据为文本 / JSON / 日志。
