from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, text

from app.db.models import Base
from app.settings import get_settings

if context.config.config_file_name is not None:
    fileConfig(context.config.config_file_name)

target_metadata = Base.metadata

# Every API start runs `alembic upgrade head`, so two processes can migrate the same database at
# once. They queue on this transaction-level advisory lock instead of racing to create the same
# tables; the second finds the database already at head and does nothing. The lock is released
# when the migration transaction ends, so it also works through a connection pooler.
MIGRATION_LOCK_ID = 7_362_013_001


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().database_url, target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(get_settings().database_url)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection, target_metadata=target_metadata, compare_type=True
            )
            with context.begin_transaction():
                connection.execute(
                    text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID}
                )
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
