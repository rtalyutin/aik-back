from alembic import context

from bis.db import database

cfg = context.config
target = cfg.attributes["target"]
engine = database(cfg.attributes["settings"], target)
with engine.connect() as connection:
    context.configure(
        connection=connection, version_table=f"alembic_{target}", transactional_ddl=True
    )
    with context.begin_transaction():
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        context.run_migrations()
engine.dispose()
