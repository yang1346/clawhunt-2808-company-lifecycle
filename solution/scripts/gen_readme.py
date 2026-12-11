"""Generate the Chinese README from the live machine catalogue.

The README's state diagram and transition tables are **generated**, not hand-written, so
they cannot drift from ``machines.py``.  Run::

    python scripts/gen_readme.py           # rewrite README.md
    python scripts/gen_readme.py --check   # exit 1 if README.md is stale (CI gate)

The prose sections live in this module as literal text; only the diagrams/tables are
derived.  Regenerating produces a byte-identical file for an unchanged catalogue, which is
what makes ``--check`` usable.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fsm import Machine, Transition  # noqa: E402
from machines import MACHINES  # noqa: E402

README = ROOT / "README.md"

#: Which ticket each machine serves, rendered in the per-machine heading.
TICKET_OF = {
    "sop_improvement_proposal": "工单 3148（S6-SOPR-013）改进提案评审流转",
    "podcast_episode": "工单 2563（S6-POD-004）节目发布状态机",
    "payment_plan_invoice": "工单 2825（S2-CRM-024）开票状态流转",
    "payment_plan_status": "工单 2825（S2-CRM-024）回款状态派生与核销",
    "sop_sla_snapshot": "工单 3057（S6-SOPR-003）SLA 快照刷新生命周期",
}


def mermaid_state(machine: Machine) -> str:
    """Render a machine as a Mermaid ``stateDiagram-v2`` block."""
    lines = ["```mermaid", "stateDiagram-v2", f"    [*] --> {machine.initial_state}"]
    for tr in machine.transitions:
        label = tr.action
        if tr.internal_only:
            label += "（内部）"
        if tr.target_states:
            for target in sorted(tr.target_states):
                lines.append(f"    {tr.state} --> {target}: {label}")
        else:
            lines.append(f"    {tr.state} --> {tr.to_state}: {label}")
    for state in sorted(machine.terminal_states):
        lines.append(f"    {state} --> [*]")
    lines.append("```")
    return "\n".join(lines)


def ascii_state(machine: Machine) -> str:
    """Render a plain-ASCII adjacency listing (no images, terminal friendly)."""
    label = {k: v for k, v in machine.states.items()}
    lines = [f"[{machine.initial_state}] {label[machine.initial_state]}（初始）"]
    for tr in machine.transitions:
        roles = "/".join(sorted(tr.required_roles)) or "任意登录角色"
        flags = []
        if tr.internal_only:
            flags.append("内部专用")
        if tr.guards:
            flags.append("闸门：" + ",".join(getattr(g, "__name__", "?") for g in tr.guards))
        if tr.target_states:
            dests = "/".join(sorted(tr.target_states))
            flag = f"  [{'; '.join(flags)}]" if flags else ""
            lines.append(
                f"  {tr.state:16s} --{tr.action}（派生）--> {{{dests}}}{flag}  角色={roles}"
            )
            continue
        tail = f"  [{'; '.join(flags)}]" if flags else ""
        lines.append(
            f"  {tr.state:16s} --{tr.action:26s} --> {tr.to_state:16s}"
            f"{tail}  角色={roles}"
        )
    lines.append("  终态：" + ("、".join(sorted(machine.terminal_states)) or "无"))
    return "\n".join(lines)


def transition_table(machine: Machine) -> str:
    """Render the transition table (Markdown) used as the reference documentation."""
    header = (
        "| 起始状态 | 动作 | 目标状态 | 所需角色 | 守卫 | 内部专用 | 说明 |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
    )
    rows: list[str] = []
    for tr in machine.transitions:
        dest = tr.to_state
        if tr.target_states:
            dest = "{" + " / ".join(sorted(tr.target_states)) + "}（派生）"
        roles = "、".join(sorted(tr.required_roles)) or "任意登录角色"
        guards = "、".join(getattr(g, "__name__", "?") for g in tr.guards) or "—"
        internal = "是" if tr.internal_only else "否"
        rows.append(
            f"| `{tr.state}` | `{tr.action}` | `{dest}` | {roles} | {guards} | {internal} "
            f"| {tr.description} |"
        )
    return header + "\n".join(rows)


def editable_table(machine: Machine) -> str:
    """Render which fields are patchable in each state."""
    lines = ["| 状态 | 可 PATCH 的字段 |", "| --- | --- |"]
    for state, label in machine.states.items():
        fields = sorted(machine.editable_fields(state))
        lines.append(f"| `{state}`（{label}） | {'、'.join(fields) if fields else "不可修改"} |")
    return "\n".join(lines)


def _machine_section(machine: Machine) -> str:
    """One complete section per machine."""
    parts = [
        f"### `{machine.name}` — {TICKET_OF.get(machine.name, "")}",
        "",
        f"初始状态 `{machine.initial_state}`；共 {len(machine.states)} 个状态、"
        f"{len(machine.transitions)} 条合法流转；"
        f"终态 {('、'.join('`'+s+'`' for s in sorted(machine.terminal_states))) or '无'}。",
        "",
        "**Mermaid 状态图**",
        "",
        mermaid_state(machine),
        "",
        "**ASCII 状态图**（无图片，可在终端直接阅读）",
        "",
        "```text",
        ascii_state(machine),
        "```",
        "",
        "**流转表**",
        "",
        transition_table(machine),
        "",
        "**可编辑字段**",
        "",
        editable_table(machine),
        "",
    ]
    return "\n".join(parts)


HEADER = """# 中文 FastAPI 工单交付套件 · 状态机 / 审计链 / 幂等 / 权限闸门

面向 **工单 2825 / 3148 / 2563 / 3057** 的可复用交付套件：一套声明式状态机内核
（`fsm.py`）、审计事件与审计链校验（`audit.py`）、整数分金额工具（`money.py`），
外加一个真正可运行的 FastAPI 应用（`app/`）、Alembic 迁移（`alembic/`）和 328 条
pytest 用例（`tests/`）。

> **一句话卖点**：状态机是一张**声明表**，不是一串 `if/elif`。校验、HTTP 状态码、
> 审计事件、可编辑字段白名单、README 里的状态图与流转表，全部由同一张表驱动。

---

## 1. 交付范围速览

| 能力 | 位置 | 验收对应 |
| --- | --- | --- |
| 声明式状态机、类型化结果 | `fsm.py` | 3148-1、2563-1/2 |
| 审计事件 + `verify_chain()` | `audit.py` | 3148-3 |
| 整数分金额工具、禁止浮点 | `money.py` | 2825-2/4 |
| 真实 FastAPI 应用（CRUD + 流转 + 幂等） | `app/` | 3148、2563、2825 |
| Alembic 迁移与 `upgrade head` / `downgrade -1` | `alembic/` | 3148-4 |
| 共享状态机定义（JSON） | `fixtures/` | 全部 |
| 328 条 pytest 用例 | `tests/` | 全部 |

HTTP 状态码约定（四个工单一致的硬要求）：

| 情形 | HTTP | `error.code` |
| --- | --- | --- |
| 流转成功 | `200` | — |
| 幂等键重放（同请求） | `200` + `replayed: true` | — |
| 非法流转 | **`409`** | `FSM_ILLEGAL_TRANSITION` |
| 越权（角色不足 / 内部专用动作被外部调用） | **`403`** | `FSM_FORBIDDEN` |
| JSON Schema / 语义校验失败 | **`422`** | `SCHEMA_VALIDATION_ERROR` / `FSM_INVALID_PAYLOAD` |
| 业务前置条件不满足（如发布闸门） | `422`（或 `409`） | `POD_PUBLISH_GATE_FAILED` 等 |
| 资源不存在 / 跨租户访问 | `404` | `RESOURCE_NOT_FOUND` |
| 缺少身份头 | `401` | `IAM_UNAUTHENTICATED` |

所有错误统一为同一信封：

```json
{"error": {"code": "FSM_ILLEGAL_TRANSITION",
           "message": "当前状态 'draft' 不允许执行动作 'publish'；可用动作：['submit']",
           "details": {"current_status": "draft", "allowed_actions": ["submit"]}}}
```

---

## 2. 目录结构

```text
statemachine/
├── fsm.py                 # 声明式状态机内核（无框架依赖）
├── audit.py               # 审计事件写入 + verify_chain()
├── money.py               # 整数分运算、Decimal 解析、浮点断言
├── machines.py            # 五个状态机的声明表（3148/2563/2825×2/3057）
├── app/
│   ├── main.py            # create_app()：装配路由、错误信封、会话工厂
│   ├── db.py              # 引擎/会话；SQLite 与 PostgreSQL 差异处理
│   ├── types.py           # UUIDType / JSONBDoc（UUID、JSONB 的跨库类型）
│   ├── models.py          # SQLAlchemy 2 模型 + 审计表
│   ├── schemas.py         # pydantic v2 请求/响应模型（金额为 strict int）
│   ├── deps.py            # S2-IAM 接口桩：身份头 → Principal/角色
│   ├── errors.py          # 统一错误信封 + 422 包装
│   ├── resources.py       # 资源注册表（表 ↔ 状态机 ↔ 审计表）
│   ├── services.py        # 事务边界：加锁、判定、落库、写审计、幂等
│   └── routers/resources.py  # 通用路由（CRUD + transitions + events）
├── alembic/               # 迁移脚本（1 条）与 env.py
├── fixtures/              # 5 个 JSON 状态机定义（由代码生成）
├── scripts/
│   ├── export_fixtures.py # 由 machines.py 生成 fixtures/*.json（--check 可做 CI 门禁）
│   └── gen_readme.py      # 由 machines.py 生成本 README 的状态图与流转表
├── tests/                 # pytest 用例
├── pytest.ini
└── README.md
```

---

## 3. 快速开始

### 3.1 环境

- Python 3.11+（本套件在 **Python 3.13.15** 上实测）
- 依赖：`fastapi`、`uvicorn`、`sqlalchemy>=2`、`alembic`、`httpx`、`pytest`、`pydantic>=2`

```bash
# 本机已存在的虚拟环境（本套件实测使用）
E:/ClawHunt_Workspace/Environments/venv-clawhunt/Scripts/python.exe -m pip install fastapi uvicorn "sqlalchemy>=2" alembic httpx pytest pydantic
```

实测版本：fastapi 0.167.0 / SQLAlchemy 2.1.10 / alembic 1.20.1 / pydantic 2.14.4 /
httpx 0.29.0 / pytest 9.2.0。

### 3.2 环境变量（密钥只从环境读取）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `STATEMACHINE_DATABASE_URL` | 未设置 | 本套件专用数据库 URL，优先于下面两项 |
| `DATABASE_URL` | 未设置 | 生产库，例：`postgresql+psycopg://user:pass@host:5432/db` |
| `CRM_PAYMENT_GRACE_DAYS` | `7` | 2825 回款宽限天数（非法值自动回退为 7） |
| `SQL_ECHO` | 未设置 | 设为 `1` 打印 SQL 便于排查 |

> 仓库里**没有**任何密钥。`alembic.ini` 中的 `sqlalchemy.url` 只是占位符，
> `alembic/env.py` 会在运行时用环境变量覆盖它。

### 3.3 迁移数据库

```bash
# SQLite（本机演示/测试；默认内存库可直接跑）
python -m alembic upgrade head
python -m alembic downgrade -1

# PostgreSQL 16（生产目标）
export DATABASE_URL="postgresql+psycopg://user:pass@host:5432/db"
python -m alembic upgrade head
```

### 3.4 启动 API

```bash
python -m uvicorn app.main:app --reload --port 8000
# 文档：   http://127.0.0.1:8000/docs
# 健康：   GET /api/health
# 状态机： GET /api/machines 、GET /api/machines/{name}
```

身份头（S2-IAM 接口桩，**生产请替换为真实令牌校验**）：

```text
X-Actor-Id: 操作人/任务 id（必填）
X-Org-Id:   组织 id（必填，用于租户隔离）
X-Site-Id:  站点 id（可选；设置后只可见该站点数据）
X-Roles:    逗号分隔角色，如 sop_owner,editor,finance
```

调用示例：

```bash
curl -s -X POST http://127.0.0.1:8000/api/sop-proposals \\
  -H "X-Actor-Id: u-001" -H "X-Org-Id: 11111111-1111-4111-8111-111111111111" \\
  -H "X-Roles: submitter" -H "Content-Type: application/json" \\
  -d '{"title":"示例提案","template_id":"cccccccc-cccc-4ccc-8ccc-ccccccccccc1",
       "submitter_id":"u-001","site_id":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
       "estimate_fen":12345}'

# 流转（可带幂等键；重放同键同体不会产生第二条审计记录）
curl -s -X POST http://127.0.0.1:8000/api/sop-proposals/<id>/transitions \\
  -H "X-Actor-Id: u-001" -H "X-Org-Id: 11111111-1111-4111-8111-111111111111" \\
  -H "X-Roles: submitter" -H "Idempotency-Key: submit-001" \\
  -H "Content-Type: application/json" -d '{"action":"submit","note":"请评审"}'
```

### 3.5 运行测试

```bash
python -m pytest            # 328 passed
python -m pytest -q         # 简版
python -m doctest fsm.py money.py audit.py machines.py   # 模块内 doctest 也通过
```

测试**不需要** PostgreSQL / Redis / 网络：每个用例在临时目录创建独立 SQLite 文件，
并**跑真实的 Alembic 迁移**建表（因此接口测试同时验证了迁移正确性）。

---

## 4. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/{resource}` | 建单，初始状态由状态机决定 |
| `GET` | `/api/{resource}` | 列表：`status`、`site_id`、`page`、`page_size` |
| `GET` | `/api/{resource}/{id}` | 详情（跨租户返回 404） |
| `PATCH` | `/api/{resource}/{id}` | 仅当前状态允许的字段可改，否则 422 |
| `DELETE` | `/api/{resource}/{id}` | **软删除**（写 `deleted_at`），204 |
| `POST` | `/api/{resource}/{id}/transitions` | 流转：`{action, note}` + 可选 `Idempotency-Key` |
| `GET` | `/api/{resource}/{id}/events` | 审计轨迹 |
| `POST` | `/api/payment-plans/{id}/write-off` | 2825 核销专用入口（`{reason}`） |
| `GET` | `/api/health`、`/api/machines[/{name}]` | 健康检查、状态机定义 |

`{resource}` 取值：`sop-proposals`、`podcast-episodes`、`payment-plans`。

---

## 5. 状态机定义（由代码自动生成）

> 以下状态图与流转表由 `scripts/gen_readme.py` 从 `machines.py` 生成，
> 与 `fixtures/*.json` 同源；改了表没重新生成会被 `tests/test_fixtures.py` 判红。

"""


FOOTER = """
---

## 6. 核心设计说明

### 6.1 判定顺序（固定且有测试）

`Machine.attempt()` 的检查顺序是契约的一部分：

1. **状态词表**：未知 status → 409
2. **流转是否存在** → 409（响应带 `current_status` 与 `allowed_actions`）
3. **内部专用动作**（如 2563 的嘉宾确认）被外部调用 → 403
4. **角色** → 403
5. **入参校验** → 422
6. **守卫**（业务前置）→ 422/409，带稳定 `code`

> 注意：pydantic 的**结构**校验发生在进入 handler 之前，因此结构非法时任何角色都是 422；
> 机器能保证的是「结构合法之后，角色先于语义校验」。这一细节在 `DELIVERY_NOTES.md`
> 中有如实说明，并有对应测试。

### 6.2 审计链

- 一次被接受的流转 = **恰好一条**审计事件，且与该行的 status 更新在**同一事务**提交；
- 非法流转、闸门失败、422 **不写**审计；
- `audit.verify_chain(events, initial_status=..., current_status=...)` 会重放事件流，捕获
  「状态变了但没有事件」「事件的 from_status 接不上上一条 to_status」「seq 重复」
  「时间戳变成 naive」「事件属于别的资源」等损坏；
- `GET /api/{resource}/{id}/events` 返回的轨迹可直接喂给 `verify_chain`（测试即如此）。

### 6.3 幂等

- `Idempotency-Key` 与事件一起落库（另有 `request_fingerprint = sha256(action, payload)`）；
- 同键 + 同请求 → 返回**原始**事件、`replayed: true`、**不新增审计行**；
- 同键 + 不同动作/体 → **409** `IDEMPOTENCY_KEY_REUSED`（绝不静默命中缓存）；
- 未带键 → 每次都按真实流转处理（第二次通常因状态已变而 409）。

### 6.4 多租户

- `org_id` 只来自身份头，请求体里带 `org_id` 会被 `extra="forbid"` 判 422；
- 每个查询都以 `org_id` 过滤，`X-Site-Id` 进一步收窄（只能收窄，不能放大）；
- 跨租户访问统一返回 **404**（不用 403，避免泄漏 id 是否存在）。

### 6.5 金额

- 全部金额列是 `BIGINT` 存「分」；pydantic 字段是 `strict=True` 的 `int`，JSON 里的
  `12.5` 直接被判 422；
- `money.parse_cents("1234.56") == 123456`，`parse_cents("7") == 7`（纯整数按**分**解释）；
- `money.assert_no_float()` 可对整个响应体扫描浮点数；
- `allocate()` 用最大余额法分配，**分文不差**（回款计划合计校验依赖此性质）。

---

## 7. SQLite vs PostgreSQL 16 —— 必须知道的差异

**测试套件跑的是 SQLite**（交付环境没有 PostgreSQL 服务），**生产目标是 PostgreSQL 16**。
下面逐条列出差异以及本套件的处理方式；没有处理的地方会明确写出。

| 项 | PostgreSQL 16（生产） | SQLite（测试） | 本套件处理 |
| --- | --- | --- | --- |
| UUID | 原生 `uuid` 类型 | 无原生类型 | `app.types.UUIDType`：PG 侧 `UUID`，SQLite 侧 `VARCHAR(36)`。**注意** `sa.Uuid(native_uuid=False)` 会渲染成 `CHAR(32)`，在 PG 上会截断 36 位 UUID；有回归测试锁定 |
| JSON | `jsonb`（可索引、去重） | `json` 文本 | `app.types.JSONBDoc`：PG 侧 `JSONB`，SQLite 侧 `JSON`；离线 `--sql` 渲染也是 `JSONB` |
| 时间戳时区 | `timestamptz` 保留偏移 | 丢弃时区，读回 naive | 模型层 `as_utc()` 在读回时补 UTC；JSON 一律输出 `+00:00` |
| 行锁 `SELECT ... FOR UPDATE` | 支持，可串行化并发发布 | **不支持**（被忽略） | PG 路径加锁；SQLite 下由「唯一索引 + 状态机判定」兜底。**并发抢发只在 PG 上获得严格互斥** |
| `ALTER TABLE` | 支持 | 大量限制 | `alembic/env.py` 在 SQLite 下开启 `render_as_batch=True`（重建表模拟） |
| `MATERIALIZED VIEW` / `percentile_cont` | 支持 | **都不支持** | 3057 的物化视图与 `percentile_cont` **本套件不实现**（见交付说明）；只在测试里提供同口径的 Python 参考实现 |
| 类型范围 | `BIGINT` 强制范围 | 不强制 | Python 侧 `money.require_cents` 先行校验 |
| 外键约束 | 默认强制 | **默认关闭** | SQLite 连接时 `PRAGMA foreign_keys=ON` |
| `NULL` 排序 | 默认大 | 默认小 | 列表排序显式写 `created_at desc, id`，不依赖 NULL 排序 |

**因此**：SQLite 上的绿灯证明业务语义、状态机、审计链、迁移逻辑正确；
**并发互斥、物化视图、真实 `jsonb` 索引、`uuid` 原生类型**这四项仍须在 PostgreSQL 16
上再验证一次——README 不把它算作已完成。

---

## 8. 测试清单（328 条，全部通过）

| 文件 | 覆盖点 |
| --- | --- |
| `tests/test_fsm.py` | 定义期不变量、四类失败、内部专用动作、派生边、幂等原语、JSON 往返 |
| `tests/test_money.py` | 解析/格式化、浮点拦截、加减乘、百分比、分文不差的分配 |
| `tests/test_audit.py` | `verify_chain` 正例 + 8 类损坏反例 |
| `tests/test_transitions_legal.py` | **每条合法流转各一条用例**（三个工单共 32 条） |
| `tests/test_transitions_illegal.py` | **11 条用例显式断言 409**、越权 → 403、非法入参 → 422、闸门 422（共 41 条） |
| `tests/test_audit_trail_api.py` | 每次流转一条事件、from/to 正确、`seq` 连续、事件数=流转数 |
| `tests/test_idempotency.py` | 重放不写第二条、异体异动作 409、无键不放水 |
| `tests/test_isolation.py` | 跨租户 404、软删除、分页与过滤 |
| `tests/test_payment_status.py` | 2825-1 的 17 条参数化用例（到期当天/第 7 天/第 8 天/部分回款） |
| `tests/test_sla_snapshot.py` | 3057 五类口径用例 + 快照生命周期 |
| `tests/test_alembic.py` | `upgrade head`、`downgrade -1`、往返、无漂移、PG 离线 DDL |
| `tests/test_fixtures.py` | fixtures 与代码零漂移 |
| `tests/test_routing.py` | 静态路由不被 `/{resource}` 吞掉的回归 |

---

## 9. 对接点（生产替换清单）

1. **身份**：`app/deps.get_principal` 换成真实 JWT/会话校验，保留 `Principal` 形状；
2. **发布闸门**：`machines.check_publish_gate_stub` 换成 2563 同批的真实闸门（返回
   `{passed, reasons}` 即可，其它不用改）；
3. **JSON Schema**：`app/schemas.SopProposalCreate.payload` 的校验换成 S6-SOPR-012 的
   完整 JSON Schema；
4. **回款合计校验**：`CRM_PAYMENT_SUM_MISMATCH` 的 422 信封与 `diff_fen` 已在
   `tests/test_payment_status.py` 固化算术，接口本体属合同聚合模块；
5. **定时发布**：2563 的每分钟扫描任务调用 `apply_transition(..., internal=True)`，
   在 PostgreSQL 上用 `SELECT ... FOR UPDATE` 保证只发布一次。
"""


def compose() -> str:
    """Assemble the full README text."""
    blocks = [HEADER]
    for machine in MACHINES.values():
        blocks.append(_machine_section(machine))
        blocks.append("---\n")
    blocks.append(FOOTER)
    return "\n".join(blocks)


def main(argv: list[str] | None = None) -> int:
    """Write or verify README.md."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    text = compose()
    current = README.read_text(encoding="utf-8") if README.exists() else None
    if args.check:
        if current != text:
            print("README.md is stale; run python scripts/gen_readme.py", file=sys.stderr)
            return 1
        print("README.md up to date")
        return 0
    README.write_text(text, encoding="utf-8", newline="\n")
    print("wrote README.md")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
