"""Uniform error envelopes.

Every 4xx/5xx the kit can produce has the same shape::

    {
      "error": {
        "code": "FSM_ILLEGAL_TRANSITION",
        "message": "当前状态 'draft' 不允许执行动作 'publish'；可用动作：['submit']",
        "details": {"current_status": "draft", "allowed_actions": ["submit"]}
      }
    }

That lets the React/TDesign workbench render one toast component, and lets tests assert on
``code`` instead of on prose.  FastAPI's default ``{"detail": ...}`` is replaced here.

The 422 wrapper is the one the tickets care about most: a *JSON Schema validation
failure* must be 422 with a machine readable list of field errors.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

#: HTTP 422.  Starlette renamed the constant (``HTTP_422_UNPROCESSABLE_ENTITY`` is
#: deprecated in favour of ``HTTP_422_UNPROCESSABLE_CONTENT``); using the literal keeps the
#: kit working across both, and the number is what the tickets actually specify.
HTTP_422: Final[int] = 422

__all__ = [
    "install_error_handlers",
    "raise_validation",
    "error_body",
    "ENVELOPE_CODE_BY_STATUS",
    "HTTP_422",
]

#: Fallback code when an HTTPException carries no ``code`` of its own.
ENVELOPE_CODE_BY_STATUS: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "IAM_UNAUTHENTICATED",
    403: "FSM_FORBIDDEN",
    404: "RESOURCE_NOT_FOUND",
    409: "FSM_ILLEGAL_TRANSITION",
    422: "FSM_INVALID_PAYLOAD",
    500: "INTERNAL_ERROR",
}


def error_body(
    code: str, message: str, details: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the standard error envelope."""
    body: dict[str, Any] = {"code": code, "message": message}
    if details:
        body["details"] = details
    return {"error": body}


def raise_validation(exc: Any, *, source: str = "request") -> None:
    """Convert a pydantic ``ValidationError`` into the kit's 422 envelope.

    ``source`` names the layer (``create`` / ``patch`` / ``request``) so the client can
    tell "the body schema is wrong" from "this field is not editable in this state".

    Raises
    ------
    HTTPException
        Always ``422``.
    """
    from fastapi import HTTPException

    errors: list[dict[str, Any]] = []
    for err in getattr(exc, "errors", lambda: [])():
        loc = ".".join(str(part) for part in err.get("loc", ()))
        errors.append(
            {
                "loc": loc,
                "msg": err.get("msg", ""),
                "type": err.get("type", ""),
            }
        )
    raise HTTPException(
        status_code=HTTP_422,
        detail={
            "code": "SCHEMA_VALIDATION_ERROR",
            "message": "请求体未通过 JSON Schema 校验",
            "details": {"source": source, "errors": errors},
        },
    )


def install_error_handlers(app: FastAPI) -> None:
    """Register the envelope handlers on ``app``."""

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Render ``HTTPException`` in the standard envelope.

        Handlers raise ``HTTPException(detail={...})`` with the fields they want exposed;
        they are lifted to the top level of the envelope here.
        """
        detail = exc.detail
        if isinstance(detail, dict):
            code = str(detail.get("code") or ENVELOPE_CODE_BY_STATUS.get(exc.status_code, "ERROR"))
            message = str(detail.get("message") or detail.get("detail") or "")
            rest = {
                k: v
                for k, v in detail.items()
                if k not in {"code", "message", "details"}
            }
            if isinstance(detail.get("details"), dict):
                rest = {**detail["details"], **rest}
            return JSONResponse(
                status_code=exc.status_code,
                content=error_body(code, message, rest or None),
                headers=getattr(exc, "headers", None),
            )
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(
                ENVELOPE_CODE_BY_STATUS.get(exc.status_code, "ERROR"), str(detail)
            ),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def _request_validation(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Structural validation failure -> 422 with per-field errors."""
        errors = [
            {
                "loc": ".".join(str(part) for part in err.get("loc", ())),
                "msg": err.get("msg", ""),
                "type": err.get("type", ""),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=HTTP_422,
            content=error_body(
                "SCHEMA_VALIDATION_ERROR",
                "请求体未通过 JSON Schema 校验",
                {"source": "request", "errors": errors},
            ),
        )
