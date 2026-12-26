from alembic import context
from db import engine, Base, pg

with engine.begin() as c:
    if pg:
        c.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS syntrix")
        c.exec_driver_sql("REVOKE ALL ON SCHEMA syntrix FROM PUBLIC")
    context.configure(connection=c, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
