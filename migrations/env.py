from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, inspect, pool

from regulations.infrastructure.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)
target_metadata = Base.metadata
_ALEMBIC_VERSION_COLUMN_LENGTH = 128


def _ensure_postgresql_version_table_width(connection) -> None:
    """Keep Alembic's bookkeeping column wide enough for this revision history."""
    if connection.dialect.name != "postgresql":
        return

    version_table = "alembic_version"
    inspector = inspect(connection)
    if not inspector.has_table(version_table):
        connection.exec_driver_sql(
            "CREATE TABLE alembic_version ("
            "version_num VARCHAR(128) NOT NULL, "
            "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
        )
        return

    version_column = next(
        column for column in inspector.get_columns(version_table) if column["name"] == "version_num"
    )
    column_length = getattr(version_column["type"], "length", None)
    if column_length is not None and column_length < _ALEMBIC_VERSION_COLUMN_LENGTH:
        connection.exec_driver_sql(
            "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)"
        )


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            _ensure_postgresql_version_table_width(connection)
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
