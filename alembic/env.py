from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, engine_from_config, pool

from score_weights.db import pg_url
from score_weights.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Honour an explicit URL from the caller (tests do); otherwise env vars.
_ini_url = (config.get_main_option("sqlalchemy.url") or "").strip()
if not _ini_url:
    config.set_main_option("sqlalchemy.url", pg_url())

target_metadata = Base.metadata


def _connection():
    return engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = _connection()
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # seed migration needs raw access outside alembic's transaction
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
