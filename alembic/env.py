"""Alembic environment: async engine, URL from app settings.

The database URL comes from ``DATABASE_URL`` (via app settings / .env),
so credentials never live in alembic.ini.
"""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import get_settings
import app.models  # noqa: F401  (registers every table on the metadata)
from app.models.files import Base

# Alembic Config object, as described in the alembic.ini file.
config = context.config

# Interpret the config file for Python logging (skipped when the caller,
# e.g. the migration tests, sets configure_logger=False).
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    import logging.config

    logging.config.fileConfig(config.config_file_name)

# Model metadata for --autogenerate.
target_metadata = Base.metadata


def _get_url() -> str:
    """The async database URL from application settings."""
    return get_settings().database_url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (emit SQL to stdout)."""
    context.configure(
        url=_get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    """Configure the migration context against a live connection."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and run migrations through it."""
    config.set_main_option("sqlalchemy.url", _get_url())
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode using the async engine."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()