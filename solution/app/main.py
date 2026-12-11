"""FastAPI application factory.

Run the API (SQLite default, PostgreSQL when ``DATABASE_URL`` is set)::

    ALPH  uvicorn app.main:app --reload --port 8000

Interactive docs are served at ``/docs``; the machine definitions (the same JSON exported
to ``fixtures/``) are served at ``/api/machines`` so the workbench can draw the state
diagram from a live source instead of a hard-coded copy.
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, FastAPI

from app.db import build_engine, build_session_factory, database_url_from_env
from app.errors import install_error_handlers
from app.routers.resources import install_session_factory, router as resources_router

__all__ = ["app", "create_app", "KIT_VERSION"]

KIT_VERSION = "1.0.0"


def create_app(*, database_url: str | None = None, echo: bool | None = None) -> FastAPI:
    """Build a fully configured application.

    Parameters
    ----------
    database_url:
        Overrides ``DATABASE_URL`` / ``STATEMACHINE_DATABASE_URL``.  Tests pass their
        temporary SQLite file here.
    echo:
        Force SQL echo on/off (defaults to ``SQL_ECHO=1``).

    Returns
    -------
    FastAPI
        The configured app with session factory and error handlers installed.
    """
    url = database_url or database_url_from_env()
    engine = build_engine(url, echo=echo)
    factory = build_session_factory(engine)
    install_session_factory(factory)

    application = FastAPI(
        title="Chinese FastAPI State-Machine Kit",
        version=KIT_VERSION,
        description=(
            "Declarative state machines with audit trails, idempotent actions and "
            "permission gates. Serves tickets 2825 / 3148 / 2563 / 3057.\n\n"
            "身份头（S2-IAM 接口桩）：X-Actor-Id / X-Org-Id / X-Roles / X-Site-Id。"
        ),
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    application.state.engine = engine
    application.state.session_factory = factory
    application.state.database_url = engine.url.render_as_string(hide_password=True)

    install_error_handlers(application)

    meta = APIRouter(prefix="/api", tags=["meta"])

    @meta.get("/health", summary="健康检查")
    def health() -> dict[str, Any]:
        """Liveness probe; reports the backend dialect so ops can confirm PostgreSQL."""
        return {
            "status": "ok",
            "version": KIT_VERSION,
            "dialect": engine.dialect.name,
            "is_sqlite": engine.dialect.name == "sqlite",
        }

    @meta.get("/machines", summary="所有状态机定义（JSON）")
    def machines_json() -> dict[str, Any]:
        """Return every machine definition - the same data as ``fixtures/*.json``."""
        from machines import MACHINES

        return {"machines": {name: m.to_dict() for name, m in MACHINES.items()}}

    @meta.get("/machines/{name}", summary="单个状态机定义（JSON）")
    def machine_json(name: str) -> dict[str, Any]:
        """Return one machine definition or 404."""
        from fastapi import HTTPException

        from machines import MACHINES

        machine = MACHINES.get(name)
        if machine is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "MACHINE_NOT_FOUND", "message": f"未知状态机 {name!r}"},
            )
        return machine.to_dict()

    # ORDER MATTERS.  The resource router contains the catch-all ``GET/POST /api/{resource}``
    # routes; FastAPI resolves routes in registration order, so including it first makes
    # ``GET /api/health`` match ``/api/{resource}`` (and answer 401/404 instead of 200).
    # The meta router is therefore registered *before* the resource router.  This is
    # pinned by ``tests/test_routing.py``.
    application.include_router(meta)
    application.include_router(resources_router)
    return application


#: Module-level app used by ``uvicorn app.main:app``.
app = create_app()
