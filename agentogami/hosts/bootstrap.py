"""Process bootstrap (work item 02.40; design section 4.4 L328-331 and section 4.1 rule 3;
runtime-hosts.md section 2 row `hosts.bootstrap`; rules 4 and 5).

`async with bootstrap(settings) as host:` is the one owner of what a host process constructs and
releases. It builds, in this order:

1. the settings (`HostSettings.from_env`, before this is called), and the client's files (`hosts/client.py`,
   02.42: `python -m agentogami.hosts` loads them before any database);
2. the database URL, resolved through the `SecretResolver` port when the settings, or the deploy file's
   `state.postgres_dsn` (`database_ref`, 02.42), give a reference (02.49: `bootstrap(settings, secrets=...)`;
   the value is read once, here, and the settings never hold it);
3. the operational state engine, one pooled async engine per process (`make_engine`), checked with a `SELECT 1` so a
   wrong database URL fails at start and not at the first run (`StateUnavailable`, after the engine is
   disposed);
4. the unit of work factory on that engine;
5. the artifact store, wired through the core/task history reference union, because the kernel never imports an
   adapter (design section 4.5) and the host joins the two;
6. one private bounded lock-only pool on the same database, released before the operational pool. Binding
   holders need nested operational units; holders/waiters must not exhaust the resource those units need.

Whatever was built is released in the reverse order when the block ends, whether it ends in a stop or in
an error, and a failure part-way through releases only what was built: an `AsyncExitStack` is the owner
(Python's stdlib tool for exactly this). A port that holds something to release exposes `async def
aclose()` and is registered with `_release_on_exit`; the engine is released with its `dispose`.

The secret resolver is held on `Host.secrets` (C13 of the stage-2 integration review): the composer resolves the
provider keys through the same resolver that resolved the database URL. The kernel is built on these ports by
`hosts/wiring.py:open_kernel` (02.42), inside this block and released before it: the shared HTTP client, the
budget, compose, the root scope, the runtime and the outbox relay. The worker and the scanner (02.41) and the
API and the event stream (02.42 part 2, 02.43) run on that kernel.

It does not run `alembic upgrade`: migrations are forward-only and an operator step (
`agentogami.kernel.state.migrate.upgrade`, or `alembic upgrade head`). A database that is not migrated passes the
`SELECT 1` here and fails at the kernel's first write, `Composer.register` in `open_kernel`, which says so
(`wiring.DatabaseNotMigrated`).

Pattern from hermes-agent@0a374d167 hermes_cli/web_server.py:_lifespan (L180-292: set up before the
`yield`, then `try: yield / finally:` that stops each thing started, the background tasks cancelled and
the registries closed) (L38-134: the shutdown mirrors
the start: stop the pollers, drain the background runs bounded by a setting, then stop the listeners),
with changes: both run their start-up unguarded, so a failure part-way leaves what was started running
(Hermes starts threads before it can fail; reference has no `finally`); here every step is registered for
release the moment it is built, so a failed start and a stop release the same things the same way.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.contracts import ArtifactStore, SecretRef, SecretResolver, StateUnavailable
from agentogami.hosts.settings import (
    DATABASE_URL_SECRET_VAR,
    DATABASE_URL_VAR,
    DEPLOY_REF,
    HostSettings,
    SettingsError,
    resolve_database_url,
)
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine
from agentogami.hosts.task_artifacts import task_artifact_names


# OBSERVED: reference-app@bc909070 backend/app/config.py L45 (`redis_socket_connect_timeout: int = 5`, whose
# client "bounds hangs", backend/app/redis_client.py L18), which gives a connection a few seconds to open.
# The start-up check needs a bound of its own: libpq on Windows never reports a refused connection to a
# closed port (tried: still waiting after 80 s), so without one a wrong host or port would hang the start
# instead of failing it.
DATABASE_CONNECT_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class Host:
    """What a host process holds while it runs: the settings and the ports `bootstrap` built, and the secret
    resolver it was given (``None`` when it was given none), which the composer resolves the provider keys with."""

    settings: HostSettings
    engine: AsyncEngine
    units: SqlUnitOfWorkFactory
    artifacts: ArtifactStore
    secrets: SecretResolver | None = None


async def _check_connectivity(engine: AsyncEngine) -> None:
    """`SELECT 1` on a new connection: a database that cannot be reached, or does not answer within
    `DATABASE_CONNECT_TIMEOUT_S`, fails the start, not the first run."""

    async def select_one() -> None:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(select_one(), DATABASE_CONNECT_TIMEOUT_S)
    except (sa_exc.SQLAlchemyError, OSError, asyncio.TimeoutError) as error:
        # `from error`, not a message: the driver's text names the host and the user, which only the
        # operator's own log should hold. Nothing was committed (`commit_unknown=False`).
        raise StateUnavailable(commit_unknown=False) from error


# NET-NEW (docs/REFERENCE-PARAMETERS.md "process connection pool"): the largest pool the process engine asks of Postgres.
# A claim limit of 256 would be 264 connections; Postgres's default is 100 (3 reserved). 40 + 8 on demand, plus the second
# engine's 15, is 63: it leaves room for the API and a second process.
MAX_POOL_SIZE = 40


def pool_for(claim_limit: int) -> tuple[int, int]:
    """The process engine's pool, `(pool_size, max_overflow)`, for a host that holds `claim_limit` runs (H1-06).

    NET-NEW (docs/REFERENCE-PARAMETERS.md "process connection pool"): one connection for each run the worker may hold,
    which its lease renewals and checkpoints use between tool calls, plus the widest batch one response puts on the
    pool (`MAX_PARALLEL_TOOL_CALLS`, the per-response cap), and the same batch again on demand, for the API and a
    second batch; the size is at most `MAX_POOL_SIZE`, so a large claim limit does not ask Postgres for more connections
    than it has (the claimed runs then share them). SQLAlchemy's 5 and 10 are the same for a host that holds 8 runs and
    one that holds 256."""
    from agentogami.kernel.dispatch.capability import MAX_PARALLEL_TOOL_CALLS  # imported here: bootstrap stays light

    return min(claim_limit + MAX_PARALLEL_TOOL_CALLS, MAX_POOL_SIZE), MAX_PARALLEL_TOOL_CALLS


def _release_on_exit(stack: AsyncExitStack, port: object) -> None:
    """Register the port's `aclose()` for release, if it holds anything to release."""
    aclose = getattr(port, "aclose", None)
    if aclose is not None:
        stack.push_async_callback(aclose)


@asynccontextmanager
async def bootstrap(
    settings: HostSettings, *, secrets: SecretResolver | None = None, database_ref: SecretRef | None = None
) -> AsyncIterator[Host]:
    """Build the host's ports from `settings` and release them, in reverse order, when the block ends.

    The database is the settings' URL, else their secret reference (`AGENTOGAMI_DATABASE_URL_SECRET`), else
    `database_ref`, the deploy file's `state.postgres_dsn` (02.42); `secrets` resolves a reference first, before
    anything else is built (work item 02.49; `resolve_database_url`).

    Raises `SecretUnavailable` (the reference's name and a kind, never a value) when the reference does not
    resolve, and a `SettingsError` naming the variable when there is no database at all, or a reference and no
    `secrets`; nothing is built in any of these cases. Raises `StateUnavailable` when the database cannot be
    reached, and `SettingsError` when the URL, given or resolved, is not a `postgresql+psycopg://` one (there is
    no fallback store). Either way the engine is disposed first.
    """
    async with AsyncExitStack() as stack:
        url = await resolve_database_url(settings, secrets, database_ref)
        refused = None
        try:
            pool_size, max_overflow = pool_for(settings.claim_limit)
            engine = make_engine(url, pool_size=pool_size, max_overflow=max_overflow)
        except ValueError as error:  # the message names no URL (make_engine); it says what is wrong
            refused = str(error)
        if refused is not None:
            # Raised outside the `except`: the parser's own error, which quotes the raw URL, password included,
            # sits in the ValueError's context, and a URL from a secret must not travel in any exception chain.
            if settings.database_url is not None:
                raise SettingsError(DATABASE_URL_VAR, f"is refused: {refused}")
            source = DATABASE_URL_SECRET_VAR if settings.database_url_secret is not None else DEPLOY_REF
            raise SettingsError(source, f"names a secret whose value is refused: {refused}")
        stack.push_async_callback(engine.dispose)
        await _check_connectivity(engine)
        units = SqlUnitOfWorkFactory(engine)
        artifacts = FilesystemArtifactStore(
            settings.artifacts_dir,
            client_id=settings.client_id,
            referenced=task_artifact_names(units, settings.client_id),
        )
        _release_on_exit(stack, artifacts)
        # F05.10: separate the wait/ownership resource from the pool needed by
        # each holder's quiescence/admission work, including a capacity-one state
        # pool. Reuse make_engine's bounded SQLAlchemy defaults, trusted URL and
        # schema setup; never create engines per request or expose a second state
        # port on Host. Root's clarification preserves one operational engine.
        binding_engine = make_engine(url)
        stack.push_async_callback(binding_engine.dispose)
        units._binding_units = SqlUnitOfWorkFactory(binding_engine)
        yield Host(settings=settings, engine=engine, units=units, artifacts=artifacts, secrets=secrets)
