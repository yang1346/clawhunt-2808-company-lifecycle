"""Portable column types for the kit.

Two SQLAlchemy defaults are subtly wrong for the 统一技术约定 contract, and this module
fixes both with an explicit, tested type:

``UUIDType``
    ``sa.Uuid(native_uuid=False)`` compiles to ``CHAR(32)`` on **both** SQLite and
    PostgreSQL.  The kit stores canonical UUIDs as 36-character strings
    (``8-4-4-4-12``), so ``CHAR(32)`` would silently truncate the last 4 characters of
    every id - a data-loss bug that a naive test (insert + select via the ORM, which
    round-trips the Python value) does **not** catch on SQLite, because SQLite ignores
    ``VARCHAR`` length.  PostgreSQL *does* enforce it, so the bug would only appear in
    production.  ``UUIDType`` therefore renders ``CHAR(36)`` explicitly, and on
    PostgreSQL renders ``UUID`` natively (which the column really wants).

``JSONBDoc``
    ``sa.JSON`` renders as ``JSON`` everywhere.  PostgreSQL has ``JSONB`` (indexable,
    deduplicated keys) and the tickets ask for PostgreSQL 16 + pgvector, so the production
    DDL should be ``JSONB``.  ``JSONBDoc`` renders ``JSONB`` on PostgreSQL and plain
    ``JSON`` on SQLite (which has neither), with identical Python-side behaviour.

Both are declared as plain :class:`sqlalchemy.types.TypeDecorator` subclasses so
``alembic check`` sees no drift and ``alembic upgrade head --sql`` (offline mode, where
``render_item`` hooks do not run) still emits correct PostgreSQL DDL.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import JSON, String
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator, UserDefinedType

__all__ = ["UUIDType", "JSONBDoc", "UUID_CHAR_LEN"]

#: Length of a canonical hyphenated UUID string.
UUID_CHAR_LEN = 36


class UUIDType(TypeDecorator[str]):
    """Store UUIDs as 36-char text on SQLite and as native ``UUID`` on PostgreSQL.

    ``python_type`` is ``str``: the application treats ids as opaque strings, which keeps
    JSON serialisation and URL paths trivial.
    """

    impl = String(UUID_CHAR_LEN)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        """Render ``UUID`` on PostgreSQL, ``CHAR(36)`` everywhere else."""
        if dialect.name == "postgresql":
            return dialect.type_descriptor(postgresql.UUID(as_uuid=False))
        return dialect.type_descriptor(String(UUID_CHAR_LEN))

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        """Normalise any uuid-like input to the canonical lowercase string form."""
        if value is None:
            return None
        if isinstance(value, uuid.UUID):
            return str(value)
        text = str(value)
        # Validate eagerly: a malformed id must fail at the write, not silently truncate.
        return str(uuid.UUID(text))

    def process_result_value(self, value: Any, dialect: Dialect) -> str | None:
        """Return the canonical string form."""
        if value is None:
            return None
        if isinstance(value, uuid.UUID):
            return str(value)
        return str(value).lower()


class JSONBDoc(TypeDecorator[dict[str, Any]]):
    """``JSONB`` on PostgreSQL, ``JSON`` on SQLite, same Python semantics."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        """Render ``JSONB`` on PostgreSQL, ``JSON`` elsewhere."""
        if dialect.name == "postgresql":
            return dialect.type_descriptor(postgresql.JSONB(astext_type=None))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        """Serialise to a JSON-safe structure; reject non-serialisable values early."""
        if value is None:
            return None
        if not isinstance(value, (dict, list)):
            raise TypeError(f"JSONB columns accept dict/list, got {type(value).__name__}")
        # Round-trip through json to fail fast on e.g. datetime or Decimal leakage.
        return json.loads(json.dumps(value, ensure_ascii=False, default=_reject))

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        """Decode a text payload (SQLite may return a string for some drivers)."""
        if isinstance(value, (str, bytes)):
            return json.loads(value)
        return value


def _reject(obj: Any) -> Any:
    """Raise a precise error instead of letting ``json`` coerce silently."""
    raise TypeError(
        f"value of type {type(obj).__name__} is not JSON-serialisable; "
        "convert it (dates -> ISO strings, money -> int cents) before storing"
    )
