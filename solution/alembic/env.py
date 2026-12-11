"""Alembic environment.

The database URL comes from the environment (``DATABASE_URL`` /
``STATEMACHINE_DATABASE_URL``) and falls back to local SQLite, exactly like the app -
secrets are never written into ``alembic.ini``.

PostgreSQL-vs-SQLite rendering
------------------------------
Dialect-specific DDL is handled by the *types themselves*
(:class:`app.types.UUIDType` -> ``UUID`` / ``VARCHAR(36)``,
:class:`app.types.JSONBDoc` -> ``JSONB`` / ``JSON``), not by a ``render_item`` hook.  That
matters because ``render_item`` only affects Python-code rendering during autogenerate -
it does **not** run for ``alembic upgrade head --sql`` (offline mode), so a hook-based
approach silently emits plain ``JSON`` in the offline PostgreSQL script.  Verified in
``tests/test_alembic.py``.
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import Base, database_url_from_env  # noqa: E402
import app.models  # noqa: E402,F401  (import registers every table on Base.metadata)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

#: Environment wins over alembic.ini so a password never lands in a committed file.
#: Order of precedence:
#:   1. an explicit ``sqlalchemy.url`` already set on the Config (programmatic callers and
#:      ``alembic -x`` users), unless it is still the committed placeholder;
#:   2. ``STATEMACHINE_DATABASE_URL`` / ``DATABASE_URL`` from the environment;
#:   3. the placeholder in ``alembic.ini`` (in-memory SQLite).
_PLACEHOLDER = "sqlite+pysqlite:///:memory:"
_configured = (config.get_main_option("sqlalchemy.url") or "").strip()
DATABASE_URL = _configured if _configured and _configured != _PLACEHOLDER else database_url_from_env()
# ``%`` is the ConfigParser interpolation character; escape it so URL-encoded passwords
# (e.g. ``p%40ss``) do not blow up.
config.set_main_option("sqlalchemy.url", DATABASE_URL.replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Emit SQL without a DBAPI connection (``alembic upgrade head --sql``)."""
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live connection."""
    section = config.get_section(config.config_ini_section, {})
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        is_sqlite = connection.dialect.name == "sqlite"
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            # SQLite cannot ALTER most things in place; Alembic's batch mode emulates it
            # by rebuilding the table.  This is what makes ``downgrade -1`` work on SQLite
            # despite SQLite's limited ALTER TABLE support.
            render_as_batch=is_sqlite,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
