"""企业对象与生命周期审计事件的 SQLAlchemy 2 模型（工单 S2-CRM-017）。

按工单「统一技术约定」：业务表统一含 ``id``(UUID)、``org_id``、``site_id``、``created_at``、
``created_by``、``updated_at``、``deleted_at``（软删除）。本单的两张表：

``crm_company``
    会员企业主数据。``status`` 是状态机的状态列；``lifecycle_changed_at`` 是工单要求
    「成功后写 lifecycle_changed_at」的列。``name`` 存**规范化后**的名称，
    ``name_match_key`` 是检索/查重键（见 ``crm/validation/normalize.py``）。

``crm_company_lifecycle_event``
    审计事件：每条被接受的流转一条，带 ``from_status`` / ``to_status`` / ``action`` /
    ``actor_id``。状态更新与事件插入在同一事务里，所以状态不可能"变而不留痕"。

时间统一 UTC aware（PostgreSQL ``timestamptz`` 原样往返；SQLite 无时区类型，写入前转
naive-UTC，读出时按 UTC 重新贴时区，见 :func:`as_utc`）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

__all__ = ["Company", "CompanyLifecycleEvent", "new_id", "as_utc", "utcnow"]


def new_id() -> str:
    """生成一个 UUIDv4 字符串主键。"""
    return str(uuid.uuid4())


def utcnow() -> datetime:
    """当前 UTC aware 时间。"""
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    """把 naive datetime 按 UTC 补齐时区（SQLite 读回时用）。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class _TimestampMixin:
    """统一时间戳列的混入（``created_at`` / ``updated_at`` 恒为 UTC aware）。"""

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Company(Base, _TimestampMixin):
    """会员企业主数据。"""

    __tablename__ = "crm_company"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    site_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    name_match_key: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    uscc: Mapped[str | None] = mapped_column(String(18), nullable=True)
    industry_code: Mapped[str | None] = mapped_column(String(3), nullable=True)
    industry_name: Mapped[str | None] = mapped_column(String(100), nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="prospect", index=True)
    lifecycle_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("org_id", "uscc", name="uq_crm_company_org_uscc"),
        Index("ix_crm_company_org_status", "org_id", "status"),
        Index("ix_crm_company_org_match_key", "org_id", "name_match_key"),
    )

    def as_dict(self) -> dict[str, Any]:
        """买家可见的序列化（时间统一 ISO-8601 UTC）。"""
        return {
            "id": self.id,
            "org_id": self.org_id,
            "site_id": self.site_id,
            "name": self.name,
            "name_match_key": self.name_match_key,
            "uscc": self.uscc,
            "industry_code": self.industry_code,
            "industry_name": self.industry_name,
            "status": self.status,
            "lifecycle_changed_at": as_utc(self.lifecycle_changed_at).isoformat()
            if self.lifecycle_changed_at
            else None,
            "created_at": as_utc(self.created_at).isoformat() if self.created_at else None,
            "created_by": self.created_by,
            "updated_at": as_utc(self.updated_at).isoformat() if self.updated_at else None,
            "deleted_at": as_utc(self.deleted_at).isoformat() if self.deleted_at else None,
        }


class CompanyLifecycleEvent(Base):
    """企业生命周期审计事件（每条被接受的流转一行）。"""

    __tablename__ = "crm_company_lifecycle_event"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("crm_company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    from_status: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    note: Mapped[str | None] = mapped_column(String(400), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("company_id", "seq", name="uq_crm_lifecycle_company_seq"),
    )

    def as_dict(self) -> dict[str, Any]:
        """可 JSON 序列化形式。"""
        return {
            "seq": self.seq,
            "action": self.action,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "actor_id": self.actor_id,
            "note": self.note,
            "created_at": as_utc(self.created_at).isoformat() if self.created_at else None,
        }
