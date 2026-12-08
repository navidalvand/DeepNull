"""One migration authority. No secret URL in alembic.ini, logs or source."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import Connection

from deepnull.storage import make_engine

config = context.config


def run(connection: Connection) -> None:
    context.configure(connection=connection, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()
elif isinstance(conn := config.attributes.get("connection"), Connection):
    run(conn)
else:
    url = os.getenv("DEEPNULL_MIGRATION_DATABASE_URL") or os.getenv("DEEPNULL_DATABASE_URL")
    if not url:
        raise RuntimeError("Set DEEPNULL_MIGRATION_DATABASE_URL to the migration role DSN")
    engine = make_engine(url)
    try:
        with engine.connect() as conn:
            run(conn)
    finally:
        engine.dispose()
