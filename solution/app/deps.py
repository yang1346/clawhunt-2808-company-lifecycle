"""Principal resolution and role gates - the S2-IAM integration stub.

Every ticket in the target set lists **S2-IAM（身份、角色与数据范围）** as a dependency and
allows an interface stub.  This module *is* that stub, and it is the single place the kit
reads identity from:

============================  ===============================================
Header                        Meaning
============================  ===============================================
``X-Actor-Id``                stable actor id (user / agent / worker)
``X-Org-Id``                  tenant (organisation) scope - **required**
``X-Site-Id``                 site scope (may be omitted to mean "all sites")
``X-Roles``                   comma separated roles, e.g. ``sop_owner,editor``
============================  ===============================================

Security notes
--------------
* ``org_id`` is taken from the header/principal only.  It is never accepted in a request
  body, so a client cannot widen its scope by sending ``org_id`` in JSON (pydantic models
  set ``extra="forbid"``, which turns the attempt into a 422).
* The stub trusts the caller.  **Integration point**: replace :func:`get_principal` with a
  dependency that verifies the platform's JWT and maps claims to roles; keep the
  :class:`Principal` shape and the ``scope`` semantics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Final

from fastapi import Depends, Header, HTTPException, status

__all__ = [
    "Principal",
    "get_principal",
    "CurrentUser",
    "require_roles",
    "ROLE_ADMIN",
    "ROLE_SOP_OWNER",
    "ROLE_FINANCE",
    "ROLE_EDITOR",
    "ROLE_PRODUCER",
    "ROLE_SUBMITTER",
]

ROLE_ADMIN: Final[str] = "admin"
ROLE_SOP_OWNER: Final[str] = "sop_owner"
ROLE_FINANCE: Final[str] = "finance"
ROLE_EDITOR: Final[str] = "editor"
ROLE_PRODUCER: Final[str] = "producer"
ROLE_SUBMITTER: Final[str] = "submitter"


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller plus its data scope.

    ``site_id`` of ``None`` means "all sites in the organisation" which is the normal
    shape for an admin; a site-scoped user always carries one.
    """

    actor_id: str
    org_id: str
    roles: frozenset[str] = field(default_factory=frozenset)
    site_id: str | None = None

    def has_role(self, *roles: str) -> bool:
        """Return ``True`` if the principal holds **any** of ``roles``."""
        return bool(self.roles & frozenset(roles))

    @property
    def role_list(self) -> tuple[str, ...]:
        """Roles sorted for stable error messages and logs."""
        return tuple(sorted(self.roles))


def get_principal(
    x_actor_id: Annotated[str | None, Header(alias="X-Actor-Id")] = None,
    x_org_id: Annotated[str | None, Header(alias="X-Org-Id")] = None,
    x_roles: Annotated[str | None, Header(alias="X-Roles")] = None,
    x_site_id: Annotated[str | None, Header(alias="X-Site-Id")] = None,
) -> Principal:
    """Resolve the caller from headers (IAM stub).

    Raises
    ------
    HTTPException
        ``401`` when ``X-Actor-Id`` or ``X-Org-Id`` is missing - an unauthenticated caller
        must fail *before* any tenant filtering can be forgotten.
    """
    if not x_actor_id or not x_org_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "IAM_UNAUTHENTICATED",
                "message": "缺少身份头 X-Actor-Id / X-Org-Id（S2-IAM 接口桩）",
            },
        )
    roles = frozenset(r.strip() for r in (x_roles or "").split(",") if r.strip())
    return Principal(
        actor_id=x_actor_id.strip(),
        org_id=x_org_id.strip(),
        roles=roles,
        site_id=x_site_id.strip() if x_site_id else None,
    )


#: FastAPI dependency alias.
CurrentUser = Annotated[Principal, Depends(get_principal)]


def require_roles(*roles: str):
    """Build a dependency that requires the caller to hold one of ``roles``.

    Returns ``403`` (not ``401``) because the caller is authenticated but not authorised -
    the tickets say 越权返回 403.
    """

    def _dependency(principal: CurrentUser) -> Principal:
        if not principal.has_role(*roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "IAM_FORBIDDEN",
                    "message": f"需要角色 {sorted(roles)}，当前角色 {list(principal.role_list)}",
                },
            )
        return principal

    return _dependency
