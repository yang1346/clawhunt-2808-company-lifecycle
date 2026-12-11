"""CRM 企业对象应用工厂 —— 把本单的 CRM 路由装到套件内核之上（工单 S2-CRM-017）。

与 ``app/main.py``（套件自带的多状态机示例应用）的关系：

* 复用套件的 ``app/db.py``（引擎/会话）、``app/errors.py``（统一错误信封）、
  ``app/deps.py``（S2-IAM 身份头接口桩）与 ``app/routers/resources.py`` 的会话依赖；
* 本单的业务表与路由在 ``crm/`` 下，通过 :func:`create_crm_app` 挂载；
* ``app/main.py`` 仍然可用（套件自带的示例资源），两者的表都建在同一个
  ``Base.metadata`` 上，互不干扰。

运行::

    uvicorn crm.app:app --port 8000
    # 或带上示例数据库
    CRM_DATABASE_URL=sqlite:///./crm_demo.db uvicorn crm.app:app --port 8000

交互文档 ``/docs``；流转表 ``/api/crm/lifecycle/table``；行业字典 ``/api/crm/industry/dict``。
环境变量全部可选（见 README「环境变量」），密钥只从环境读取，仓库里没有任何密钥。
"""

from __future__ import annotations

import os
from typing import Any, Final

from fastapi import FastAPI

from app.db import build_engine, build_session_factory, database_url_from_env
from app.errors import install_error_handlers
from app.routers.resources import install_session_factory
from crm.models import Company, CompanyLifecycleEvent  # noqa: F401 - 注册表结构
from crm.routers.companies import router as crm_router

__all__ = ["create_crm_app", "app", "CRM_VERSION"]

CRM_VERSION: Final[str] = "1.0.0"


def _crm_database_url() -> str:
    """本单专用库 URL：``CRM_DATABASE_URL`` 优先，其次套件的通用变量，最后内存 SQLite。"""
    return os.environ.get("CRM_DATABASE_URL") or database_url_from_env()


def create_crm_app(
    *,
    database_url: str | None = None,
    echo: bool | None = None,
    create_tables: bool = True,
) -> FastAPI:
    """构建 CRM 应用。

    Args:
        database_url: 覆盖环境变量（测试传自己的临时 SQLite 文件）。
        echo: 强制打开/关闭 SQL 日志。
        create_tables: 是否在启动前 ``Base.metadata.create_all()``。
            生产环境应改用 Alembic（``solution/alembic/`` 下的迁移）。

    Returns:
        装配好路由、错误信封与会话工厂的 :class:`fastapi.FastAPI` 实例。
    """
    url = database_url or _crm_database_url()
    engine = build_engine(url, echo=echo)
    if create_tables:
        from app.db import Base

        Base.metadata.create_all(engine)

    factory = build_session_factory(engine)
    install_session_factory(factory)

    application = FastAPI(
        title="CRM 企业规范化与生命周期（S2-CRM-017）",
        version=CRM_VERSION,
        description=(
            "企业名称 / 统一社会信用代码 / 行业代码的规范化与校验，以及 8 条合法、"
            "6 类非法的生命周期流转（409 附 allowed 列表，422 附 reason 规则）。\n\n"
            "身份头（S2-IAM 接口桩）：X-Actor-Id / X-Org-Id / X-Roles / X-Site-Id。"
        ),
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    application.state.engine = engine
    application.state.session_factory = factory
    application.state.database_url = engine.url.render_as_string(hide_password=True)

    install_error_handlers(application)
    application.include_router(crm_router)

    @application.get("/api/health", tags=["meta"], summary="健康检查")
    def health() -> dict[str, Any]:
        """存活探针；报告数据库方言，便于确认是否真的跑在 PostgreSQL 上。"""
        return {
            "status": "ok",
            "version": CRM_VERSION,
            "dialect": engine.dialect.name,
            "is_sqlite": engine.dialect.name == "sqlite",
        }

    return application


#: ``uvicorn crm.app:app`` 用的模块级实例。
app = create_crm_app()
