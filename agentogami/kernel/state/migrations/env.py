"""The async Alembic environment of the kernel's schema (work item 02.10; design section 12.6;
state-events.md sections 7 and 8).

Two ways in, one path through:

- from code, `agentogami.kernel.state.migrate.upgrade(engine)`: it hands over its own connection in
  ``config.attributes["connection"]``;
- from the command line, at the repo root: ``alembic -x url=postgresql+psycopg://... upgrade head``.
  The URL comes with the command, never from a default or the environment, so the command cannot
  reach a database nobody named. It runs on `run_async`, the selector loop async psycopg needs on
  Windows (rule 5), with an engine that has no pool.

Every revision runs in a transaction of its own (``transaction_per_migration=True``), so a failed one
leaves nothing behind and the ones before it stay applied. Revisions are linear and numbered (0001,
0002, ...) and forward-only: none has a downgrade. Offline mode (``--sql``) is not offered.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from agentogami.kernel.state.engine import make_engine
from agentogami.kernel.state.event_loop import run_async


def _run_migrations(connection: Connection) -> None:
    
    # `target_metadata`: the revisions own the schema, so there is no metadata to autogenerate from.
    context.configure(connection=connection, target_metadata=None, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()



# with no pool and `connection.run_sync`, with changes: the engine is `make_engine`'s (psycopg 3 only),
# its URL is the command's, and it runs on `run_async` instead of `asyncio.run`.
async def _run_async_migrations(url: str) -> None:
    engine = make_engine(url, pooled=False)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_migrations)
    finally:
        await engine.dispose()


def _main() -> None:
    config = context.config
    if context.is_offline_mode():
        raise RuntimeError("the kernel's migrations run online only: drop --sql")
    connection = config.attributes.get("connection")
    if connection is not None:
        _run_migrations(connection)
        return
    url = context.get_x_argument(as_dictionary=True).get("url")
    if not url:
        raise RuntimeError("name the database: alembic -x url=postgresql+psycopg://user:password@host/db upgrade head")
    if config.config_file_name is not None:
        fileConfig(config.config_file_name, disable_existing_loggers=False)
    run_async(_run_async_migrations(url))


_main()
