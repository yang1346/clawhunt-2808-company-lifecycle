"""SQLAlchemy 2 engine/session bootstrap.

The production target is **PostgreSQL 16**; the test suite runs on **SQLite** because no
PostgreSQL server is available in the delivery environment (documented in ``README.md``
and ``DELIVERY_NOTES.md``).  The two differences that matter to this kit are handled here
and in ``app/models.py``:

* ``JSONB`` exists only on PostgreSQL - this module selects a portable ``JSON`` type;
* SQLite stores ``DateTime`` without an offset and does not enforce ``BIGINT`` - the model
  layer re-attaches UTC on read and dates are still ``int`` cents by construction.

Secrets are read **only** from environment variables; nothing is hard-coded and the
connection string is never logged.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import Engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

__all__ = [
    "Base",
    "DatabaseSettings",
    "build_engine",
    "build_session_factory",
    "session_scope",
    "database_url_from_env",
    "DEFAULT_SQLITE_URL",
]

#: Fallback used by the test suite and by ``alembic upgrade`` when no env var is set.
DEFAULT_SQLITE_URL: Final[str] = "sqlite+pysqlite:///:memory:"


class Base(DeclarativeBase):
    """Declarative base for every kit table.

    Kept intentionally bare: naming conventions live in ``alembic/env.py`` so that
    constraint names are identical in migrations and in autogenerate diffs.
    """


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    """Resolved database configuration (never holds secrets beyond the URL object).

    ``url`` is a :class:`sqlalchemy.engine.URL`; ``str(url)`` masks the password, so
    logging this dataclass is safe.
    """

    url: Any
    echo: bool = False
    is_sqlite: bool = False

    @property
    def is_postgres(self) -> bool:
        """``True`` when the configured backend is PostgreSQL."""
        return self.url.get_backend_name() == "postgresql"

    @property
    def safe_dsn(self) -> str:
        """Connection string with the password masked - safe to log."""
        return self.url.render_as_string(hide_password=True)


def database_url_from_env(default: str = DEFAULT_SQLITE_URL) -> str:
    """Return the database URL from the environment, defaulting to in-memory SQLite.

    Recognised variables (first match wins):

    * ``DATABASE_URL`` - full SQLAlchemy URL (production: ``postgresql+psycopg://...``);
    * ``STATEMACHINE_DATABASE_URL`` - kit-specific override used by the test suite.
    """
    for name in ("STATEMACHINE_DATABASE_URL", "DATABASE_URL"):
        value = os.environ.get(name)
        if value:
            return value
    return default


def build_engine(url: str | None = None, *, echo: bool | None = None) -> Engine:
    """Create an :class:`sqlalchemy.Engine` with backend-appropriate options.

    * in-memory SQLite uses ``StaticPool`` plus ``check_same_thread=False`` so the same
      database survives across the TestClient thread and the test thread;
    * ``PRAGMA foreign_keys=ON`` is enabled on SQLite because it is off by default there,
      while PostgreSQL always enforces foreign keys - enabling it makes the two behave
      alike;
    * ``pool_pre_ping`` is enabled on real servers to survive restarts.
    """
    from sqlalchemy import create_engine

    raw = url or database_url_from_env()
    parsed = make_url(raw)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    echo = bool(os.environ.get("SQL_ECHO") == "1") if echo is None else echo

    kwargs: dict[str, Any] = {"echo": echo, "future": True}
    if is_sqlite:
        is_memory = not parsed.database or parsed.database in {"", ":memory:"}
        if is_memory:
            kwargs["poolclass"] = StaticPool
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_pre_ping"] = True

    engine = create_engine(parsed, **kwargs)

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
            """Enable foreign keys to match PostgreSQL's always-on FK enforcement."""
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


def build_session_factory(engine: Engine, *, expire_on_commit: bool = False) -> sessionmaker[Session]:
    """Return a :class:`sessionmaker` bound to ``engine``.

    ``expire_on_commit=False`` lets the router serialise a row after commit without a
    second round-trip; the response models are built from explicit fields, so no lazy
    attribute access can escape a closed session.
    """
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=expire_on_commit)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Commit on success, roll back on any exception, always close.

    The audit writer relies on this: the status update and its audit event are committed
    together or not at all.
    """
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
